#!/usr/bin/env python3
"""Shot Dash — local storyboard review dashboard for THE WAIF.

Serves a CSV shot list as a filterable grid, inline frame previews, and a
reference image browser. Zero dependencies beyond the Python stdlib.

Usage:
    python3 shot_dash.py [--port 8090] [--frames-dir /path] [--refs-dir /path]
                         [--csv /path] [--shotlist /path] [--canon-dir /path]
                         [--project name] [--env /path/to/.env] [--public]

    Binds to 127.0.0.1 by default; --public binds 0.0.0.0. Path overrides
    apply only to the project loaded at startup.

Reliability notes (v2):
  * ThreadingHTTPServer — long image-generation calls (60-180s) no longer
    block every other request. This was the main reason the old server
    appeared to "die": one generate call froze the whole UI and any
    keepalive probe for up to 3 minutes.
  * Every POST handler runs inside a catch-all; unhandled exceptions return
    a JSON 500 instead of killing the worker.
  * CSV read-modify-write cycles are serialized with a lock so concurrent
    requests can't corrupt the file.
  * /api/health endpoint for the keepalive cron. For real persistence, run
    under systemd:

        [Unit]
        Description=Shot Dash
        After=network.target
        [Service]
        ExecStart=/usr/bin/python3 /path/to/shot_dash.py
        Restart=always
        RestartSec=3
        [Install]
        WantedBy=default.target

Custodian notes (read before editing):
  * INDENTATION IS LOAD-BEARING. Every api_* method lives inside the Handler
    class (starts ~line 1800). Dedenting a method — easy to do when pasting —
    silently turns it into a module-level function, and the POST_ROUTES table
    below the class then crashes at import with AttributeError on Handler.<n>.
    After any edit in the Handler region run: python3 -m py_compile shot_dash.py
    and start the server once — the routes table is built at import time, so a
    dedented method fails fast, not at request time.
  * Locking discipline: read-modify-write on shots CSV under CSV_LOCK, shotlist
    under SHOTLIST_LOCK, hero_assets.json under HEROES_LOCK. NEVER hold two of
    these at once (deadlock risk); see api_shotlist_sync for the pattern of
    sequential lock scopes. Slow OpenAI calls (1-3 min) go OUTSIDE the lock;
    re-resolve the row afterwards (see api_generate).
  * output_file is the identity key of a shot row. It must stay unique across
    the CSV — api_create and api_duplicate uniquify on insert; keep that
    invariant if you add new row-creating endpoints.
  * Nothing in this app ever deletes an image file. Archive/bin are moves
    inside the refs tree; shot "archive" is a status flip. Preserve this.
"""

import argparse
import base64
import csv
import glob
import io
import json
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# Pillow is optional — used only by the /api/thumb/ endpoints. Without it
# they fall back to serving the full-resolution originals.
try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    Image = ImageDraw = ImageFont = None

# -- Config ----------------------------------------------------------------
PORT = 8090

# Network defaults: bind loopback only; --public opts into 0.0.0.0.
BIND_HOST = "127.0.0.1"
MAX_BODY_BYTES = 1048576   # POST bodies over 1 MB are rejected (413)
GEN_CONCURRENCY = 5        # max in-flight generate/edit requests per client IP

# Defaults — used once to seed the default "the-waif" project. Repo-relative
# paths are used by default so clone-and-run works out of the box, with
# environment variable overrides available for custom deployments.
_REPO_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CANON_DIR = os.environ.get("SHOTDASH_CANON_DIR") or os.path.join(_REPO_DIR, "projects", "the-waif")
DEFAULT_CSV_PATH = os.environ.get("SHOTDASH_CSV_PATH") or os.path.join(_REPO_DIR, "storyboard_shots.csv")
DEFAULT_FRAMES_DIR = os.environ.get("SHOTDASH_FRAMES_DIR") or os.path.join(DEFAULT_CANON_DIR, "frames")
DEFAULT_REFS_DIR = os.environ.get("SHOTDASH_REFS_DIR") or os.path.join(DEFAULT_CANON_DIR, "refs")
ENV_PATH = os.environ.get("SHOTDASH_ENV_PATH") or os.path.join(_REPO_DIR, ".env")

# Active-project paths. Everything below reads these globals exactly as it
# did before the project system existed; load_project() repoints them when
# the user switches projects.
CSV_PATH = DEFAULT_CSV_PATH
FRAMES_DIR = DEFAULT_FRAMES_DIR
REFS_DIR = DEFAULT_REFS_DIR
SHOTLIST_PATH = ""
CANON_DIR = DEFAULT_CANON_DIR

ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

# Server-side thumbnails: cached under <frames|refs dir>/_thumbs/, mirroring
# the source tree, regenerated whenever the source file is newer.
THUMB_DIRNAME = "_thumbs"
FRAME_THUMB_WIDTH = 200    # grid cards + version strip
REF_THUMB_WIDTH = 150      # reference cards
FRAME_PREVIEW_WIDTH = 600  # viewer panel preview (/api/preview/frame/)
# Previews cache under _thumbs/_preview/ so the existing THUMB_DIRNAME
# exclusion in list_images/find_in_tree covers them too.
PREVIEW_DIRNAME = os.path.join(THUMB_DIRNAME, "_preview")

# Reference archive layout inside REFS_DIR. Archived refs are moved (never
# deleted) into _archive/; the bin is a subfolder of the archive. Nothing in
# this app ever unlinks an image file.
REF_ARCHIVE = "_archive"
REF_BIN = "_archive/_bin"

QUALITY_LEVELS = ("low", "medium", "high")
# GPT Image 2.5 adds two native tiers above "high". They are legal ONLY for
# the 2.5 models - GPT Image 2/1 reject them - so they stay out of
# QUALITY_LEVELS and no selector can offer a tier the chosen model cannot
# honour.
QUALITY_LEVELS_XHIGH = ("low", "medium", "high", "xhigh", "max")
QUALITY_LEVELS_BY_MODEL = {
    "gpt-image-2.5-sunburst": QUALITY_LEVELS_XHIGH,
    "gpt-image-2.5-flare": QUALITY_LEVELS_XHIGH,
}
# OpenAI publishes no per-image cost for 2.5 (its cost calculator covers GPT
# Image 2 only), so xhigh/max are deliberately absent from QUALITY_COST: the
# UI shows no estimate and the CSV records none rather than inventing one.
QUALITY_COST = {"low": "$0.02", "medium": "$0.07", "high": "$0.19"}


def quality_levels_for(model_id):
    """The native quality enum this model accepts (main tab)."""
    return QUALITY_LEVELS_BY_MODEL.get(model_id, QUALITY_LEVELS)

# Image model registry. To add a model, add an entry here (and per-model
# request shaping in openai_generate_image / openai_edit_image if its API
# differs) and it appears in the UI selectors.
IMAGE_MODELS = {
    "gpt-image-2": {
        "label": "GPT Image 2",
        "generate_url": "https://api.openai.com/v1/images/generations",
        "edit_url": "https://api.openai.com/v1/images/edits",
        "size": "2560x1072",
    },
    "gpt-image-2.5-sunburst": {
        "label": "GPT Image 2.5 Sunburst",
        "generate_url": "https://api.openai.com/v1/images/generations",
        "edit_url": "https://api.openai.com/v1/images/edits",
        "size": "2560x1072",
    },
    "gpt-image-2.5-flare": {
        "label": "GPT Image 2.5 Flare",
        "generate_url": "https://api.openai.com/v1/images/generations",
        "edit_url": "https://api.openai.com/v1/images/edits",
        "size": "2560x1072",
    },
    "gpt-image-1": {
        "label": "GPT Image 1",
        "generate_url": "https://api.openai.com/v1/images/generations",
        "edit_url": "https://api.openai.com/v1/images/edits",
        "size": "1536x1024",
    },
}
DEFAULT_MODEL = "gpt-image-2"

# -- Generic pass-through providers -----------------------------------------
# The Generic tab is a raw pass-through to three image providers. Its ONE
# hard rule: the user's prompt reaches the provider byte-for-byte. Nothing in
# this section may call build_generation_prompt(), hero_fragments(), append a
# suffix, or otherwise touch the prompt string — that is the whole point of
# the feature. flux-2-flex's schema defaults prompt_upsampling to true, so it
# is explicitly disabled below for the same reason.
#
# "modes" lists what a model supports. FAL exposes editing under a SEPARATE
# model id, so edit-capable FAL entries carry "edit_id"; OpenAI and BFL use
# the same id for both modes.
GENERIC_PROVIDERS = {
    "openai": {"label": "OpenAI", "key_env": "OPENAI_API_KEY", "models": [
        {"id": "gpt-image-2", "label": "GPT Image 2",
         "modes": ["generate", "edit"]},
        {"id": "gpt-image-2.5-sunburst", "label": "GPT Image 2.5 Sunburst",
         "modes": ["generate", "edit"]},
        {"id": "gpt-image-2.5-flare", "label": "GPT Image 2.5 Flare",
         "modes": ["generate", "edit"]},
        {"id": "gpt-image-1", "label": "GPT Image 1",
         "modes": ["generate", "edit"]},
    ]},
    "bfl": {"label": "Black Forest Labs", "key_env": "BFL_API_KEY", "models": [
        {"id": "flux-2-klein-4b", "label": "FLUX.2 klein 4B",
         "modes": ["generate", "edit"]},
        {"id": "flux-2-klein-9b", "label": "FLUX.2 klein 9B",
         "modes": ["generate", "edit"]},
        {"id": "flux-2-flex", "label": "FLUX.2 flex",
         "modes": ["generate", "edit"]},
        {"id": "flux-2-pro", "label": "FLUX.2 pro",
         "modes": ["generate", "edit"]},
        {"id": "flux-2-max", "label": "FLUX.2 max",
         "modes": ["generate", "edit"]},
        {"id": "flux-kontext-pro", "label": "FLUX.1 Kontext pro",
         "modes": ["generate", "edit"]},
        {"id": "flux-kontext-max", "label": "FLUX.1 Kontext max",
         "modes": ["generate", "edit"]},
        {"id": "flux-pro-1.1", "label": "FLUX 1.1 pro",
         "modes": ["generate"]},
        {"id": "flux-pro-1.1-ultra", "label": "FLUX 1.1 pro Ultra",
         "modes": ["generate"]},
    ]},
    "fal": {"label": "FAL.ai", "key_env": "FAL_KEY", "models": [
        {"id": "fal-ai/flux-2/klein/9b", "label": "FLUX 2 Klein 9B",
         "modes": ["generate", "edit"],
         "edit_id": "fal-ai/flux-2/klein/9b/edit"},
        {"id": "fal-ai/flux-2-pro", "label": "FLUX 2 Pro",
         "modes": ["generate", "edit"],
         "edit_id": "fal-ai/flux-2-pro/edit"},
        {"id": "fal-ai/nano-banana-pro", "label": "Nano Banana Pro",
         "modes": ["generate", "edit"],
         "edit_id": "fal-ai/nano-banana-pro/edit"},
        {"id": "fal-ai/gpt-image-2", "label": "GPT Image 2 (FAL)",
         "modes": ["generate", "edit"],
         "edit_id": "openai/gpt-image-2/edit"},
    ]},
}

GENERIC_ASPECTS = ("landscape", "square", "portrait")
GENERIC_QUALITIES = ("auto", "low", "medium", "high")
# Generic-tab twin of QUALITY_LEVELS_XHIGH (no project default there).
GENERIC_QUALITIES_XHIGH = ("auto", "low", "medium", "high", "xhigh", "max")
# Everything generic_parse_quality accepts; the per-model gate lives in
# generic_quality_args, which rejects a tier the chosen model cannot take.
GENERIC_SETTABLE_QUALITIES = GENERIC_QUALITIES_XHIGH


def generic_quality_values(provider, model_id):
    """Quality values settable on the wire for this model. A model with no
    quality knob still accepts the shared set and ignores it (see
    generic_quality_args)."""
    if provider == "openai" and model_id in QUALITY_LEVELS_BY_MODEL:
        return GENERIC_QUALITIES_XHIGH
    return GENERIC_QUALITIES
GENERIC_DEFAULT_QUALITY = "medium"
GENERIC_MAX_IMAGES = 4

# Per-provider quality arguments. Only a minority of models expose a quality
# knob at all, and no two spell it the same way, so the mapping is spelled out
# per model family against the live provider schemas. Where the knob is a
# stand-in (step count, output resolution) "auto" omits it entirely so the
# provider's own default applies — those parameters have no "auto" value.
_BFL_STEP_QUALITY = {"low": 20, "medium": 35, "high": 50}
_FAL_STEP_QUALITY = {"low": 4, "medium": 6, "high": 8}       # klein 9b: 4..8
_FAL_RESOLUTION_QUALITY = {"low": "1K", "medium": "2K", "high": "4K"}
_FAL_STEP_MODELS = {"fal-ai/flux-2/klein/9b"}
# Models whose quality knob is a native auto/low/medium/high enum: the value
# passes straight through, "auto" included.
_FAL_ENUM_QUALITY_MODELS = {"fal-ai/gpt-image-2"}
# Models that accept more than one image per request. Everything else has no
# batch parameter and is called repeatedly instead.
_FAL_BATCH_MODELS = {"fal-ai/flux-2/klein/9b", "fal-ai/nano-banana-pro",
                     "fal-ai/gpt-image-2"}

# Per-provider size arguments. Each provider (and, within BFL/FAL, each model
# family) names the size parameter differently; these were verified against
# the live provider OpenAPI/schemas. Aspect index: 0 landscape, 1 square,
# 2 portrait.
_BFL_WH_MODELS = {"flux-2-klein-4b", "flux-2-klein-9b", "flux-2-pro",
                  "flux-2-max", "flux-2-flex", "flux-pro-1.1"}
_BFL_RATIO_MODELS = {"flux-kontext-pro", "flux-kontext-max",
                     "flux-pro-1.1-ultra"}
_FAL_IMAGE_SIZE_MODELS = {"fal-ai/flux-2/klein/9b", "fal-ai/flux-2-pro"}

# Poll cadence/ceiling shared by the BFL and FAL async job APIs.
GENERIC_POLL_INTERVAL = 1.0
GENERIC_POLL_TIMEOUT = 180
GENERIC_MAX_UPLOAD_BYTES = 25 * 1024 * 1024
GENERIC_THUMB_WIDTH = 200

# Magic-byte signatures accepted by /api/generic/upload, mapped to the
# extension the decoded bytes are written with.
_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
)


def sniff_image_ext(data):
    """Return 'png'/'jpg'/'webp'/'gif' for real image bytes, else None.

    Magic-byte sniffing only — the client-supplied filename and MIME type are
    never trusted for this decision.
    """
    if not isinstance(data, (bytes, bytearray)):
        return None
    data = bytes(data)
    for sig, ext in _IMAGE_MAGIC:
        if data.startswith(sig):
            return ext
    # WEBP is a RIFF container: 'RIFF' <4-byte size> 'WEBP'.
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def generic_size_args(provider, model_id, aspect):
    """Size/aspect request arguments for one provider+model combination.

    ``aspect`` is 'landscape' | 'square' | 'portrait'; anything else falls
    back to landscape so a stale client can never wedge a generation.
    """
    try:
        i = GENERIC_ASPECTS.index(aspect)
    except ValueError:
        i = 0
    if provider == "openai":
        return {"size": ("1536x1024", "1024x1024", "1024x1536")[i]}
    if provider == "bfl":
        if model_id in _BFL_RATIO_MODELS:
            return {"aspect_ratio": ("16:9", "1:1", "9:16")[i]}
        if model_id in _BFL_WH_MODELS:
            return [{"width": 1536, "height": 1024},
                    {"width": 1024, "height": 1024},
                    {"width": 1024, "height": 1536}][i]
        raise ApiError("Unknown BFL model: " + str(model_id))
    if provider == "fal":
        if model_id in _FAL_IMAGE_SIZE_MODELS:
            return {"image_size":
                    ("landscape_16_9", "square_hd", "portrait_16_9")[i]}
        if model_id == "fal-ai/nano-banana-pro":
            return {"aspect_ratio": ("16:9", "1:1", "9:16")[i]}
        if model_id == "fal-ai/gpt-image-2":
            return {"image_size":
                    ("landscape_4_3", "square_hd", "portrait_4_3")[i]}
        raise ApiError("Unknown FAL model: " + str(model_id))
    raise ApiError("Unknown provider: " + str(provider))

# --- Detailed aspect ratios ------------------------------------------------
# GENERIC_ASPECTS above stays the legacy wire format for old clients.
# Everything below is the detailed layer: each model offers only the ratios
# its own schema accepts, and models whose schema takes free dimensions also
# accept a custom size. Nothing here ever touches the prompt string.

GENERIC_RATIOS = ("21:9", "2:1", "16:9", "3:2", "4:3", "5:4",
                  "1:1", "4:5", "3:4", "2:3", "9:16", "9:21")

# Dimension rules per family, read off the live provider schemas:
#   flux2   BFL FLUX.2 klein/flex/pro/max - width/height integers, min 64;
#           BFL docs: multiples of 16, up to ~4MP.
#   pro11   BFL flux-pro-1.1 - multipleOf 32, 256..1440.
#   openai2 OpenAI gpt-image-2 / 2.5 arbitrary "WxH" - divisible by 16,
#           aspect between 1:3 and 3:1, max 3840x2160.
_GENERIC_SIZE_FAMILIES = {
    "flux2": {"step": 16, "min_side": 64, "max_side": 4096,
              "max_px": 4 * 1024 * 1024},
    "pro11": {"step": 32, "min_side": 256, "max_side": 1440, "max_px": None},
    "openai2": {"step": 16, "min_side": 256, "max_side": 3840,
                "max_px": 3840 * 2160},
}
_GENERIC_TARGET_PX = 1024 * 1024   # aim near 1MP: a click is not a bill

_GENERIC_WH_FAMILY = {
    "flux-2-klein-4b": "flux2", "flux-2-klein-9b": "flux2",
    "flux-2-flex": "flux2", "flux-2-pro": "flux2", "flux-2-max": "flux2",
    "flux-pro-1.1": "pro11", "gpt-image-2": "openai2",
    "gpt-image-2.5-sunburst": "openai2", "gpt-image-2.5-flare": "openai2",
}

# OpenAI models sharing gpt-image-2's dimension schema: arbitrary "WxH"
# (multiples of 16, edges <= 3840, aspect between 1:3 and 3:1). GPT Image 2.5
# Sunburst and Flare keep gpt-image-2's size rules per the image generation
# guide, so they join the same detailed-ratio + custom-size code paths.
_OPENAI_CUSTOM_SIZE_MODELS = frozenset(
    {"gpt-image-2", "gpt-image-2.5-sunburst", "gpt-image-2.5-flare"})

_GENERIC_FAL_IMAGE_SIZES = (
    ("square_hd", "1:1 square HD", 1024, 1024),
    ("landscape_4_3", "4:3 landscape", 1024, 768),
    ("landscape_16_9", "16:9 landscape", 1024, 576),
    ("portrait_4_3", "3:4 portrait", 768, 1024),
    ("portrait_16_9", "9:16 portrait", 576, 1024),
    ("square", "1:1 square (small)", 512, 512),
)
_GENERIC_OPENAI_SIZES = (("1:1", "1024x1024"), ("3:2", "1536x1024"),
                         ("2:3", "1024x1536"))
_GENERIC_NANO_RATIOS = ("21:9", "16:9", "3:2", "4:3", "5:4", "1:1",
                        "4:5", "3:4", "2:3", "9:16")


def _ratio_pair(value):
    """'16:9' -> (16.0, 9.0). Decimals allowed ('2.35:1'). ApiError if junk."""
    parts = str(value or "").strip().split(":")
    if len(parts) != 2:
        raise ApiError("Aspect ratio must look like 16:9", 400)
    try:
        rw, rh = float(parts[0]), float(parts[1])
    except ValueError:
        raise ApiError("Aspect ratio must look like 16:9", 400)
    if not (rw > 0 and rh > 0):
        raise ApiError("Aspect ratio must look like 16:9", 400)
    return rw, rh


def _ratio_ints(rw, rh):
    """Reduce a ratio to the smallest integer pair (2.35:1 -> 47:20)."""
    if float(rw).is_integer() and float(rh).is_integer():
        a, b = int(rw), int(rh)
    else:
        a, b = int(round(rw * 1000)), int(round(rh * 1000))
    g = math.gcd(a, b)
    return a // g, b // g


def _fit_ratio(rw, rh, step, min_side, max_side=None, max_px=None,
               target_px=_GENERIC_TARGET_PX):
    """Largest legal exact-ratio size nearest ``target_px``.

    Both sides stay exact multiples of ``step`` in the exact ratio asked for,
    so the provider sees the ratio the user picked rather than a rounded
    approximation of it.
    """
    rw, rh = _ratio_ints(rw, rh)
    k0 = math.lcm(step // math.gcd(rw, step), step // math.gcd(rh, step))
    best = None
    k = k0
    while k <= 100000:
        w, h = rw * k, rh * k
        if max_side is not None and (w > max_side or h > max_side):
            break
        if max_px is not None and w * h > max_px:
            break
        if w >= min_side and h >= min_side:
            score = abs(math.log((w * h) / float(target_px)))
            if best is None or score < best[0]:
                best = (score, w, h)
        k += k0
    if best is None:
        raise ApiError("No legal %d:%d size fits this model's limits"
                       % (rw, rh), 400)
    return best[1], best[2]


def _ratio_size(family, ratio):
    rules = _GENERIC_SIZE_FAMILIES[family]
    return _fit_ratio(*_ratio_ints(*_ratio_pair(ratio)), **rules)


def generic_aspect_options(provider, model_id):
    """Ordered [{value,label,width,height}] this model may be asked for.

    ``value`` is the token the client sends back; width/height are the pixels
    the server will request when it computes them itself, else 0.
    """
    generic_model_spec(provider, model_id)
    out = []
    if provider == "openai":
        out.append({"value": "auto", "label": "auto (provider default)",
                    "width": 0, "height": 0})
        if model_id in _OPENAI_CUSTOM_SIZE_MODELS:
            for r in GENERIC_RATIOS:
                w, h = _ratio_size("openai2", r)
                out.append({"value": r, "label": "%s - %dx%d" % (r, w, h),
                            "width": w, "height": h})
            return out
        for token, size in _GENERIC_OPENAI_SIZES:
            w, h = (int(x) for x in size.split("x"))
            out.append({"value": token, "label": "%s - %s" % (token, size),
                        "width": w, "height": h})
        return out
    if provider == "bfl":
        if model_id in _BFL_RATIO_MODELS:
            return [{"value": r, "label": r, "width": 0, "height": 0}
                    for r in GENERIC_RATIOS]
        family = _GENERIC_WH_FAMILY.get(model_id)
        if not family:
            raise ApiError("Unknown BFL model: " + str(model_id))
        for r in GENERIC_RATIOS:
            w, h = _ratio_size(family, r)
            out.append({"value": r, "label": "%s - %dx%d" % (r, w, h),
                        "width": w, "height": h})
        return out
    if provider == "fal":
        if model_id in _FAL_IMAGE_SIZE_MODELS:
            for token, label, w, h in _GENERIC_FAL_IMAGE_SIZES:
                out.append({"value": token, "label": label,
                            "width": w, "height": h})
            return out
        if model_id == "fal-ai/nano-banana-pro":
            out.append({"value": "auto", "label": "auto (provider default)",
                        "width": 0, "height": 0})
            for r in _GENERIC_NANO_RATIOS:
                out.append({"value": r, "label": r, "width": 0, "height": 0})
            return out
        if model_id == "fal-ai/gpt-image-2":
            out.append({"value": "auto", "label": "auto (provider default)",
                        "width": 0, "height": 0})
            for token, label, w, h in _GENERIC_FAL_IMAGE_SIZES:
                out.append({"value": token, "label": label,
                            "width": w, "height": h})
            return out
        raise ApiError("Unknown FAL model: " + str(model_id))
    raise ApiError("Unknown provider: " + str(provider))


def generic_aspect_custom(provider, model_id):
    """Custom-input rules for this model, or None when it is enum-only."""
    generic_model_spec(provider, model_id)
    if provider == "bfl" and model_id in _BFL_RATIO_MODELS:
        return {"mode": "ratio", "min": "21:9", "max": "9:21"}
    if provider == "openai" and model_id in _OPENAI_CUSTOM_SIZE_MODELS:
        rules = _GENERIC_SIZE_FAMILIES["openai2"]
    elif provider == "bfl":
        family = _GENERIC_WH_FAMILY.get(model_id)
        if not family:
            return None
        rules = _GENERIC_SIZE_FAMILIES[family]
    else:
        return None
    return {"mode": "wh", "min": rules["min_side"], "max": rules["max_side"],
            "step": rules["step"]}


def _as_whole_number(value, field):
    if isinstance(value, str) and value.strip().isdecimal():
        text = value.strip()
        # int() refuses very long digit strings (Python's conversion limit)
        # and no real side has more than six digits - both are 400, not 500.
        if len(text) > 6:
            raise ApiError("Custom %s is out of range" % field, 400)
        return int(text)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError("Custom %s must be a whole number" % field, 400)
    return value


def _generic_custom_args(provider, model_id, custom):
    rule = generic_aspect_custom(provider, model_id)
    if rule is None:
        raise ApiError("This model does not accept a custom aspect", 400)
    if not isinstance(custom, dict):
        raise ApiError("Custom aspect needs width/height or a ratio", 400)
    if rule["mode"] == "ratio":
        ratio = str(custom.get("ratio") or "").strip()
        rw, rh = _ratio_pair(ratio)
        if not (9.0 / 21.0 - 1e-9) <= (rw / rh) <= (21.0 / 9.0 + 1e-9):
            raise ApiError("Aspect ratio must be between 21:9 and 9:21", 400)
        return {"aspect_ratio": ratio}
    rules = (_GENERIC_SIZE_FAMILIES["openai2"] if provider == "openai"
             else _GENERIC_SIZE_FAMILIES[_GENERIC_WH_FAMILY[model_id]])
    w = _as_whole_number(custom.get("width"), "width")
    h = _as_whole_number(custom.get("height"), "height")
    if w % rules["step"] or h % rules["step"]:
        raise ApiError("Width and height must be multiples of %d"
                       % rules["step"], 400)
    if not (rules["min_side"] <= w <= rules["max_side"]
            and rules["min_side"] <= h <= rules["max_side"]):
        raise ApiError("Width and height must be between %d and %d"
                       % (rules["min_side"], rules["max_side"]), 400)
    if rules["max_px"] and w * h > rules["max_px"]:
        raise ApiError("Custom size exceeds this model's %d megapixel limit"
                       % (rules["max_px"] // (1024 * 1024)), 400)
    if provider == "openai":
        if not (1.0 / 3.0) <= (w / float(h)) <= 3.0:
            raise ApiError("Aspect ratio must be between 1:3 and 3:1", 400)
        return {"size": "%dx%d" % (w, h)}
    return {"width": w, "height": h}


def generic_aspect_args(provider, model_id, aspect, custom=None):
    """Provider request args for the chosen aspect, legacy names included.

    The three legacy names delegate to generic_size_args() unchanged, so an
    old client keeps behaving exactly as it did before this layer existed.
    """
    generic_model_spec(provider, model_id)
    token = str(aspect or "").strip().lower()
    if token == "" or token in GENERIC_ASPECTS:
        return generic_size_args(provider, model_id, token or "landscape")
    if token == "auto":
        return {}
    if token == "custom":
        return _generic_custom_args(provider, model_id, custom)
    if provider == "openai":
        if model_id in _OPENAI_CUSTOM_SIZE_MODELS:
            if token not in GENERIC_RATIOS:
                raise ApiError("Unsupported aspect ratio: " + token, 400)
            w, h = _ratio_size("openai2", token)
            return {"size": "%dx%d" % (w, h)}
        for label, size in _GENERIC_OPENAI_SIZES:
            if token == label:
                return {"size": size}
        raise ApiError("%s supports only 1:1, 3:2 and 2:3" % model_id, 400)
    if provider == "bfl":
        if token not in GENERIC_RATIOS:
            raise ApiError("Unsupported aspect ratio: " + token, 400)
        if model_id in _BFL_RATIO_MODELS:
            return {"aspect_ratio": token}
        family = _GENERIC_WH_FAMILY.get(model_id)
        if not family:
            raise ApiError("Unknown BFL model: " + str(model_id))
        w, h = _ratio_size(family, token)
        return {"width": w, "height": h}
    if provider == "fal":
        if model_id in _FAL_IMAGE_SIZE_MODELS:
            if token not in [v for v, _l, _w, _h in _GENERIC_FAL_IMAGE_SIZES]:
                raise ApiError("Unsupported image size: " + token, 400)
            return {"image_size": token}
        if model_id == "fal-ai/nano-banana-pro":
            if token not in _GENERIC_NANO_RATIOS and token != "auto":
                raise ApiError("Unsupported aspect ratio: " + token, 400)
            return {"aspect_ratio": token}
        if model_id == "fal-ai/gpt-image-2":
            allowed = [v for v, _l, _w, _h in _GENERIC_FAL_IMAGE_SIZES]
            if token != "auto" and token not in allowed:
                raise ApiError("Unsupported image size: " + token, 400)
            return {"image_size": token}
        raise ApiError("Unknown FAL model: " + str(model_id))
    raise ApiError("Unknown provider: " + str(provider))



def generic_model_spec(provider, model_id):
    """Return the registry entry for provider/model, or raise ApiError."""
    prov = GENERIC_PROVIDERS.get(provider)
    if prov is None:
        raise ApiError("Unknown provider: " + str(provider))
    for m in prov["models"]:
        if m["id"] == model_id:
            return m
    raise ApiError("Unknown model for %s: %s" % (provider, model_id))


def generic_quality_options(provider, model_id):
    """Quality values the UI may offer for this model. Empty = fixed model."""
    generic_model_spec(provider, model_id)   # unknown pair -> ApiError
    if provider == "openai":
        return list(generic_quality_values(provider, model_id))
    if provider == "bfl":
        return list(GENERIC_QUALITIES) if model_id == "flux-2-flex" else []
    if (model_id in _FAL_STEP_MODELS or model_id in _FAL_ENUM_QUALITY_MODELS
            or model_id == "fal-ai/nano-banana-pro"):
        return list(GENERIC_QUALITIES)
    return []


def generic_quality_args(provider, model_id, quality):
    """Provider request args implementing ``quality``. {} when no knob exists.

    A model with no quality parameter gets no substitute: sending an invented
    key would be rejected by the provider, and silently mapping quality onto
    an unrelated parameter would change the image for reasons the user never
    asked for.
    """
    generic_model_spec(provider, model_id)
    allowed = generic_quality_values(provider, model_id)
    if quality not in allowed:
        raise ApiError("Quality for %s must be one of: " % model_id
                       + ", ".join(allowed), 400)
    if provider == "openai" or model_id in _FAL_ENUM_QUALITY_MODELS:
        return {"quality": quality}   # native enum, "auto" included
    if quality == "auto":
        return {}                     # let the provider default decide
    if provider == "bfl":
        if model_id == "flux-2-flex":
            return {"steps": _BFL_STEP_QUALITY[quality]}
        return {}
    if model_id in _FAL_STEP_MODELS:
        return {"num_inference_steps": _FAL_STEP_QUALITY[quality]}
    if model_id == "fal-ai/nano-banana-pro":
        return {"resolution": _FAL_RESOLUTION_QUALITY[quality]}
    return {}


def generic_count_arg(provider, model_id):
    """Native batch parameter name for this model, or None."""
    generic_model_spec(provider, model_id)
    if provider == "openai":
        return "n"
    if provider == "fal" and model_id in _FAL_BATCH_MODELS:
        return "num_images"
    return None


def generic_native_batch(provider, model_id):
    """True when one request can return more than one image."""
    return bool(generic_count_arg(provider, model_id))


def generic_parse_quality(value):
    """Request 'quality' -> a member of GENERIC_QUALITIES, or ApiError."""
    if value is None or value == "":
        return GENERIC_DEFAULT_QUALITY
    q = str(value).strip().lower()
    if q not in GENERIC_SETTABLE_QUALITIES:
        raise ApiError("Quality must be one of: "
                       + ", ".join(GENERIC_SETTABLE_QUALITIES), 400)
    return q


def generic_parse_count(value):
    """Request 'count' -> 1..GENERIC_MAX_IMAGES, or ApiError.

    bool is rejected explicitly (True is an int in Python and would otherwise
    read as a batch of one), and so is a float: a batch size is either an int
    or the decimal digits of one.
    """
    if value is None or value == "":
        return 1
    if isinstance(value, str) and value.strip().isdecimal():
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError("Images must be a whole number between 1 and %d"
                       % GENERIC_MAX_IMAGES, 400)
    if not 1 <= value <= GENERIC_MAX_IMAGES:
        raise ApiError("Images must be between 1 and %d"
                       % GENERIC_MAX_IMAGES, 400)
    return value


# Periodic CSV/JSON snapshot cadence (seconds) — see backup_all_projects().
BACKUP_INTERVAL = 600
BACKUP_KEEP = 200  # snapshots kept per project

HOUSE_STYLE = ("Desaturated palette, cool shadows. Photorealistic cinematic "
               "still from an indie horror film. Scope 2.39:1.")
# The project's look and frame shape, editable per project (Project look…).
# A project that hasn't set them keeps the original house style.
LEGACY_LOOK = ("Desaturated palette, cool shadows. Photorealistic cinematic "
               "still from an indie horror film.")
DEFAULT_ASPECT = "2.39:1"
PROJECT_SETTING_KEYS = ("quality", "model", "file_prefix", "canon_dir",
                        "look", "aspect_ratio", "prompt_system")
_SCOPE_RATIOS = ("2.39:1", "2.40:1", "2.35:1", "2.388:1")


def project_look():
    return (active_project().get("look") or "").strip() or LEGACY_LOOK


def project_aspect():
    return (active_project().get("aspect_ratio") or "").strip() or DEFAULT_ASPECT


def style_suffix(aspect=None):
    """Look + frame shape + the no-text guard that ends every frame prompt."""
    aspect = (aspect or "").strip() or project_aspect()
    look = project_look().rstrip(". ")
    shape = ("Scope " if aspect in _SCOPE_RATIOS else "Aspect ratio ") + aspect
    return "%s. %s. No text, no watermark, no logos." % (look, shape)

EDIT_SUFFIX = (". Keep everything else the same: composition, lighting, "
               "palette, mood. Photorealistic cinematic still from an indie "
               "horror film. No text, no watermark, no logos.")

EDIT_STYLE_SUFFIX = (". Photorealistic cinematic still from an indie "
                     "horror film. No text, no watermark, no logos.")

# Carry-over controls for image-to-image edits. Each option maps to a
# checkbox in the edit modal; the backend appends one explicit instruction
# per option (keep-identical when checked, may-change-freely when not).
CARRY_OVER_RULES = [
    {"key": "composition", "label": "Composition",
     "keep": "Keep the composition and framing IDENTICAL to the source image",
     "free": "Composition may change freely"},
    {"key": "characters", "label": "Characters",
     "keep": "Keep the characters IDENTICAL to the source image",
     "free": "Characters may change freely"},
    {"key": "lighting", "label": "Lighting",
     "keep": "Keep the lighting IDENTICAL to the source image",
     "free": "Lighting may change freely"},
    {"key": "color_palette", "label": "Color palette",
     "keep": "Keep the color palette IDENTICAL to the source image",
     "free": "Color palette may change freely"},
    {"key": "lens_look", "label": "Lens/look",
     "keep": "Keep the lens and overall look IDENTICAL to the source image",
     "free": "Lens and look may change freely"},
    {"key": "background_setting", "label": "Background/setting",
     "keep": "Keep the background and setting IDENTICAL to the source image",
     "free": "Background and setting may change freely"},
]


def parse_carry_over(carry_over):
    """Normalize a modal carry_over value into {key: bool} for every rule.

    Accepts a dict (fresh from the frontend) or the JSON string persisted in
    the CSV. Missing/blank values default every option to True so legacy rows
    and older clients keep the original preserve-everything edit behaviour.
    """
    if isinstance(carry_over, str):
        raw = carry_over.strip()
        if not raw:
            return {r["key"]: True for r in CARRY_OVER_RULES}
        try:
            carry_over = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {r["key"]: True for r in CARRY_OVER_RULES}
    if not isinstance(carry_over, dict):
        return {r["key"]: True for r in CARRY_OVER_RULES}

    def _truth(value):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    return {r["key"]: _truth(carry_over.get(r["key"], True))
            for r in CARRY_OVER_RULES}


def build_carry_over_instructions(carry_over):
    """Return one explicit edit instruction per carry-over option.

    Checked options produce "Keep ... IDENTICAL to the source image";
    unchecked options produce "... may change freely". The result is appended
    to edit_instructions by /api/edit.
    """
    co = parse_carry_over(carry_over)
    return [r["keep"] if co[r["key"]] else r["free"]
            for r in CARRY_OVER_RULES]

# Vision model used by /api/describe_ref (reference image -> text).
VISION_MODEL = "gpt-4o"
VISION_URL = "https://api.openai.com/v1/chat/completions"
DESCRIBE_PROMPT = (
    "Describe this image in precise visual detail so the description could "
    "be dropped into an image-generation prompt and reproduce the subject "
    "faithfully. Cover: the main subject and its exact appearance (shape, "
    "materials, textures, wear, distinguishing details), colors (specific "
    "shades), lighting, and setting/background. Write 1-2 dense paragraphs "
    "of plain prose. No preamble, no lists, no meta-commentary about the "
    "image being a photo or render.")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.path.join(SCRIPT_DIR, "index.html")
PROJECTS_DIR = os.path.join(SCRIPT_DIR, "projects")
ACTIVE_PATH = os.path.join(PROJECTS_DIR, "active.json")
BACKUPS_DIR = os.path.join(SCRIPT_DIR, "backups")

# The Generic tab is app-level, not project-scoped: its images and index live
# beside the projects tree and survive project switches, because a
# pass-through generation has no shot/CSV row to belong to.
DATA_DIR = SCRIPT_DIR
GENERIC_DIR = os.path.join(DATA_DIR, "generic")
GENERIC_SOURCES_DIR = os.path.join(GENERIC_DIR, "sources")
GENERIC_IMAGES_DIR = os.path.join(GENERIC_DIR, "images")
GENERIC_INDEX_PATH = os.path.join(GENERIC_DIR, "generic_index.json")

CSV_LOCK = threading.Lock()
SHOTLIST_LOCK = threading.Lock()
HEROES_LOCK = threading.Lock()
PRESENTATIONS_LOCK = threading.Lock()
JOBS_LOCK = threading.Lock()
DURABLE_JOBS_LOCK = threading.Lock()
GENERIC_LOCK = threading.Lock()
PROJECT_LOCK = threading.Lock()
PROMPT_JOURNAL_LOCK = threading.Lock()
SERVER_STARTED_AT = None  # set in main(); used to detect interrupted batches

# CLI flags override the paths of the project loaded at startup only.
# Re-applying them after every project switch paired e.g. a --csv override
# with another project's frames dir permanently; now they stay bound to the
# startup project (CLI_BOUND_PROJECT) and switching away drops them.
CLI_OVERRIDES = {}
CLI_PROJECT = None
CLI_BOUND_PROJECT = None  # set once in main(); overrides apply to it only


def build_arg_parser():
    ap = argparse.ArgumentParser(
        description="Shot Dash — local storyboard review dashboard.",
    )
    ap.add_argument("--port", type=int, default=PORT,
                    help="HTTP port to listen on (default: %(default)s)")
    ap.add_argument("--csv", dest="csv_path", default=None,
                    help="Override storyboard CSV path for the startup project")
    ap.add_argument("--frames-dir", dest="frames_dir", default=None,
                    help="Override frames directory for the startup project")
    ap.add_argument("--refs-dir", dest="refs_dir", default=None,
                    help="Override reference images directory for the startup project")
    ap.add_argument("--shotlist", dest="shotlist_path", default=None,
                    help="Override shotlist CSV path for the startup project")
    ap.add_argument("--canon-dir", dest="canon_dir", default=None,
                    help="Override canon/hero directory for the startup project")
    ap.add_argument("--project", default=None,
                    help="Project name to load at startup")
    ap.add_argument("--env", dest="env_path", default=None,
                    help="Path to .env file containing API keys")
    ap.add_argument("--public", action="store_true",
                    help="Bind 0.0.0.0 instead of 127.0.0.1")
    ap.add_argument("--no-browser", action="store_true",
                    help="Do not open a browser window on startup")
    return ap


def parse_args(argv=None):
    global PORT, ENV_PATH, CLI_PROJECT, BIND_HOST
    ns = build_arg_parser().parse_args(argv)
    PORT = ns.port
    for key in ("csv_path", "frames_dir", "refs_dir", "shotlist_path", "canon_dir"):
        val = getattr(ns, key, None)
        if val is not None:
            CLI_OVERRIDES[key] = val
    if ns.project is not None:
        CLI_PROJECT = ns.project
    if ns.env_path is not None:
        ENV_PATH = ns.env_path
    if ns.public:
        BIND_HOST = "0.0.0.0"
    return ns


# -- Errors ----------------------------------------------------------------
class ApiError(Exception):
    """Raise anywhere in a handler to return a JSON error with a status."""
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def safe_int(v, default=0):
    """int(v) that never raises on blank/garbage CSV cells."""
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# -- Project system --------------------------------------------------------
# A project is a directory under projects/<name>/ holding project.json
# (settings), its own shots CSV, shotlist CSV, hero_assets.json and
# categories.json. The default project wraps the legacy THE WAIF paths so
# existing data keeps working untouched.
PROJECT = {}  # settings of the active project


def _slug(name):
    return re.sub(r"[^A-Za-z0-9_\-]", "_", (name or "").strip()).strip("_")


def project_dir(name):
    return os.path.join(PROJECTS_DIR, name)


def settings_path(name):
    return os.path.join(project_dir(name), "project.json")


def default_settings(name):
    pd = project_dir(name)
    return {
        "name": name,
        "csv_path": os.path.join(pd, "shots.csv"),
        "shotlist_path": os.path.join(pd, "shotlist.csv"),
        "frames_dir": os.path.join(pd, "frames"),
        "refs_dir": os.path.join(pd, "refs"),
        "canon_dir": "",
        "file_prefix": (_slug(name).replace("-", "_") or "proj"),
        "quality": "medium",
        "model": DEFAULT_MODEL,
    }


def list_projects():
    names = []
    if os.path.isdir(PROJECTS_DIR):
        for n in sorted(os.listdir(PROJECTS_DIR)):
            if os.path.isfile(settings_path(n)):
                names.append(n)
    return names


def save_settings(settings):
    name = settings["name"]
    os.makedirs(project_dir(name), exist_ok=True)
    tmp = settings_path(name) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)
    os.replace(tmp, settings_path(name))


def ensure_default_project():
    """First run: wrap the legacy THE WAIF paths in a project directory."""
    if list_projects():
        return
    s = default_settings("the-waif")
    s.update({
        "csv_path": DEFAULT_CSV_PATH,
        "frames_dir": DEFAULT_FRAMES_DIR,
        "refs_dir": DEFAULT_REFS_DIR,
        "canon_dir": DEFAULT_CANON_DIR,
        "file_prefix": "waif",
    })
    save_settings(s)


def load_active_name():
    try:
        with open(ACTIVE_PATH, encoding="utf-8") as f:
            name = json.load(f).get("active", "")
    except (OSError, json.JSONDecodeError):
        name = ""
    projects = list_projects()
    if name in projects:
        return name
    return projects[0] if projects else "the-waif"


def save_active_name(name):
    os.makedirs(PROJECTS_DIR, exist_ok=True)
    tmp = ACTIVE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"active": name}, f)
    os.replace(tmp, ACTIVE_PATH)


def load_project(name):
    """Point the module-level path globals at a project and make sure its
    directories, shotlist and pre-populated reference categories exist.
    SIDE EFFECTS: mutates the CSV_PATH/FRAMES_DIR/... globals (under
    PROJECT_LOCK), creates project directories, rewrites active.json, and
    refreshes THIS thread's request snapshot. In-flight requests on other
    threads keep their old snapshot by design — see snapshot_ctx."""
    global PROJECT, CSV_PATH, FRAMES_DIR, REFS_DIR, SHOTLIST_PATH, CANON_DIR
    sp = settings_path(name)
    if not os.path.isfile(sp):
        raise ApiError("Unknown project: " + name, 404)
    try:
        with open(sp, encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise ApiError("Could not read project settings: %s" % e, 500)
    settings = default_settings(name)
    settings.update(saved)
    settings["name"] = name
    if CLI_OVERRIDES and name == CLI_BOUND_PROJECT:
        settings.update(CLI_OVERRIDES)
    with PROJECT_LOCK:
        PROJECT = settings
        CSV_PATH = settings["csv_path"]
        FRAMES_DIR = settings["frames_dir"]
        REFS_DIR = settings["refs_dir"]
        SHOTLIST_PATH = settings["shotlist_path"]
        CANON_DIR = settings.get("canon_dir") or ""
    # This thread must see the new project immediately (ensure_ref_categories
    # below reads paths through the snapshot).
    snapshot_ctx()
    for d in (settings["frames_dir"], settings["refs_dir"],
              os.path.dirname(settings["shotlist_path"])):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
    try:
        ensure_ref_categories()
    except Exception as e:
        print("Warning: category pre-population failed: %s" % e)
    save_active_name(name)
    return settings


def check_board():
    """Run the board migration for the active project. Called only by the
    running server — at startup and when the user switches or creates a
    project — never from load_project(), so a script that loads a project
    to inspect it can't rewrite that project's board by accident."""
    try:
        return ensure_board_invariants()
    except Exception as e:
        print("Warning: could not check the board: %s" % e)
        return None


# -- Per-request context -----------------------------------------------------
# ThreadingHTTPServer serves each request on its own thread while
# load_project() repoints the module path globals above. Every request
# captures a snapshot of those globals once (snapshot_ctx, called at the top
# of do_GET/do_POST) and reads only the snapshot afterwards, so a project
# switch mid-request (e.g. during a 3-minute generate) can't make it write
# an image or CSV row into another project's files. The OpenAI key and the
# quality/model settings are captured in the same snapshot.
_TLS = threading.local()


def snapshot_ctx():
    with PROJECT_LOCK:
        c = {
            "csv_path": CSV_PATH,
            "frames_dir": FRAMES_DIR,
            "refs_dir": REFS_DIR,
            "shotlist_path": SHOTLIST_PATH,
            "canon_dir": CANON_DIR,
            "project": dict(PROJECT),
        }
    c["openai_key"] = get_openai_key()
    _TLS.ctx = c
    return c


def ctx():
    c = getattr(_TLS, "ctx", None)
    return c if c is not None else snapshot_ctx()


def set_ctx(c):
    """Adopt an existing snapshot — background workers inherit the snapshot
    of the request that spawned them instead of re-reading globals."""
    _TLS.ctx = c


def csv_path():
    return ctx()["csv_path"]


def frames_dir():
    return ctx()["frames_dir"]


def refs_dir():
    return ctx()["refs_dir"]


def shotlist_path():
    return ctx()["shotlist_path"]


def canon_dir():
    return ctx()["canon_dir"]


def active_project():
    return ctx()["project"]


def active_quality(model_id=None):
    q = (active_project().get("quality") or "medium").lower()
    allowed = quality_levels_for(model_id or active_model())
    return q if q in allowed else "medium"


def requested_quality(data):
    """Per-request quality override: use the request's 'quality' when given
    (must be one the request's model accepts), else the project default."""
    model = requested_model(data)
    allowed = quality_levels_for(model)
    q = str(data.get("quality") or "").strip().lower()
    if not q:
        return active_quality(model)
    if q not in allowed:
        raise ApiError("Quality for %s must be one of: %s"
                       % (model, ", ".join(allowed)))
    return q


def requested_model(data):
    """Per-request model override for generation/edit calls. The request's
    'model' wins when valid; empty/missing defaults to gpt-image-2."""
    m = str(data.get("model") or "").strip()
    if not m:
        return DEFAULT_MODEL
    if m not in IMAGE_MODELS:
        raise ApiError("Model must be one of: " + ", ".join(IMAGE_MODELS))
    return m


def active_model():
    m = active_project().get("model") or DEFAULT_MODEL
    return m if m in IMAGE_MODELS else DEFAULT_MODEL


def file_prefix():
    return active_project().get("file_prefix") or "shot"


# -- Durable batch jobs ------------------------------------------------------
# Every multi-file batch (generate-all, mass regen, ref variations) gets a
# JSON record under the active project's jobs/ directory so a server crash
# mid-batch cannot lose the queue. Records are written atomically (tmp +
# os.replace) and updated after each file settles; /api/jobs lists them and
# /api/jobs/resume re-queues the incomplete files through the normal
# generation/edit path.


def jobs_dir():
    return os.path.join(PROJECTS_DIR, active_project().get("name", "the-waif"),
                        "jobs")


def new_job_id(kind):
    return "%s_%d_%s" % (kind, int(time.time() * 1000), os.urandom(4).hex())


def durable_job_path(job_id):
    """Filesystem path for a job record. job_id is validated to be a single
    path component so resume/lookup can never escape the jobs directory."""
    safe = str(job_id or "").strip()
    if not safe or "/" in safe or "\\" in safe or safe in (".", ".."):
        raise ApiError("Invalid job id: %r" % (job_id or ""), 400)
    return os.path.join(jobs_dir(), safe + ".json")


def _job_record(job_id, kind, files, meta=None):
    now = time.time()
    job = {
        "id": job_id,
        "kind": kind,
        "status": "running",
        "total": len(files),
        "done": 0,
        "fail": 0,
        "files": [{"file": str(f or "").strip(), "status": "pending",
                   "error": "", "result": ""} for f in files],
        "created": now,
        "updated": now,
        "finished": None,
    }
    if meta:
        for k, v in meta.items():
            if k not in ("id", "kind", "status", "total", "done", "fail",
                         "files", "created", "updated", "finished"):
                job[k] = v
    return job


def save_durable_job(job):
    """Atomically persist a job record: write a .tmp then os.replace."""
    job["updated"] = time.time()
    jd = jobs_dir()
    os.makedirs(jd, exist_ok=True)
    path = durable_job_path(job["id"])
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(job, f, indent=2)
    os.replace(tmp, path)


def load_durable_job(job_id):
    try:
        path = durable_job_path(job_id)
    except ApiError:
        return None
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            job = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(job, dict) or job.get("id") != job_id:
        return None
    return job


def list_durable_jobs():
    jd = jobs_dir()
    if not os.path.isdir(jd):
        return []
    jobs = []
    for name in sorted(os.listdir(jd)):
        if not name.endswith(".json"):
            continue
        job = load_durable_job(name[:-5])
        if job is not None:
            job["interrupted"] = is_interrupted_job(job)
            jobs.append(job)
    jobs.sort(key=lambda j: j.get("created", 0), reverse=True)
    return jobs


def is_interrupted_job(job, started_at=None):
    """A job is interrupted when it never reached 'completed' and its last
    update predates the server start (or the explicitly supplied start)."""
    if not isinstance(job, dict):
        return False
    if job.get("status") == "completed":
        return False
    started = started_at if started_at is not None else SERVER_STARTED_AT
    if started is None:
        return False
    return float(job.get("updated") or 0) < float(started)


def find_interrupted_jobs(started_at=None):
    if started_at is None:
        started_at = SERVER_STARTED_AT
    return [j for j in list_durable_jobs() if is_interrupted_job(j, started_at)]


def update_durable_job_file(job_id, file_key, status, error="", result=""):
    """Mark one queued file done/failed and atomically persist the record."""
    with DURABLE_JOBS_LOCK:
        job = load_durable_job(job_id)
        if job is None:
            return False
        key = str(file_key or "").strip()
        files = job.setdefault("files", [])
        entry = None
        for f in files:
            if str(f.get("file") or "").strip() == key:
                entry = f
                break
        if entry is None:
            entry = {"file": key, "status": "pending", "error": "", "result": ""}
            files.append(entry)
        entry["status"] = status
        entry["error"] = str(error or "")
        entry["result"] = str(result or "")
        job["done"] = sum(1 for f in files if f.get("status") == "done")
        job["fail"] = sum(1 for f in files if f.get("status") == "failed")
        job["total"] = len(files)
        # A batch that has fully settled (every file done or failed) is
        # complete, even if the client crashed before calling anything else.
        if job["total"] > 0 and job["done"] + job["fail"] >= job["total"]:
            job["status"] = "completed"
            job["finished"] = time.time()
        save_durable_job(job)
    return True


def finish_durable_job(job_id, status="completed"):
    with DURABLE_JOBS_LOCK:
        job = load_durable_job(job_id)
        if job is None:
            return False
        job["status"] = status
        job["finished"] = time.time()
        save_durable_job(job)
    return True


# -- Presentations ----------------------------------------------------------
def presentations_path():
    # Like heroes, resolve from the request snapshot, refreshed by load_project.
    return os.path.join(project_dir(active_project().get("name", "the-waif")),
                        "presentations.json")


def load_presentations():
    try:
        with open(presentations_path(), encoding="utf-8") as f:
            store = json.load(f)
    except FileNotFoundError:
        return {"presentations": []}
    except (OSError, ValueError) as e:
        raise ApiError("Could not read presentations: %s" % e, 500)
    if not isinstance(store, dict) or not isinstance(store.get("presentations"), list):
        raise ApiError("Invalid presentations store", 500)
    return store


def save_presentations(store):
    """Atomically save; caller must hold PRESENTATIONS_LOCK."""
    path = presentations_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(store, f, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def presentation_text(value, message):
    if not isinstance(value, str) or not value.strip():
        raise ApiError(message, 400)
    return value.strip()


PRESENTATION_KINDS = ("frame", "ref", "generic")


def presentation_kind(value):
    """Validate an item kind; omitted means "frame", matching the add default."""
    kind = "frame" if value is None else value
    if kind not in PRESENTATION_KINDS:
        raise ApiError("Kind must be one of: %s" % ", ".join(PRESENTATION_KINDS), 400)
    return kind


def presentation_key(item):
    # Items are identified by (file, kind): a frame and a ref may share a name.
    return (item["file"], item.get("kind", "frame"))


def mutate_presentation(data, action):
    with PRESENTATIONS_LOCK:
        store = load_presentations()
        presentations = store["presentations"]
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if action == "create":
            name = presentation_text(data.get("name"), "Name is required")
            numbers = [int(m.group(1)) for p in presentations
                       if (m := re.fullmatch(r"pres_(\d+)", p.get("id", "")))]
            presentation = {"id": "pres_%d" % (max(numbers, default=0) + 1),
                            "name": name, "created": now, "updated": now,
                            "items": []}
            presentations.append(presentation)
        else:
            presentation = next((p for p in presentations
                                 if p["id"] == data.get("id")), None)
            if presentation is None:
                raise ApiError("Presentation not found", 404)
            items = presentation["items"]
            if action == "rename":
                presentation["name"] = presentation_text(data.get("name"), "Name is required")
            elif action == "delete":
                presentations.remove(presentation)
            elif action == "add":
                files = data.get("files")
                if not isinstance(files, list) or not files:
                    raise ApiError("Files are required", 400)
                files = [presentation_text(f, "File is required") for f in files]
                kind = presentation_kind(data.get("kind"))
                existing = {presentation_key(item) for item in items}
                for file in files:
                    key = (file, kind)
                    if key not in existing:
                        items.append({"file": file, "kind": kind,
                                      "caption": "", "added": now})
                        existing.add(key)
            elif action == "reorder":
                order = data.get("order")
                if not isinstance(order, list):
                    raise ApiError("Order must be a list", 400)
                # Entries are {file, kind} objects, or bare file names that
                # take the request-level kind (default "frame").
                default_kind = presentation_kind(data.get("kind"))
                keys = []
                for entry in order:
                    if isinstance(entry, dict):
                        keys.append((presentation_text(entry.get("file"), "File is required"),
                                     presentation_kind(entry.get("kind"))))
                    else:
                        keys.append((presentation_text(entry, "File is required"), default_kind))
                positions = {}
                for key in keys:
                    positions.setdefault(key, len(positions))
                items.sort(key=lambda item: positions.get(presentation_key(item), len(positions)))
            else:
                key = (presentation_text(data.get("file"), "File is required"),
                       presentation_kind(data.get("kind")))
                if action == "remove":
                    presentation["items"] = [item for item in items
                                             if presentation_key(item) != key]
                elif action == "caption":
                    caption = data.get("caption", "")
                    if not isinstance(caption, str):
                        raise ApiError("Caption must be a string", 400)
                    item = next((item for item in items if presentation_key(item) == key), None)
                    if item is None:
                        raise ApiError("File not found", 404)
                    item["caption"] = caption
            presentation["updated"] = now
        save_presentations(store)
        return {"ok": True} if action == "delete" else {"presentation": presentation}


def repoint_presentation_ref(old_rel, new_rel):
    """Follow a ref that moved inside the refs tree (move, archive, bin,
    restore) so presentations keep pointing at it. Best effort: the file has
    already moved on disk, so a bad presentations store must not fail it."""
    if old_rel == new_rel:
        return
    try:
        with PRESENTATIONS_LOCK:
            store = load_presentations()
            changed = False
            for presentation in store["presentations"]:
                keys = {presentation_key(item) for item in presentation["items"]}
                items = []
                for item in presentation["items"]:
                    if presentation_key(item) == (old_rel, "ref"):
                        changed = True
                        if (new_rel, "ref") in keys:
                            continue  # already in this deck under the new path
                        item = dict(item, file=new_rel)
                    items.append(item)
                presentation["items"] = items
            if changed:
                save_presentations(store)
    except (ApiError, OSError) as e:
        print("Warning: could not update presentations for moved ref: %s" % e)


PRESENTATION_PDF_DPI = 150
PRESENTATION_PDF_SIZE = (round(297 / 25.4 * PRESENTATION_PDF_DPI),
                         round(210 / 25.4 * PRESENTATION_PDF_DPI))
PRESENTATION_PDF_MARGIN = 75
PRESENTATION_CAPTION_LINES = 4   # longer captions are cut with an ellipsis
PRESENTATION_TITLE_LINES = 3
# First existing file wins: Linux (DejaVu), macOS, Windows. If none exist,
# Pillow's bundled default font is used, so export never fails on fonts.
PRESENTATION_FONTS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/Library/Fonts/Arial.ttf",
    "C:\\Windows\\Fonts\\arial.ttf",
)
PRESENTATION_BOLD_FONTS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "C:\\Windows\\Fonts\\arialbd.ttf",
)


# Wide-coverage fonts for text the main font can't draw (CJK, etc.). The
# first one that covers every character of a label/caption/title is used
# for that whole string; without any, missing characters render as boxes
# (the text layer still carries them, so search and copy still work).
PRESENTATION_FALLBACK_FONTS = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "C:\\Windows\\Fonts\\msyh.ttc",
    "C:\\Windows\\Fonts\\msgothic.ttc",
    "C:\\Windows\\Fonts\\malgun.ttf",
)
_MISSING_PROBE = "\U0010fffd"   # never assigned, so it always draws .notdef


def _glyph_signature(font, ch):
    left, top, right, bottom = font.getbbox(ch)
    im = Image.new("L", (max(1, right - left), max(1, bottom - top)))
    ImageDraw.Draw(im).text((-left, -top), ch, font=font, fill=255)
    return font.getlength(ch), im.size, im.tobytes()


def _font_covers(font, chars, cache):
    """How many of chars the font draws as a real glyph (not .notdef)."""
    known = cache.setdefault(("covers", id(font)), {})
    if None not in known:
        known[None] = _glyph_signature(font, _MISSING_PROBE)
    count = 0
    for ch in chars:
        if ch not in known:
            known[ch] = _glyph_signature(font, ch) != known[None]
        count += known[ch]
    return count


def _font_for_text(text, font, cache):
    """font if it covers text, else the fallback font that covers most of it.
    cache is the per-export fonts dict, so faces are loaded once per export."""
    chars = {ch for ch in str(text or "") if not ch.isspace()}
    best, best_n = font, _font_covers(font, chars, cache)
    if best_n == len(chars):
        return font
    for path in PRESENTATION_FALLBACK_FONTS:
        key = ("fallback", path, font.size)
        if key not in cache:
            try:
                cache[key] = ImageFont.truetype(path, font.size)
            except OSError:
                cache[key] = None
        alt = cache[key]
        if alt is None:
            continue
        n = _font_covers(alt, chars, cache)
        if n > best_n:
            best, best_n = alt, n
            if n == len(chars):
                break
    return best


def presentation_font(size, bold=False):
    for path in (PRESENTATION_BOLD_FONTS if bold else PRESENTATION_FONTS):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size)
    except TypeError:  # Pillow < 10.1 has no sized default font
        return ImageFont.load_default()


def presentation_image_path(item):
    """Resolve a presentation item exactly as the image-serving routes do."""
    rel = item.get("file") or ""
    if item.get("kind") == "generic":
        return generic_file_path(rel)
    base = refs_dir() if item.get("kind") == "ref" else frames_dir()
    filepath = safe_path(base, rel)
    if not filepath:
        filepath = find_in_tree(base, os.path.basename(rel))
    return filepath


def _text_width(draw, text, font):
    return draw.textbbox((0, 0), text, font=font)[2]


def _wrap_text(draw, text, font, max_width, max_lines):
    """Word-wrap text to max_width; past max_lines, cut the last line with
    an ellipsis. Words wider than a whole line are broken by character."""
    lines, line = [], ""
    for word in str(text or "").split():
        while _text_width(draw, word, font) > max_width and len(word) > 1:
            cut = len(word) - 1
            while cut > 1 and _text_width(draw, word[:cut], font) > max_width:
                cut -= 1
            if line:
                lines.append(line)
                line = ""
            lines.append(word[:cut])
            word = word[cut:]
        candidate = (line + " " + word).strip()
        if line and _text_width(draw, candidate, font) > max_width:
            lines.append(line)
            line = word
        else:
            line = candidate
    if line:
        lines.append(line)
    if len(lines) > max_lines:
        last = lines[max_lines - 1]
        while last and _text_width(draw, last + "…", font) > max_width:
            last = last[:-1].rstrip()
        lines = lines[:max_lines - 1] + [last + "…"]
    return lines


def _line_height(draw, font):
    return round(draw.textbbox((0, 0), "Ag", font=font)[3] * 1.25)


def presentation_item_label(item, by_file):
    """'Scene 7 · Shot 2' for frames with a CSV row, else the file name."""
    if item.get("kind", "frame") == "frame":
        row = by_file.get((item.get("file") or "").strip(), {})
        scene = (row.get("scene_number") or "").strip()
        shot = (row.get("shot_number") or "").strip()
        parts = (["Scene " + scene] if scene else []) + (["Shot " + shot] if shot else [])
        if parts:
            return " · ".join(parts)
    return os.path.basename(item.get("file") or "")


def render_presentation_page(image, label, caption, fonts):
    """One A4-landscape page: the image fitted above a label + caption block.
    Returns (page, texts) where texts are (x, baseline_y, line, font) for the
    PDF's searchable text layer."""
    page_w, page_h = PRESENTATION_PDF_SIZE
    margin = PRESENTATION_PDF_MARGIN
    page = Image.new("RGB", PRESENTATION_PDF_SIZE, "white")
    draw = ImageDraw.Draw(page)
    text_w = page_w - 2 * margin
    label_font = _font_for_text(label, fonts["bold"], fonts)
    caption_font = _font_for_text(caption, fonts["body"], fonts)
    label_lines = _wrap_text(draw, label, label_font, text_w, 1) if label else []
    caption_lines = _wrap_text(draw, caption, caption_font, text_w,
                               PRESENTATION_CAPTION_LINES) if caption else []
    label_h = _line_height(draw, label_font)
    body_h = _line_height(draw, caption_font)
    text_h = len(label_lines) * label_h + len(caption_lines) * body_h
    text_y = page_h - margin - text_h

    box_h = text_y - margin - (20 if text_h else 0)
    scale = min(text_w / image.width, box_h / image.height, 1.0)
    size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
    if size != image.size:
        image = image.resize(size, Image.Resampling.LANCZOS)
    page.paste(image, ((page_w - image.width) // 2,
                       margin + (box_h - image.height) // 2))

    texts = []
    y = text_y
    for lines, font, line_h, fill in ((label_lines, label_font, label_h, "black"),
                                      (caption_lines, caption_font, body_h, "#333333")):
        for line in lines:
            draw.text((margin, y), line, font=font, fill=fill)
            texts.append((margin, y + font.getmetrics()[0], line, font))
            y += line_h
    return page, texts


def render_presentation_title(name, subtitle, fonts):
    page_w, page_h = PRESENTATION_PDF_SIZE
    page = Image.new("RGB", PRESENTATION_PDF_SIZE, "white")
    draw = ImageDraw.Draw(page)
    title_font = _font_for_text(name, fonts["title"], fonts)
    sub_font = _font_for_text(subtitle, fonts["small"], fonts)
    lines = _wrap_text(draw, name, title_font, page_w - 2 * PRESENTATION_PDF_MARGIN,
                       PRESENTATION_TITLE_LINES) or [""]
    title_h = _line_height(draw, title_font)
    sub_h = _line_height(draw, sub_font)
    y = (page_h - len(lines) * title_h - 30 - sub_h) // 2
    texts = []

    def centred(line, font, fill):
        x = (page_w - _text_width(draw, line, font)) // 2
        draw.text((x, y), line, font=font, fill=fill)
        texts.append((x, y + font.getmetrics()[0], line, font))

    for line in lines:
        centred(line, title_font, "black")
        y += title_h
    y += 30
    centred(subtitle, sub_font, "#555555")
    return page, texts


def _glyphless_ttf():
    """A tiny valid TrueType font whose two glyphs are blank. The PDF text
    layer is drawn invisibly in it: a ToUnicode map makes the text
    searchable and copyable in any script, without embedding a real font
    (a CJK one is many MB)."""
    import struct
    tables = {
        b"cmap": struct.pack(">HHHHI", 0, 1, 3, 1, 12)
                 + struct.pack(">12H", 4, 24, 0, 2, 2, 0, 0, 0xFFFF, 0, 0xFFFF, 1, 0),
        b"glyf": b"\0\0\0\0",
        b"head": struct.pack(">IIIIHHqqhhhhHHhhh", 0x00010000, 0x00010000, 0,
                             0x5F0F3CF5, 0x000B, 1000, 0, 0, 0, -200, 500, 800,
                             0, 3, 2, 0, 0),
        b"hhea": struct.pack(">IhhhHhhhhhhhhhhhH", 0x00010000, 800, -200, 0, 500,
                             0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 2),
        b"hmtx": struct.pack(">HhHh", 500, 0, 500, 0),
        b"loca": struct.pack(">HHH", 0, 0, 0),
        b"maxp": struct.pack(">I14H", 0x00010000, 2, 0, 0, 0, 0, 2, 0, 0, 0, 0,
                             0, 0, 0, 0),
        b"name": struct.pack(">HHH", 0, 0, 6),
        b"post": struct.pack(">IIhhIIIII", 0x00030000, 0, -100, 50, 0, 0, 0, 0, 0),
    }

    def checksum(data):
        data += b"\0" * (-len(data) % 4)
        return sum(struct.unpack(">%dI" % (len(data) // 4), data)) & 0xFFFFFFFF

    n = len(tables)
    header = struct.pack(">IHHHH", 0x00010000, n, 128, 3, n * 16 - 128)
    offset = len(header) + 16 * n
    directory, body = b"", b""
    for tag in sorted(tables):
        data = tables[tag]
        directory += struct.pack(">4sIII", tag, checksum(data), offset + len(body), len(data))
        body += data + b"\0" * (-len(data) % 4)
    font = bytearray(header + directory + body)
    head_at = font.index(struct.pack(">I", 0x5F0F3CF5)) - 4
    font[head_at:head_at + 4] = struct.pack(">I", (0xB1B0AFBA - checksum(bytes(font))) & 0xFFFFFFFF)
    return bytes(font)


class StreamingPdfWriter:
    """Minimal PDF writer: each page is one full-page JPEG, written as soon
    as it is rendered, so a long deck holds one page in memory at a time
    (Pillow's save_all keeps every page until the end). Pages can be added
    in any order; finish() takes the reading order.

    Text drawn into a page can be passed to add_page; it is laid over the
    picture as invisible text (render mode 3, like an OCR'd scan) so it can
    be selected, searched and copied in any script."""

    def __init__(self, f, dpi):
        self.f = f
        self.dpi = dpi
        self.offsets = {}
        self.next_num = 3          # 1 = catalog, 2 = page tree
        # Type0 font, CIDFont, descriptor, font file, CID->GID map, ToUnicode
        self.font_nums = [self._alloc() for _ in range(6)]
        self.cids = {}             # (face, char) -> CID; CID n is chars[n - 1]
        self.chars, self.widths = [], []
        f.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")

    def _cid(self, font, ch):
        # Same character in two faces (bold/regular) gets two CIDs, because
        # its advance width differs; both map back to the same Unicode.
        key = (str(getattr(font, "path", id(font))), getattr(font, "index", 0), ch)
        if key not in self.cids:
            if len(self.chars) >= 0xFFFE:
                return 0
            self.chars.append(ch)
            self.widths.append(round(font.getlength(ch) * 1000 / font.size))
            self.cids[key] = len(self.chars)
        return self.cids[key]

    def _text_ops(self, texts, page_h):
        ops = []
        for x, baseline, line, font in texts:
            if not line:
                continue
            code = "".join("%04X" % self._cid(font, ch) for ch in line)
            ops.append(b"BT 3 Tr /F1 %.2f Tf %.2f %.2f Td <%s> Tj ET" % (
                font.size * 72 / self.dpi, x * 72 / self.dpi,
                (page_h - baseline) * 72 / self.dpi, code.encode()))
        return b"\n".join(ops)

    def _alloc(self):
        num = self.next_num
        self.next_num += 1
        return num

    def _object(self, num, body, stream=None):
        self.offsets[num] = self.f.tell()
        self.f.write(b"%d 0 obj\n" % num + body)
        if stream is not None:
            self.f.write(b"\nstream\n" + stream + b"\nendstream")
        self.f.write(b"\nendobj\n")

    def add_page(self, page, texts=()):
        """Write a rendered RGB page plus its (x, baseline_y, text, font)
        text layer in page pixels; returns its page object number."""
        buf = io.BytesIO()
        page.save(buf, "JPEG", quality=90)
        data = buf.getvalue()
        w_pt = page.width * 72 / self.dpi
        h_pt = page.height * 72 / self.dpi
        image_num, content_num, page_num = self._alloc(), self._alloc(), self._alloc()
        self._object(image_num, (
            b"<< /Type /XObject /Subtype /Image /Width %d /Height %d "
            b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode "
            b"/Length %d >>" % (page.width, page.height, len(data))), data)
        content = b"q %.2f 0 0 %.2f 0 0 cm /Im0 Do Q\n" % (w_pt, h_pt)
        content += self._text_ops(texts, page.height)
        self._object(content_num, b"<< /Length %d >>" % len(content), content)
        self._object(page_num, (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.2f %.2f] "
            b"/Resources << /XObject << /Im0 %d 0 R >> /Font << /F1 %d 0 R >> >> "
            b"/Contents %d 0 R >>"
            % (w_pt, h_pt, image_num, self.font_nums[0], content_num)))
        return page_num

    def _write_font(self):
        type0, cid_font, descriptor, font_file, cid_to_gid, to_unicode = self.font_nums
        ttf = _glyphless_ttf()
        self._object(font_file, b"<< /Length %d /Length1 %d >>" % (len(ttf), len(ttf)), ttf)
        gid_map = b"\0\0" + b"\0\1" * len(self.chars)   # every CID -> blank glyph 1
        self._object(cid_to_gid, b"<< /Length %d >>" % len(gid_map), gid_map)
        self._object(descriptor, (
            b"<< /Type /FontDescriptor /FontName /GlyphLessFont /Flags 5 "
            b"/FontBBox [0 -200 500 800] /ItalicAngle 0 /Ascent 800 /Descent -200 "
            b"/CapHeight 700 /StemV 80 /FontFile2 %d 0 R >>" % font_file))
        widths = (b"/W [1 [%s]] " % b" ".join(b"%d" % w for w in self.widths)
                  if self.widths else b"")
        self._object(cid_font, (
            b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /GlyphLessFont "
            b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
            b"/FontDescriptor %d 0 R /DW 500 %s/CIDToGIDMap %d 0 R >>"
            % (descriptor, widths, cid_to_gid)))
        pairs = ["<%04X> <%s>" % (cid, ch.encode("utf-16-be").hex().upper())
                 for cid, ch in enumerate(self.chars, 1)]
        blocks = "".join("%d beginbfchar\n%s\nendbfchar\n" % (len(chunk), "\n".join(chunk))
                         for chunk in (pairs[i:i + 100] for i in range(0, len(pairs), 100)))
        cmap = ("/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
                "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
                "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n"
                "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
                + blocks +
                "endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n").encode()
        self._object(to_unicode, b"<< /Length %d >>" % len(cmap), cmap)
        self._object(type0, (
            b"<< /Type /Font /Subtype /Type0 /BaseFont /GlyphLessFont /Encoding /Identity-H "
            b"/DescendantFonts [%d 0 R] /ToUnicode %d 0 R >>" % (cid_font, to_unicode)))

    def finish(self, page_order):
        self._write_font()
        kids = b" ".join(b"%d 0 R" % num for num in page_order)
        self._object(2, b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(page_order)))
        self._object(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        xref = self.f.tell()
        self.f.write(b"xref\n0 %d\n0000000000 65535 f \n" % self.next_num)
        for num in range(1, self.next_num):
            self.f.write(b"%010d 00000 n \n" % self.offsets[num])
        self.f.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
                     % (self.next_num, xref))


def _open_unique(directory, stem, ext):
    """Create and open a new file, adding -2, -3... rather than overwrite."""
    n = 1
    while True:
        filename = "%s%s%s" % (stem, "" if n == 1 else "-%d" % n, ext)
        try:
            return filename, open(os.path.join(directory, filename), "xb")
        except FileExistsError:
            n += 1


def build_presentation_pdf(presentation):
    """Build and save a presentation PDF, returning (filename, skipped)."""
    if Image is None:
        raise ApiError("Pillow is required for PDF export", 500)
    if not presentation.get("items"):
        raise ApiError("Nothing to export", 400)

    fonts = {"body": presentation_font(25), "bold": presentation_font(25, bold=True),
             "title": presentation_font(58, bold=True), "small": presentation_font(25)}
    with CSV_LOCK:
        csv_rows, _ = read_csv()
    by_file = {(row.get("output_file") or "").strip(): row for row in csv_rows}

    project = active_project().get("name", "the-waif")
    export_dir = os.path.join(project_dir(project), "exports")
    os.makedirs(export_dir, exist_ok=True)
    name = str(presentation.get("name") or "Presentation")
    filename, f = _open_unique(export_dir, "%s-%s" % (
        (_slug(name)[:80].rstrip("_") or "presentation"),
        time.strftime("%Y%m%d-%H%M%S")), ".pdf")
    path = os.path.join(export_dir, filename)
    skipped, item_pages = [], []
    try:
        with f:
            writer = StreamingPdfWriter(f, PRESENTATION_PDF_DPI)
            for item in presentation["items"]:
                filepath = presentation_image_path(item)
                if not filepath:
                    skipped.append(item.get("file", ""))
                    continue
                try:
                    with Image.open(filepath) as source:
                        rgba = source.convert("RGBA")
                    image = Image.new("RGB", rgba.size, "white")
                    image.paste(rgba, mask=rgba.getchannel("A"))
                except (OSError, ValueError, Image.DecompressionBombError):
                    skipped.append(item.get("file", ""))
                    continue
                page, texts = render_presentation_page(
                    image, presentation_item_label(item, by_file),
                    (item.get("caption") or "").strip(), fonts)
                item_pages.append(writer.add_page(page, texts))
            if not item_pages:
                raise ApiError("Nothing to export", 400)
            # The title page is written last (it needs the final count) but
            # placed first in the reading order.
            n = len(item_pages)
            subtitle = "%d item%s · %s · %s" % (n, "" if n == 1 else "s", project,
                                                time.strftime("%d %b %Y"))
            title = writer.add_page(*render_presentation_title(name, subtitle, fonts))
            writer.finish([title] + item_pages)
    except BaseException:
        os.unlink(path)
        raise
    return filename, skipped


# -- Hero assets ------------------------------------------------------------
# hero_assets.json: a list of {id, name, type, category, description,
# breakdown, colors, notes, ref_image, archived, updated}. Heroes are
# taggable on shots (hero_tags CSV column) and their descriptions are
# appended to generation prompts for consistency across renders.
def heroes_path():
    return os.path.join(project_dir(active_project().get("name", "the-waif")),
                        "hero_assets.json")


def load_heroes():
    try:
        with open(heroes_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def save_heroes(heroes):
    # REQUIRES: HEROES_LOCK held by caller (every mutation path takes it).
    # SIDE EFFECTS: atomically rewrites hero_assets.json.
    os.makedirs(os.path.dirname(heroes_path()), exist_ok=True)
    tmp = heroes_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(heroes, f, indent=2)
    os.replace(tmp, heroes_path())


def hero_by_id(heroes, hero_id):
    for h in heroes:
        if h.get("id") == hero_id:
            return h
    return None


def hero_ref_category(hero):
    """Reference-tree subdirectory a hero's generated thumbnail belongs in.
    Prefer the hero's explicit category when it's a known root, else map
    from its type; everything else falls back to hero_props (the Props
    tab)."""
    cat = (hero.get("category") or "").strip()
    if cat in REF_ROOT_CATEGORIES:
        return cat
    t = (hero.get("type") or "").strip().lower()
    return {"character": "characters", "location": "locations",
            "vehicle": "vehicles"}.get(t, "hero_props")


def shot_hero_tags(shot):
    # CONTRACT: the hero_tags CSV column is a comma-separated list of hero
    # NAMES or IDS ("Ben — Motel, hero_3"); both are matched case-sensitively
    # by hero_fragments/taggedShotsFor. The frontend writes names.
    return [t.strip() for t in (shot.get("hero_tags") or "").split(",")
            if t.strip()]


# -- Consistency contact-sheet helpers --------------------------------------
# The Consistency tab flags drift by comparing a shot's curated_description
# against the first two "significant" words of the tagged hero's description.
# Significant means alphabetic, at least three letters, and not a structural
# or common English function word. Hero descriptions in this app start with
# VARIANT — <name> (Sc. ...), so skipping the structural words lands on the
# variant-specific terms (motel, divorce, cabin, mechanic, arrival, ...).
HERO_KEYWORD_STOP_WORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "at", "for",
    "with", "from", "by", "as", "is", "are", "was", "were", "be", "been",
    "his", "her", "their", "its", "that", "this", "these", "those", "then",
    "than", "over", "under", "into", "onto", "across", "through", "between",
    "during", "before", "after", "all", "each", "every", "some", "any", "no",
    "not", "none", "one", "two", "three", "first", "second",
    # Structural words used by hero description templates.
    "variant", "common", "base", "shared", "invariant", "variants",
}

_HERO_KEYWORD_RE = re.compile(r"[a-z]+(?:['\-][a-z]+)*")


def hero_description_keywords(hero):
    """Return the first two significant words of a hero's description.

    Used by the Consistency tab drift flag. Words are lowercased alphabetic
    tokens of at least three letters, excluding common English function words
    and the structural words in hero description templates.
    """
    desc = (hero.get("description") or "").lower()
    keywords = []
    for match in _HERO_KEYWORD_RE.finditer(desc):
        word = match.group(0).strip("'-")
        if len(word) < 3:
            continue
        if word in HERO_KEYWORD_STOP_WORDS:
            continue
        keywords.append(word)
        if len(keywords) == 2:
            break
    return keywords


def shot_mentions_hero_keywords(shot, hero):
    """Return True when the shot's curated_description mentions at least one
    of the hero's two significant description keywords. A hero with no
    description keywords cannot be drift-checked, so the shot passes.
    """
    keywords = hero_description_keywords(hero)
    if not keywords:
        return True
    text = (shot.get("curated_description") or "").lower()
    return any(k in text for k in keywords)


def shots_tagged_with_hero(rows, hero):
    """Return every non-archived shot tagged with hero (by id or name),
    sorted by shot_number ascending (numeric, stable for CSV order)."""
    hero_id = hero.get("id")
    hero_name = hero.get("name")
    tagged = [
        r for r in rows
        if (r.get("status") or "").strip().lower() != "archived"
        and (hero_id in shot_hero_tags(r) or hero_name in shot_hero_tags(r))
    ]
    tagged.sort(key=lambda r: safe_int(r.get("shot_number"), 0))
    return tagged


def hero_fragments(shot):
    """Prompt fragments for every hero tagged on the shot — this is what
    keeps a hero asset looking the same across generations."""
    tags = shot_hero_tags(shot)
    if not tags:
        return []
    frags = []
    for h in load_heroes():
        if h.get("archived"):
            continue
        if h.get("id") in tags or h.get("name") in tags:
            bits = [(h.get("description") or "").strip()]
            if h.get("breakdown"):
                bits.append("Details: " + h["breakdown"])
            if h.get("colors"):
                bits.append("Color palette: " + h["colors"])
            body = ". ".join(b for b in bits if b)
            if body:
                frags.append("%s (%s): %s" % (h.get("name", "?"),
                                              h.get("type", "asset"), body))
    return frags


# -- Shotlist (24-column VFX breakdown) -------------------------------------
SHOTLIST_COLUMNS = [
    "Order", "Scene", "Setup", "I/E", "Location", "Time of Day",
    "Description", "Fountain Excerpt", "Shot Type/Framing", "Camera Movement",
    "Lens/Focal Length", "Camera Angle", "Characters in Shot",
    "Duration(seconds)", "Page(s)", "Length(8ths)", "Shoot Day",
    "Sequence", "VFX Work", "Complexity", "Asset(s)",
    "Notes/Assumptions", "Shot Count", "Cost Each", "Cost Gross",
]
SHOTLIST_FLOAT = {"Order", "Duration(seconds)", "Length(8ths)",
                  "Cost Each", "Cost Gross"}
SHOTLIST_INT = {"Shot Count"}


def coerce_shotlist_value(col, value):
    """Normalize typed columns; blanks stay blank, garbage raises."""
    v = str(value if value is not None else "").strip()
    if not v:
        return ""
    if col in SHOTLIST_FLOAT:
        try:
            f = float(v)
        except ValueError:
            raise ApiError("%s must be a number, got %r" % (col, v))
        return ("%g" % f)
    if col in SHOTLIST_INT:
        try:
            return str(int(float(v)))
        except ValueError:
            raise ApiError("%s must be an integer, got %r" % (col, v))
    return v


def read_shotlist():
    path = shotlist_path()
    if not path or not os.path.exists(path):
        return []
    with open(path, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
    for r in rows:
        r.pop(None, None)
        for c in SHOTLIST_COLUMNS:
            if r.get(c) is None:
                r[c] = ""
    return rows


def write_shotlist(rows):
    # REQUIRES: SHOTLIST_LOCK held by caller.
    _write_csv_file(shotlist_path(), rows, SHOTLIST_COLUMNS)


def next_shotlist_order(rows):
    top = 0.0
    for r in rows:
        try:
            top = max(top, float(r.get("Order") or 0))
        except ValueError:
            pass
    return float(int(top) + 1)


def sort_shotlist(rows):
    def keyf(r):
        try:
            return float(r.get("Order") or 0)
        except ValueError:
            return 0.0
    rows.sort(key=keyf)


def shotlist_row_still_rel(row, shots):
    """Frames-dir-relative still path for a shotlist row, or "" when nothing
    resolves. Primary join: the shot whose output_file equals the row's Setup
    (both stripped, exact) - the same identity api_shotlist_sync uses.
    Fallback (the rule the UI's slThumbCell follows via sceneThumbs): the
    first shot whose scene_number equals the row's Scene. output_file is
    already relative to the frames dir; no disk check happens here."""
    setup = (row.get("Setup") or "").strip()
    if setup:
        for s in shots:
            of = (s.get("output_file") or "").strip()
            if of and of == setup:
                return of
    scene = (row.get("Scene") or "").strip()
    if scene:
        for s in shots:
            if (s.get("scene_number") or "").strip() == scene:
                return (s.get("output_file") or "").strip()
    return ""


def shotlist_still_url(rel):
    """Root-relative /api/thumb/frame/ URL for a still path ("" when none).
    The route builds the thumbnail on demand (make_thumbnail falls back to
    the source), so the thumb file need not exist on disk."""
    if not rel:
        return ""
    return "/api/thumb/frame/" + urllib.parse.quote(rel, safe="/")



def parse_slugline(loc):
    """'INT. KITCHEN - HOUSE - DAY' -> ('INT', 'KITCHEN - HOUSE', 'Day')."""
    m = re.match(r"^\s*(INT\.?\s*/\s*EXT\.?|EXT\.?\s*/\s*INT\.?|I/E|INT|EXT)"
                 r"[\.\s]+(.*)$", loc or "", re.I)
    ie, rest = "", (loc or "").strip()
    if m:
        tok = m.group(1).upper().replace(" ", "").rstrip(".")
        ie = tok if tok in ("INT", "EXT") else "I/E"
        rest = m.group(2).strip()
    parts = [p.strip() for p in rest.split(" - ") if p.strip()]
    tod = ""
    if parts and parts[-1].upper() in ("DAY", "NIGHT", "SUNSET", "SUNRISE",
                                       "DUSK", "DAWN", "MORNING", "EVENING",
                                       "CONTINUOUS", "LATER"):
        tod = parts[-1].title()
        parts = parts[:-1]
    return ie, " - ".join(parts), tod


def shot_to_shotlist_row(shot, order):
    """Seed a shotlist row from a Shots-tab shot ('initially informed by
    what's created in the Shots area')."""
    ie, loc, tod = parse_slugline(shot.get("location") or "")
    desc = (shot.get("curated_description") or
            shot.get("verbatim_instructions") or "")
    scene_text = canon_scene_text(shot.get("scene_number"))
    row = {c: "" for c in SHOTLIST_COLUMNS}
    row.update({
        "Order": "%g" % order,
        "Scene": shot.get("scene_number") or "",
        "Setup": shot.get("output_file") or "",
        "I/E": ie,
        "Location": loc or (shot.get("location") or ""),
        "Time of Day": tod,
        "Description": desc.strip()[:500],
        "Fountain Excerpt": scene_text[:250],
        "Lens/Focal Length": shot.get("lens") or "",
        "Characters in Shot": shot.get("characters") or "",
        "Asset(s)": shot.get("hero_tags") or "",
        "Shot Count": "1",
        "Cost Each": "0",
        "Cost Gross": "0",
    })
    if scene_text:
        # Rough page estimate: ~2500 chars per screenplay page, floor 1/8.
        pages = max(0.125, round(len(scene_text) / 2500.0, 3))
        row["Page(s)"] = "%g" % pages
        row["Length(8ths)"] = "%g" % round(pages * 8, 3)
    return row


# -- Job registry (long-running background work) -----------------------------
JOBS = {}


def new_job(kind, total, files=None, meta=None):
    """Create an in-memory job for /api/job_status and, when ``files`` is
    supplied, a durable JSON record under the project's jobs/ directory."""
    job_id = new_job_id(kind)
    if files is not None:
        with DURABLE_JOBS_LOCK:
            save_durable_job(_job_record(job_id, kind, files, meta))
    with JOBS_LOCK:
        JOBS[job_id] = {"id": job_id, "kind": kind, "total": total,
                        "done": 0, "errors": [], "files": [],
                        "status": "running", "started": time.time()}
        # keep the registry from growing forever
        if len(JOBS) > 50:
            for k in sorted(JOBS, key=lambda k: JOBS[k]["started"])[:-50]:
                del JOBS[k]
    return job_id


def job_step(job_id, file=None, error=None, file_key=None, status=None):
    """Advance both the in-memory registry and (when present) the durable
    job record. ``file_key`` is the queued file name in the durable record;
    ``status`` is 'done' or 'failed'."""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job:
            job["done"] += 1
            if file:
                job["files"].append(file)
            if error:
                job["errors"].append(error)
    if file_key is not None and status in ("done", "failed"):
        update_durable_job_file(job_id, file_key, status,
                                error=error or "", result=file or "")


def job_finish(job_id, status="done"):
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id]["status"] = status
    # Durable records use the canonical terminal state 'completed'.
    durable_status = "completed" if status in ("done", "completed") else status
    finish_durable_job(job_id, durable_status)


# -- Periodic backups --------------------------------------------------------
_BACKUP_MTIMES = {}


def backup_all_projects():
    """Snapshot every project's CSVs + hero JSON into per-type subdirectories
    backups/<project>/{shots,shotlist,heroes}/ whenever they changed since the
    last pass. Each subdirectory is pruned independently by count (BACKUP_KEEP
    per type), never the most recent ones — so a churny file can't evict the
    only backup of a rarely-changed one."""
    for name in list_projects():
        try:
            with open(settings_path(name), encoding="utf-8") as f:
                s = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        # (source path, per-type subdirectory) — one bucket per file kind.
        targets = [
            (s.get("csv_path"), "shots"),
            (s.get("shotlist_path"), "shotlist"),
            (os.path.join(project_dir(name), "hero_assets.json"), "heroes"),
        ]
        base_dir = os.path.join(BACKUPS_DIR, name)
        for p, subdir in targets:
            if not p or not os.path.isfile(p):
                continue
            dest_dir = os.path.join(base_dir, subdir)
            try:
                mt = os.path.getmtime(p)
                if _BACKUP_MTIMES.get(p) == mt:
                    continue
                os.makedirs(dest_dir, exist_ok=True)
                ts = time.strftime("%Y%m%d_%H%M%S")
                dest = os.path.join(dest_dir,
                                    "%s.%s" % (ts, os.path.basename(p)))
                shutil.copy2(p, dest)
                _BACKUP_MTIMES[p] = mt
            except OSError:
                continue
            try:
                snaps = sorted(os.listdir(dest_dir))
                for old in snaps[:-BACKUP_KEEP]:
                    os.remove(os.path.join(dest_dir, old))
            except OSError:
                pass


def _backup_loop():
    while True:
        time.sleep(BACKUP_INTERVAL)
        try:
            backup_all_projects()
        except Exception as e:
            print("Backup pass failed: %s" % e)


def start_backup_thread():
    t = threading.Thread(target=_backup_loop, daemon=True)
    t.start()


# -- CSV layer -------------------------------------------------------------
CSV_COLUMNS = [
    "scene_number", "shot_number", "generation_number", "verbatim_instructions",
    "lens", "aspect_ratio", "quality", "model", "curated_description",
    "fountain_description", "fountain_text", "iteration_history",
    "characters", "location", "generation_method", "iteration_count",
    "source_frame", "estimated_cost", "prompt", "output_file", "status",
    "created_at", "endpoint", "version_history", "hero_tags", "shotlist_ref",
    "carry_over", "scene_order", "archived_by",
]


def read_csv():
    """REQUIRES: hold CSV_LOCK for any read-modify-write cycle (a bare
    read for display may skip it, but every mutation path in this file
    reads AND writes under one CSV_LOCK acquisition).

    Read rows + fieldnames. Missing columns are added in memory only and
    persisted on the next write (the old version rewrote the CSV on every
    GET when migrating, which is wasteful and racy)."""
    path = csv_path()
    if not os.path.exists(path):
        return [], list(CSV_COLUMNS)
    with open(path, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        fieldnames = list(reader.fieldnames) if reader.fieldnames else list(CSV_COLUMNS)
    for c in CSV_COLUMNS:
        if c not in fieldnames:
            fieldnames.append(c)
    for r in rows:
        r.pop(None, None)  # DictReader stores overflow cells under None
        for c in fieldnames:
            if r.get(c) is None:
                r[c] = ""
    return rows, fieldnames


def parse_cost(value):
    """Return an estimated_cost value as a float. Accepts '$0.07', '0.07',
    numeric values, and blanks (0.0 for anything unparsable)."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    raw = str(value).strip().replace("$", "").replace(",", "")
    if not raw:
        return 0.0
    try:
        return float(raw)
    except ValueError:
        return 0.0


def _cost_bucket(buckets, key, cost):
    """Accumulate ``cost`` into a {key: {'cost': float, 'shots': int}} map."""
    if key not in buckets:
        buckets[key] = {"cost": 0.0, "shots": 0}
    buckets[key]["cost"] += cost
    buckets[key]["shots"] += 1


def _cost_rollup(buckets, key_name):
    """Convert a bucket map into a list sorted by cost descending (ties by
    key ascending) for stable, deterministic responses and tables."""
    return sorted(
        ({"cost": round(v["cost"], 2), "shots": v["shots"],
          key_name: k} for k, v in buckets.items()),
        key=lambda item: (-item["cost"], str(item[key_name])),
    )


def aggregate_costs(rows):
    """Aggregate estimated_cost over all non-archived shots.

    Returns total_cost plus rollups by scene_number, character (hero_tags),
    model, and day (created_at date). Each shot's cost is attributed to every
    hero tag it carries, so character rollup sums can exceed total_cost when
    shots have multiple heroes — that is expected for a spend-by-character
    view. Archived shots (status == 'archived') are excluded entirely.
    """
    scene_buckets, character_buckets = {}, {}
    model_buckets, day_buckets = {}, {}
    total = 0.0
    shot_count = 0
    for r in rows:
        if (r.get("status") or "").strip().lower() == "archived":
            continue
        cost = parse_cost(r.get("estimated_cost"))
        total += cost
        shot_count += 1
        _cost_bucket(scene_buckets,
                     (r.get("scene_number") or "").strip(), cost)
        _cost_bucket(model_buckets,
                     (r.get("model") or "").strip(), cost)
        created = (r.get("created_at") or "").strip()
        _cost_bucket(day_buckets, created[:10], cost)
        seen = set()
        for tag in shot_hero_tags(r):
            if tag in seen:
                continue
            seen.add(tag)
            _cost_bucket(character_buckets, tag, cost)
    return {
        "total_cost": round(total, 2),
        "shot_count": shot_count,
        "by_scene": _cost_rollup(scene_buckets, "scene_number"),
        "by_character": _cost_rollup(character_buckets, "character"),
        "by_model": _cost_rollup(model_buckets, "model"),
        "by_day": _cost_rollup(day_buckets, "date"),
    }


def _write_csv_file(path, rows, fieldnames):
    """REQUIRES: caller holds the lock guarding this file (CSV_LOCK for the
    shots CSV, SHOTLIST_LOCK for the shotlist). SIDE EFFECTS: writes the CSV
    atomically AND drops a snapshot into <dir>/.csv_backups/, pruning old
    ones.

    Atomic CSV write with a timestamped backup beside it. Prunes that
    file's backups older than 7 days, keeps at most 50 per file."""
    csv_dir = os.path.dirname(os.path.abspath(path))
    stem = os.path.splitext(os.path.basename(path))[0]
    backup_dir = os.path.join(csv_dir, ".csv_backups")
    try:
        os.makedirs(backup_dir, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        backup_path = os.path.join(backup_dir, "%s.%s.csv" % (stem, ts))
        with open(backup_path, "w", newline="", encoding="utf-8") as bf:
            bw = csv.DictWriter(bf, fieldnames=fieldnames, extrasaction="ignore")
            bw.writeheader()
            bw.writerows(rows)
        now = time.time()
        mine = [b for b in sorted(os.listdir(backup_dir))
                if b.startswith(stem + ".")]
        for b in mine:
            fp = os.path.join(backup_dir, b)
            if now - os.path.getmtime(fp) > 7 * 86400:
                os.remove(fp)
        mine = [b for b in sorted(os.listdir(backup_dir))
                if b.startswith(stem + ".")]
        if len(mine) > 50:
            for old in mine[:-50]:
                os.remove(os.path.join(backup_dir, old))
    except OSError:
        pass  # a backup failure must never block the main write

    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)


def write_csv(rows, fieldnames):
    # REQUIRES: CSV_LOCK held by caller.
    # Last line of defence for the identity invariant: whatever path wrote
    # it, a repeated output_file is split (with its own copy of the image)
    # before it reaches disk.
    for old, new in fix_duplicate_files(rows):
        print("Duplicate output_file %s: second row renamed to %s" % (old, new))
    _write_csv_file(csv_path(), rows, fieldnames)


def csv_bytes(rows, fieldnames):
    """Serialize rows to CSV bytes (for exports)."""
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode()


# -- Board identity and order ----------------------------------------------------
# shot_number is a storyboard's permanent, cumulative ID: unique across the
# board, assigned once (max + 1) and never renumbered or reused. The board is
# shown in screenplay scene order, then by scene_order within each scene;
# reordering only ever rewrites scene_order inside one scene. output_file is
# a row's identity key and must be unique (blank is allowed).
def _num(v, default=None):
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return default


SHOT_STATUSES = ("pending", "generated", "edited", "archived")
RETIRED_STATUSES = ("curated", "selected", "approved")


def next_shot_number(rows):
    numbers = [n for n in (_num(r.get("shot_number")) for r in rows) if n is not None]
    return int(max(numbers, default=0)) + 1


def scene_rank_map():
    """{scene number: position} in screenplay order, if a draft or canon is known."""
    try:
        scenes = canon_scenes()
    except Exception:
        scenes = []
    return {str(s["id"]).strip().upper(): i for i, s in enumerate(scenes)}


def _natural_scene(sc):
    m = re.match(r"(\d+)(.*)", sc)
    return (int(m.group(1)), m.group(2)) if m else (10 ** 9, sc)


def scene_sort_key(scene, ranks=None):
    """Draft scenes by draft position; others just after the nearest draft
    scene numerically before them (same rule as sceneRank in index.html)."""
    sc = (scene or "").strip().upper()
    if not sc:
        return (10 ** 9, 0, "")
    ranks = ranks or {}
    if sc in ranks:
        return (ranks[sc], 0, "")
    nat = _natural_scene(sc)
    after = max((i for k, i in ranks.items() if _natural_scene(k) < nat), default=-1)
    return (after + 0.5,) + nat


def board_sort_key(row, ranks=None, index=0):
    return (scene_sort_key(row.get("scene_number"), ranks),
            _num(row.get("scene_order"), 10 ** 9),
            _num(row.get("shot_number"), 10 ** 9), index)


def scene_rows(rows, scene):
    sc = (scene or "").strip().upper()
    return [r for r in rows if (r.get("scene_number") or "").strip().upper() == sc]


def place_in_scene(rows, row, after=None):
    """Give row a scene_order in its scene: right after `after` (a row in the
    same scene), else at the end. Later rows in the scene shift down one."""
    peers = [r for r in scene_rows(rows, row.get("scene_number")) if r is not row]
    if after is not None and after in peers:
        pos = _num(after.get("scene_order"), 0) + 1
        for r in peers:
            if _num(r.get("scene_order"), 0) >= pos:
                r["scene_order"] = "%d" % (_num(r.get("scene_order"), 0) + 1)
        row["scene_order"] = "%d" % pos
    else:
        row["scene_order"] = "%d" % (int(max((_num(r.get("scene_order"), 0) for r in peers),
                                             default=0)) + 1)


def _copy_frame(src_name, new_name):
    """Copy a frame image to a new name (never move or delete)."""
    fd = frames_dir()
    src = safe_path(fd, src_name) or find_in_tree(fd, os.path.basename(src_name))
    if src and os.path.isfile(src):
        dest = os.path.join(os.path.dirname(src), os.path.basename(new_name))
        if not os.path.exists(dest):
            shutil.copy2(src, dest)
        return True
    return False


def fix_duplicate_files(rows):
    """Give every repeat of an output_file its own name and its own copy of
    the image, so two storyboards never share one identity. The first row
    keeps the name. Returns [(old, new), ...]."""
    taken = {(r.get("output_file") or "").strip() for r in rows}
    seen, fixed = set(), []
    for r in rows:
        of = (r.get("output_file") or "").strip()
        if not of:
            continue
        if of not in seen:
            seen.add(of)
            continue
        base, ext = os.path.splitext(of)
        n = 2
        while True:
            new = "%s_dup%d%s" % (base, n, ext)
            if new not in taken and not os.path.exists(os.path.join(frames_dir(), new)):
                break
            n += 1
        _copy_frame(of, new)
        r["output_file"] = new
        taken.add(new)
        fixed.append((of, new))
    return fixed


def normalize_board(rows):
    """Bring a board up to the invariants above. Idempotent; returns what it
    changed. Per scene, scene_order follows the old shot numbers; shot
    numbers, if not already unique, are renumbered once in board order."""
    report = {"duplicates": fix_duplicate_files(rows), "renumbered": 0, "ordered": 0,
              "statuses": 0}
    # curated / selected / approved were retired: a storyboard is pending
    # until it has an image, then generated (or edited), or archived.
    for r in rows:
        if (r.get("status") or "").strip().lower() in RETIRED_STATUSES:
            r["status"] = "generated" if frame_exists(r.get("output_file")) else "pending"
            report["statuses"] += 1
    by_scene = {}
    for i, r in enumerate(rows):
        by_scene.setdefault((r.get("scene_number") or "").strip().upper(), []).append((i, r))
    for members in by_scene.values():
        orders = [_num(r.get("scene_order")) for _, r in members]
        if all(o is not None for o in orders) and len(set(orders)) == len(orders):
            continue
        members.sort(key=lambda ir: (_num(ir[1].get("scene_order"), 10 ** 9),
                                     _num(ir[1].get("shot_number"), 10 ** 9), ir[0]))
        for pos, (_, r) in enumerate(members, 1):
            if r.get("scene_order") != str(pos):
                r["scene_order"] = str(pos)
                report["ordered"] += 1
    numbers = [_num(r.get("shot_number")) for r in rows]
    if rows and (None in numbers or len(set(numbers)) != len(numbers)):
        ranks = scene_rank_map()
        ordered = sorted(enumerate(rows), key=lambda ir: board_sort_key(ir[1], ranks, ir[0]))
        for n, (_, r) in enumerate(ordered, 1):
            if r.get("shot_number") != str(n):
                r["shot_number"] = str(n)
                report["renumbered"] += 1
    return report


def ensure_board_invariants():
    """Run normalize_board on the active project's CSV. Before the first
    write that renumbers or renames, the untouched CSV is kept beside it as
    <name>.before-board-fix-<time>.csv (outside the pruned backup folder)."""
    with CSV_LOCK:
        rows, fieldnames = read_csv()
        if not rows:
            return None
        before = [dict(r) for r in rows]
        report = normalize_board(rows)
        if rows == before:
            return report
        path = csv_path()
        keep = "%s.before-board-fix-%s.csv" % (os.path.splitext(path)[0],
                                               time.strftime("%Y%m%d-%H%M%S"))
        if os.path.exists(path) and (report["renumbered"] or report["duplicates"]):
            shutil.copy2(path, keep)
            report["kept"] = keep
        write_csv(rows, fieldnames)
    if report["duplicates"] or report["renumbered"]:
        print("Board fixed: %d duplicate file name(s) %s, %d shot number(s) renumbered%s"
              % (len(report["duplicates"]), report["duplicates"], report["renumbered"],
                 " (original kept at %s)" % report["kept"] if report.get("kept") else ""))
    return report


def find_row_by_file(rows, output_file):
    """Return (row_index, row) or (None, None)."""
    target = (output_file or "").strip()
    for i, r in enumerate(rows):
        if (r.get("output_file") or "").strip() == target:
            return i, r
    return None, None


def find_row_by_file_or_history(rows, output_file):
    """Return the row currently owning ``output_file``.

    A shot's current output_file changes every time a concurrent
    generate/edit commits a new version. The old filename is moved into
    version_history, so a request that started from ``_v1`` can still find
    its shot after another request has already bumped it to ``_v2``.
    Current-output_file matches win; otherwise a single version_history
    match is followed. Raises ApiError if the version is ambiguous.
    """
    target = (output_file or "").strip()
    if not target:
        return None, None
    idx, row = find_row_by_file(rows, target)
    if idx is not None:
        return idx, row
    matches = []
    for i, r in enumerate(rows):
        try:
            history = json.loads(r.get("version_history") or "[]")
        except (TypeError, json.JSONDecodeError):
            history = []
        if not isinstance(history, list):
            history = []
        if target in [str(h or "").strip() for h in history]:
            matches.append((i, r))
    if not matches:
        return None, None
    if len(matches) > 1:
        raise ApiError("Multiple shots claim version " + target, 409)
    return matches[0]


def resolve_shot_row(rows, data):
    """Resolve a shot for a generate/edit request.

    output_file is the preferred key, but a concurrent request may have
    already bumped the shot while this request was in flight. In that case
    the requested filename lives in version_history, so follow it to the
    current row instead of 404ing/409ing a request that targeted the same
    shot only a moment earlier.
    """
    output_file = (data.get("output_file") or "").strip()
    if output_file:
        idx, row = find_row_by_file_or_history(rows, output_file)
        if idx is None:
            raise ApiError("Shot not found: " + output_file, 404)
        return idx, row
    return resolve_row(rows, data)


def resolve_row(rows, data):
    """Locate a shot by output_file (preferred — stable across client-side
    sorting) or row_index (CSV order). Raises ApiError if not found.

    CONTRACT with the frontend (payloadFor() in index.html): the payload is
    EITHER {"output_file": "<name>"} for a normally-keyed row, OR
    {"row_index": <int>} for rows whose output_file is blank or a duplicate
    (output_file resolves to the FIRST match only, so duplicates must come
    in by index). row_index is an index into raw CSV order — the order
    GET /api/shots returns — NOT the sorted/filtered grid order."""
    output_file = (data.get("output_file") or "").strip()
    if output_file:
        idx, row = find_row_by_file(rows, output_file)
        if idx is None:
            raise ApiError("Shot not found: " + output_file, 404)
        return idx, row
    idx = data.get("row_index")
    if idx is None:
        raise ApiError("Missing output_file or row_index")
    if not isinstance(idx, int) or idx < 0 or idx >= len(rows):
        raise ApiError("Row index out of range")
    return idx, rows[idx]


def _shot_signature(row):
    """A content fingerprint used to detect that a row_index no longer refers
    to the same shot after a lock was released (e.g. across the multi-minute
    OpenAI call). Built from fields that identify a shot but don't change
    during generation."""
    return tuple((row.get(f) or "") for f in
                 ("scene_number", "shot_number", "verbatim_instructions"))


# -- Scene data ------------------------------------------------------------
SCENE_TEXT = {}


def _load_scene_text():
    global SCENE_TEXT
    sp = os.path.join(SCRIPT_DIR, "scene_text.json")
    try:
        if os.path.exists(sp):
            with open(sp, encoding="utf-8") as sf:
                SCENE_TEXT = json.load(sf)
    except (OSError, json.JSONDecodeError) as e:
        print("Warning: could not load scene_text.json: %s" % e)


# Fountain scene -> location lookup (from THE WAIF numbered draft).
# NOTE: intentionally sparse — scenes 79, 81, 83, 86, 88, 90 and 231 have no
# slug of their own in the draft, and nothing exists past 278. Unknown
# scenes fall back to keyword inference from the shot instructions
# (see infer_location).
SCENE_LOOKUP = {
    "1": {"location": 'INT. MASTER BEDROOM - HOUSE - NIGHT'},
    "2": {"location": 'INT. CORRIDOR - HOUSE - NIGHT'},
    "3": {"location": "INT. JACK'S BEDROOM - HOUSE - NIGHT"},
    "4": {"location": "INT. JACK'S BEDROOM - HOUSE - DAY"},
    "5": {"location": 'INT. KITCHEN - HOUSE - DAY'},
    "6": {"location": 'EXT. SUBURBAN HOME - DAY'},
    "7": {"location": 'EXT. UPSTATE NEW YORK - DAY'},
    "8": {"location": 'INT. FORESTER (MOVING) - DAY'},
    "9": {"location": 'EXT. NEW YORK - DAY'},
    "10": {"location": 'INT. FORESTER (MOVING) - DAY'},
    "11": {"location": 'INT. MOTEL ROOM - DAY'},
    "12": {"location": 'INT. BATHROOM - MOTEL ROOM - DAY'},
    "13": {"location": 'INT. MOTEL ROOM - DAY'},
    "14": {"location": 'EXT. MOTEL - DAY'},
    "15": {"location": 'INT. PICKUP (MOVING) - NEW YORK STATE - DAY'},
    "16": {"location": 'EXT. MUNICIPAL COURT BUILDING - DAY'},
    "17": {"location": 'INT. CONFERENCE ROOM - COURT BUILDING - DAY'},
    "18": {"location": 'INT. CAFETERIA - COURT BUILDING - DAY'},
    "19": {"location": 'INT. CORRIDOR - COURT BUILDING - DAY'},
    "20": {"location": 'EXT. PARKING LOT - COURT BUILDING - DAY'},
    "21": {"location": 'INT. PICKUP (MOVING) - COURT BUILDING - DAY'},
    "22": {"location": 'EXT. DARK WATER - DAY'},
    "23": {"location": 'EXT. BRIDGE - UPSTATE NEW YORK - DAY'},
    "24": {"location": 'INT. PICKUP (MOVING) - BRIDGE - DAY'},
    "25": {"location": 'EXT. UPSTATE NEW YORK - DAY'},
    "26": {"location": 'EXT. WORN ROAD - DAY'},
    "27": {"location": 'EXT. BROKEN BOW - DAY'},
    "28": {"location": 'INT. PICKUP (MOVING) - BROKEN BOW - DAY'},
    "29": {"location": 'EXT. PICKUP (MOVING) - FOREST ROAD - DAY'},
    "30": {"location": 'EXT. ACCESS ROAD - DAY'},
    "31": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "32": {"location": 'INT. LODGE ROOM - CABIN - DAY'},
    "33": {"location": 'INT. KITCHENETTE - CABIN - DAY'},
    "34": {"location": 'INT. LODGE ROOM - CABIN - DAY'},
    "35": {"location": 'INT. BATHROOM - CABIN - DAY'},
    "36": {"location": 'INT. KITCHENETTE - CABIN - DAY'},
    "37": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "38": {"location": 'EXT. REAR - CABIN - DAY'},
    "39": {"location": 'INT. LODGE ROOM - CABIN - DAY'},
    "40": {"location": "INT. JACK'S ROOM - CABIN - DAY"},
    "41": {"location": 'INT. LODGE ROOM - CABIN - DAY'},
    "42": {"location": 'INT. LIVING ROOM - HOUSE - DAY'},
    "43": {"location": 'INT. PICKUP (MOVING) - WOODS - DAY'},
    "44": {"location": 'EXT. MAIN STREET - BROKEN BOW - DAY'},
    "45": {"location": 'EXT. LAST CHANCE SUPPLY - DAY'},
    "46": {"location": 'INT. LAST CHANCE SUPPLY - DAY'},
    "47": {"location": 'INT. PICKUP (MOVING) - DAY'},
    "48": {"location": 'EXT. SCENIC STOP - DAY'},
    "49": {"location": 'INT. FOREST CLEARING - DAY'},
    "50": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "51": {"location": 'INT. LODGE ROOM - CABIN - SUNSET'},
    "52": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "53": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "54": {"location": 'INT. LODGE ROOM - CABIN - DAY'},
    "55": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "56": {"location": 'INT. PICKUP (MOVING) - FRONT YARD - DAY'},
    "57": {"location": 'INT. ATTIC - CABIN - DAY'},
    "58": {"location": 'INT. LODGE ROOM - CABIN - DAY'},
    "59": {"location": 'INT. LODGE ROOM - CABIN - DAY'},
    "60": {"location": "INT. JACK'S ROOM - CABIN - DAY"},
    "61": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "62": {"location": 'INT. LAST CHANCE SUPPLY - DAY'},
    "63": {"location": 'EXT. LAST CHANCE SUPPLY - DAY'},
    "64": {"location": 'INT. CHEVROLET - DAY'},
    "65": {"location": 'INT. PICKUP (MOVING) - FOREST ROAD - DAY'},
    "66": {"location": 'EXT. FOREST TURN - DAY'},
    "67": {"location": 'INT. PICKUP (MOVING) - FOREST ROAD - DAY'},
    "68": {"location": 'EXT. FOREST PATH - DAY'},
    "69": {"location": 'INT. PICKUP - DAY'},
    "70": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "71": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "72": {"location": 'INT. KITCHENETTE - CABIN - NIGHT'},
    "73": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "74": {"location": "INT. JACK'S ROOM - CABIN - NIGHT"},
    "75": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "76": {"location": 'INT. KITCHENETTE - CABIN - NIGHT'},
    "77": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "78": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "80": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "82": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "84": {"location": "INT. JACK'S ROOM - CABIN - NIGHT"},
    "85": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "87": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "89": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "91": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "92": {"location": 'INT. KITCHENETTE - CABIN - NIGHT'},
    "93": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "94": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "95": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "96": {"location": 'INT. BATHROOM - CABIN - NIGHT'},
    "97": {"location": 'INT. LODGE ROOM - CABIN - CONTINUOUS'},
    "98": {"location": 'INT. KITCHENETTE - CABIN - NIGHT'},
    "99": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "100": {"location": 'INT. BATHROOM - CABIN - NIGHT'},
    "101": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "102": {"location": 'INT. KITCHENETTE - CABIN - NIGHT'},
    "103": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "104": {"location": 'INT. KITCHENETTE - CABIN - NIGHT'},
    "105": {"location": 'INT. LODGE ROOM - CABIN - CONTINUOUS'},
    "106": {"location": 'EXT. FRONT PORCH - CABIN - NIGHT'},
    "107": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "108": {"location": 'INT. KITCHENETTE - CABIN - NIGHT'},
    "109": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "110": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "111": {"location": 'INT. PICKUP - NIGHT'},
    "112": {"location": 'EXT. PICKUP - NIGHT'},
    "113": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "114": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "115": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "116": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "117": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "118": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "119": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "120": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "121": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "122": {"location": 'INT. LODGE ROOM - CABIN - DAY'},
    "123": {"location": 'INT. KITCHENETTE - CABIN - DAY'},
    "124": {"location": 'EXT. PICKUP - DAY'},
    "125": {"location": 'INT. PICKUP (MOVING) - BROKEN BOW - DAY'},
    "126": {"location": 'EXT. MAIN STREET - DAY'},
    "127": {"location": 'INT. SECOND LAST CHANCE SUPPLY - DAY'},
    "128": {"location": 'INT. BACKROOM - SECOND LAST CHANCE SUPPLY - DAY'},
    "129": {"location": 'INT. SECOND LAST CHANCE SUPPLY - DAY'},
    "130": {"location": 'EXT. SECOND LAST CHANCE SUPPLY - DAY'},
    "131": {"location": 'EXT. CLEARING - NEAR CABIN - DAY'},
    "132": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "133": {"location": 'INT. INSTITUTION - DAY'},
    "134": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "135": {"location": 'INT. BEDROOM - DAY'},
    "136": {"location": 'EXT. DRIVEWAY - DAY'},
    "137": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "138": {"location": 'INT. HALLWAY - DAY'},
    "139": {"location": 'INT. BEDROOM - ON WAIF - DAY'},
    "140": {"location": 'EXT. NEW YORK STREET - DAY'},
    "141": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "142": {"location": 'INT. OFFICE RECEPTION - DAY'},
    "143": {"location": 'INT. CORNER OFFICE - NEW YORK - DAY'},
    "144": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "145": {"location": 'INT. INTENSIVE CARE BED - HOSPITAL - DAY'},
    "146": {"location": 'INT. INTENSIVE CARE BED - NIGHT'},
    "147": {"location": 'INT. STORAGE ROOM - HOSPITAL - NIGHT'},
    "148": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "149": {"location": 'INT. CORRIDOR - INSTITUTION - DAY'},
    "150": {"location": 'INT. PATIENT ROOM - NIGHT'},
    "151": {"location": 'EXT. INSTITUTION - NIGHT'},
    "152": {"location": 'INT. DRIVER COCKPIT - NIGHT'},
    "153": {"location": 'EXT. FREEWAY - NIGHT'},
    "154": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "155": {"location": 'EXT. FREEWAY - NIGHT'},
    "156": {"location": 'INT. PADDED ROOM - DAY'},
    "157": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "158": {"location": 'INT. PADDED ROOM - DAY'},
    "159": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "160": {"location": 'INT. PICKUP (MOVING) - FOREST ROAD - DAY'},
    "161": {"location": 'EXT. UPSTATE NEW YORK - DAY'},
    "162": {"location": 'EXT. NORTH HAVEN - DAY'},
    "163": {"location": 'INT. PICKUP (MOVING) - NORTH HAVEN - DAY'},
    "164": {"location": 'EXT. MANSION - DAY'},
    "165": {"location": 'INT. KITCHENETTE - MANSION - DAY'},
    "166": {"location": "INT. PRESTON'S LAB - DAY"},
    "167": {"location": 'EXT. BRIDGE - DAY'},
    "168": {"location": 'EXT. SUBURB - DAY'},
    "169": {"location": 'INT. PICKUP (MOVING) - SUBURB - DAY'},
    "170": {"location": 'EXT. SUBURB - DAY'},
    "171": {"location": 'INT. PICKUP - DAY'},
    "172": {"location": 'EXT. DRIVEWAY - HOUSE - DAY'},
    "173": {"location": 'INT. PICKUP - DAY'},
    "174": {"location": 'EXT. HOUSE - DAY'},
    "175": {"location": 'INT. KITCHEN - HOUSE - DAY'},
    "176": {"location": 'EXT. BACKYARD - HOUSE - DAY'},
    "177": {"location": "EXT. NEIGHBOR'S GARDEN - DAY"},
    "178": {"location": "EXT. SIDE OF NEIGHBOR'S HOUSE - CONTINUOUS"},
    "179": {"location": 'EXT. SUBURB - CONTINUOUS'},
    "180": {"location": 'EXT. SCENIC PULLOUT - DAY'},
    "181": {"location": 'INT. PICKUP - DAY'},
    "182": {"location": 'INT. PICKUP (MOVING) - FRONT YARD - DAY'},
    "183": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "184": {"location": 'INT. LODGE ROOM - CABIN - DAY'},
    "185": {"location": 'INT. LODGE ROOM - CABIN - DAY'},
    "186": {"location": 'EXT. CABIN - DAY'},
    "187": {"location": 'EXT. FOREST - DAY'},
    "188": {"location": 'EXT. LAKESIDE - DAY'},
    "189": {"location": 'EXT. FOREST TRAIL - DAY'},
    "190": {"location": 'INT. LODGE ROOM - CABIN - DAY'},
    "191": {"location": 'EXT. FRONT YARD - CABIN - DAY'},
    "192": {"location": 'INT. LODGE ROOM - CABIN - DAY'},
    "193": {"location": 'INT. FORESTER (MOVING) - BROKEN BOW - DAY'},
    "194": {"location": 'INT. T.R. GENERAL SUPPLIES - DAY'},
    "195": {"location": 'INT. FORESTER (MOVING) - BROKEN BOW - DAY'},
    "196": {"location": 'EXT. HIGHWAY - DAY'},
    "197": {"location": 'EXT. SUBURB - DAY'},
    "198": {"location": 'INT. FORESTER (MOVING) - SUBURB - SUNSET'},
    "199": {"location": 'EXT. SUBURBAN HOME - SUNSET'},
    "200": {"location": 'INT. HALLWAY - HOUSE - NIGHT'},
    "201": {"location": 'INT. HOUSE - FIRST FLOOR - NIGHT'},
    "202": {"location": "INT. JACK'S ROOM - HOUSE - NIGHT"},
    "203": {"location": 'INT. KITCHEN - HOUSE - NIGHT'},
    "204": {"location": 'INT. LIVING ROOM - HOUSE - NIGHT'},
    "205": {"location": 'EXT. HOUSE - NIGHT'},
    "206": {"location": 'INT. LIVING ROOM - HOUSE - NIGHT'},
    "207": {"location": 'EXT. HOUSE - NIGHT'},
    "208": {"location": 'INT. LIVING ROOM - HOUSE - NIGHT'},
    "209": {"location": "INT. JACK'S BEDROOM - HOUSE - NIGHT"},
    "210": {"location": 'INT. MASTER BEDROOM - HOUSE - NIGHT'},
    "211": {"location": 'EXT. FRONT LAWN - HOUSE - NIGHT'},
    "212": {"location": 'INT. MASTER BEDROOM - HOUSE - NIGHT'},
    "213": {"location": "INT. JACK'S ROOM - HOUSE - NIGHT"},
    "214": {"location": 'INT. LANDING - HOUSE - NIGHT'},
    "215": {"location": 'INT. MASTER BEDROOM - HOUSE - NIGHT'},
    "216": {"location": 'INT. STAIRCASE/GROUND FLOOR - HOUSE - NIGHT'},
    "217": {"location": 'INT. BASEMENT - HOUSE - NIGHT'},
    "218": {"location": 'INT. HALLWAY - HOUSE - NIGHT'},
    "219": {"location": 'INT. MASTER BEDROOM - HOUSE - NIGHT'},
    "220": {"location": 'INT. CORRIDOR - HOUSE - NIGHT'},
    "221": {"location": 'INT. MASTER BEDROOM - HOUSE - NIGHT'},
    "222": {"location": 'INT. CORRIDOR - HOUSE - NIGHT'},
    "223": {"location": 'INT. MASTER BEDROOM - HOUSE - NIGHT'},
    "224": {"location": 'INT. CORRIDOR - HOUSE - NIGHT'},
    "225": {"location": 'INT. MASTER BEDROOM - HOUSE - NIGHT'},
    "226": {"location": 'INT. CORRIDOR - HOUSE - NIGHT'},
    "227": {"location": 'INT. MASTER BEDROOM - HOUSE - NIGHT'},
    "228": {"location": 'INT. DOWNSTAIRS - HOUSE - NIGHT'},
    "229": {"location": 'EXT. FRONT LAWN - HOUSE - NIGHT'},
    "230": {"location": 'INT. FORESTER - NIGHT'},
    "232": {"location": 'EXT. HIGHWAY - NIGHT'},
    "233": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "234": {"location": 'INT. / EXT. FORESTER - NIGHT'},
    "235": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "236": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "237": {"location": 'INT. KITCHENETTE - CABIN - NIGHT'},
    "238": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "239": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "240": {"location": 'INT. KITCHENETTE - CABIN - NIGHT'},
    "241": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "242": {"location": 'INT. KITCHENETTE - CABIN - NIGHT'},
    "243": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "244": {"location": 'INT. KITCHENETTE - CABIN - NIGHT'},
    "245": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "246": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "247": {"location": 'INT. LODGE ROOM - NIGHT'},
    "248": {"location": 'INT. PICKUP - NIGHT'},
    "249": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "250": {"location": 'INT. PICKUP - NIGHT'},
    "251": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "252": {"location": 'INT. PICKUP - NIGHT'},
    "253": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "254": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "255": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "256": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "257": {"location": 'INT. CORNER OFFICE (FLASHBACK) - DAY'},
    "258": {"location": 'INT. CORNER OFFICE (FLASHBACK) - DAY'},
    "259": {"location": 'EXT. SKYSCRAPER (FLASHBACK)- DAY'},
    "260": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "261": {"location": 'EXT. SKYSCRAPER (FLASHBACK) - DAY'},
    "262": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "263": {"location": 'EXT. AVENUE (FLASHBACK) - DAY'},
    "264": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "265": {"location": 'INT. FORESTER (FLASHBACK) - DAY'},
    "266": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "267": {"location": 'INT. KITCHENETTE - CABIN - NIGHT'},
    "268": {"location": 'INT. LODGE ROOM - CABIN - NIGHT'},
    "269": {"location": "INT. JACK'S ROOM - CABIN - NIGHT"},
    "270": {"location": 'EXT. FRONT YARD - CABIN - NIGHT'},
    "271": {"location": 'INT. MASTER BEDROOM - HOUSE - NIGHT'},
    "272": {"location": 'INT. CORRIDOR - HOUSE - NIGHT'},
    "273": {"location": "INT. JACK'S BEDROOM - HOUSE - DAY"},
    "274": {"location": 'INT. KITCHEN - HOUSE - DAY'},
    "275": {"location": 'EXT. SUBURBAN HOME - DAY'},
    "276": {"location": 'EXT. UPSTATE NEW YORK - DAY'},
    "277": {"location": 'INT. FORESTER (MOVING) - DAY'},
    "278": {"location": 'EXT. INTERSECTION - DAY'},
}

# Keyword -> character mapping. JRM aliases are checked before plain "ben"
# so "Jonathan" / "JRM" shots don't tag both variants.
CHAR_KEYWORDS = [
    ("jrm", "Ben (JRM)"), ("jonathan", "Ben (JRM)"), ("ben", "Ben"),
    ("marie", "Marie"), ("waif", "Waif"), ("jack", "Jack"),
    ("neighbor", "Neighbor"), ("mother", "The Mother"), ("lawyer", "Lawyer"),
    ("jamie", "Jamie"), ("ricky", "Ricky"),
    ("schr\u00f6dinger", "Schr\u00f6dinger"), ("schrodinger", "Schr\u00f6dinger"),
]

LOC_KEYWORDS = [
    ("broken bow", "Broken Bow"), ("cabin", "Cabin - Broken Bow"),
    ("court", "Municipal Courthouse"), ("motel", "Motel"),
    ("pickup", "Pickup Truck"), ("suburban", "Suburban House"),
    ("intersection", "The Intersection"),
]


def detect_characters(instructions):
    text = (instructions or "").lower()
    chars = []
    for kw, name in CHAR_KEYWORDS:
        if kw in text and name not in chars:
            if kw == "ben" and "Ben (JRM)" in chars:
                continue
            chars.append(name)
    return ", ".join(chars)


def infer_location(scene_number, instructions):
    if scene_number in SCENE_LOOKUP:
        return SCENE_LOOKUP[scene_number]["location"]
    text = (instructions or "").lower()
    for kw, loc in LOC_KEYWORDS:
        if kw in text:
            return loc
    return ""


def autofill_shot(shot):
    """Fill fountain_text / location / characters when blank.

    The canon tables (SCENE_TEXT / SCENE_LOOKUP / CHAR_KEYWORDS /
    LOC_KEYWORDS) are WAIF-specific, so skip autofill entirely for any
    other project — otherwise WAIF canon leaks into unrelated shots.
    An imported screenplay (any project) takes precedence over all of it."""
    sc = (shot.get("scene_number") or "").strip()
    instr = shot.get("verbatim_instructions") or ""
    if load_screenplay():
        scene = screenplay_scene_map().get(sc.upper())
        if scene:
            if not shot.get("fountain_text"):
                shot["fountain_text"] = scene["text"]
            if not shot.get("location"):
                shot["location"] = scene["slugline"]
            if not shot.get("characters"):
                chars = screenplay_characters_in(instr, scene)
                if not chars and active_project().get("name") == "the-waif":
                    chars = detect_characters(instr)
                if chars:
                    shot["characters"] = chars
        return shot
    if active_project().get("name") != "the-waif":
        return shot
    if sc in SCENE_TEXT and not shot.get("fountain_text"):
        shot["fountain_text"] = SCENE_TEXT[sc]
    if not shot.get("location"):
        loc = infer_location(sc, instr)
        if loc:
            shot["location"] = loc
    if not shot.get("characters"):
        chars = detect_characters(instr)
        if chars:
            shot["characters"] = chars


# -- Images ----------------------------------------------------------------
def list_images(directory):
    """Relative POSIX-style paths of all images under directory. The
    _thumbs cache tree is excluded — thumbnails are derivatives, not
    frames/refs of their own."""
    images = []
    base = Path(directory)
    if not base.exists():
        return images
    for p in sorted(base.rglob("*")):
        if p.is_file() and p.suffix.lower() in ALLOWED_IMAGE_EXTS:
            rel = p.relative_to(base)
            if THUMB_DIRNAME in rel.parts:
                continue
            images.append(rel.as_posix())
    return images


def refs_by_category():
    """Group reference images by their directory path (so nested
    sub-categories like locations/cabin work). The _archive tree is
    excluded — see archived_refs(). Known categories pre-populated from
    canon appear even when empty."""
    cats = {}
    for c in known_categories():
        cats.setdefault(c, [])
    for rel in list_images(refs_dir()):
        if rel == REF_ARCHIVE or rel.startswith(REF_ARCHIVE + "/"):
            continue
        d = os.path.dirname(rel)
        cats.setdefault(d or "uncategorized", []).append(rel)
    return cats


def archived_refs():
    """(archived, binned) lists of ref paths relative to the refs dir."""
    base = os.path.join(refs_dir(), REF_ARCHIVE)
    arch, binned = [], []
    for rel in list_images(base):
        full_rel = REF_ARCHIVE + "/" + rel
        if rel.startswith("_bin/"):
            binned.append(full_rel)
        else:
            arch.append(full_rel)
    return arch, binned


# -- Reference categories (canon pre-population) -----------------------------
REF_ROOT_CATEGORIES = ["locations", "characters", "hero_props", "vehicles"]
VEHICLE_WORDS = ("pickup", "forester", "chevrolet", "truck", "car", "van",
                 "ambulance", "bus")
_TOD_WORDS = {"DAY", "NIGHT", "SUNSET", "SUNRISE", "DUSK", "DAWN", "MORNING",
              "EVENING", "CONTINUOUS", "LATER"}


def categories_path():
    return os.path.join(project_dir(active_project().get("name", "the-waif")),
                        "categories.json")


def known_categories():
    try:
        with open(categories_path(), encoding="utf-8") as f:
            cats = json.load(f)
        return cats if isinstance(cats, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def save_categories(cats):
    os.makedirs(os.path.dirname(categories_path()), exist_ok=True)
    tmp = categories_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sorted(set(cats)), f, indent=2)
    os.replace(tmp, categories_path())


def _canon_texts(exts=(".fountain", ".txt", ".md")):
    """Raw text of fountain / canon / markdown docs in the project's canon
    dir. Best effort — the canon dir may not exist for new projects."""
    texts = []
    cd = canon_dir()
    if cd and os.path.isdir(cd):
        try:
            for p in sorted(Path(cd).iterdir()):
                if (p.is_file() and
                        p.suffix.lower() in exts):
                    try:
                        texts.append(p.read_text(errors="replace")[:800000])
                    except OSError:
                        pass
        except OSError:
            pass
    return texts


def build_new_shot_row(rows, fieldnames, data):
    """A new storyboard row from create-style data, uniquified, autofilled
    and with its curated prompt built. Returns (row, insert_position).
    REQUIRES: CSV_LOCK held; the caller inserts the row and writes."""
    new_row = {f: str(data.get(f, "") or "") for f in fieldnames}
    if not new_row.get("status"):
        new_row["status"] = "pending"
    if not new_row.get("model"):
        new_row["model"] = DEFAULT_MODEL
    if not new_row.get("created_at"):
        new_row["created_at"] = time.strftime("%Y-%m-%d")
    # Permanent cumulative ID — see "Board identity and order".
    new_row["shot_number"] = str(next_shot_number(rows))
    # Uniquify the output filename — duplicate output_files would
    # break file-keyed lookups everywhere else.
    of = (new_row.get("output_file") or "").strip()
    if of:
        taken = {(r.get("output_file") or "").strip() for r in rows}
        if of in taken:
            base, ext = os.path.splitext(of)
            n = 2
            while "%s_%d%s" % (base, n, ext) in taken:
                n += 1
            new_row["output_file"] = "%s_%d%s" % (base, n, ext)
    autofill_shot(new_row)
    # Build the full curated description on creation — lens, heroes,
    # house style, everything — so the user sees exactly what generate
    # will send. The marker at the end tells build_generation_prompt()
    # to use it as-is instead of re-assembling.
    if not (new_row.get("curated_description") or "").strip():
        verbatim = (new_row.get("verbatim_instructions") or "").strip()
        if verbatim:
            # Fragments are joined with ". ", so drop their own trailing
            # full stops (instructions and hero descriptions usually end in one).
            curated = verbatim.rstrip(". ")
            tags = (new_row.get("hero_tags") or "").strip()
            if tags:
                heroes = load_heroes()
                for h in heroes:
                    if not h.get("archived"):
                        if h.get("name", "") in [t.strip() for t in tags.split(",")] or h.get("id", "") in [t.strip() for t in tags.split(",")]:
                            desc = (h.get("description") or "").strip()
                            if desc:
                                curated += ". Keep this element exactly consistent — " + desc.rstrip(". ")
            lens = (new_row.get("lens") or "28mm").strip()
            if lens:
                curated += ". Shot with " + lens + " lens"
            loc = (new_row.get("location") or "").strip()
            if loc:
                curated += ". " + loc
            curated += ". " + style_suffix(new_row.get("aspect_ratio"))
            new_row["curated_description"] = curated
    # Insert after a specific row if after_file is provided
    after_file = (data.get("after_file") or "").strip()
    pos = len(rows)
    after_row = None
    if after_file:
        for i, r in enumerate(rows):
            if (r.get("output_file") or "").strip() == after_file:
                pos = i + 1
                after_row = r
                break
    place_in_scene(rows, new_row, after_row)
    return new_row, pos


# -- Screenplay drafts ---------------------------------------------------------
# A project's current screenplay lives in projects/<name>/screenplay/:
#   screenplay.json   parsed scenes of the current draft + import history
#   drafts/           every imported file, byte-for-byte (never deleted)
# When present it is the canon for scene lists, scene text and autofill,
# ahead of .fountain files in the canon dir and the built-in WAIF tables.
SCREENPLAY_LOCK = threading.Lock()
SCREENPLAY_MAX_BYTES = 10 * 1024 * 1024
SCREENPLAY_FORMATS = (".fdx", ".fountain")
_SCREENPLAY_CACHE = {}   # path -> (mtime, data)

_SP_SLUG_RE = re.compile(r"^\s*(INT\.?\s*/\s*EXT|EXT\.?\s*/\s*INT|I\s*/\s*E|INT|EXT|EST)[\.\s]",
                         re.I)
_CUE_SUFFIX_RE = re.compile(r"\s*\((?:[^)]*)\)|\s*\^$")


def screenplay_dir():
    return os.path.join(project_dir(active_project().get("name", "the-waif")),
                        "screenplay")


def screenplay_path():
    return os.path.join(screenplay_dir(), "screenplay.json")


def load_screenplay():
    """The current draft {source, format, imported, scenes, history}, or
    None when no screenplay has been imported. Cached by mtime."""
    path = screenplay_path()
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    cached = _SCREENPLAY_CACHE.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print("Warning: could not read %s: %s" % (path, e))
        return None
    if not isinstance(data, dict) or not isinstance(data.get("scenes"), list):
        return None
    _SCREENPLAY_CACHE[path] = (mtime, data)
    return data


def screenplay_scene_map():
    sp = load_screenplay()
    return {s["number"]: s for s in sp["scenes"]} if sp else {}


def character_cue_name(cue):
    """'JACK (V.O.)' / "JACK (CONT'D)" / 'JACK ^' -> 'JACK'."""
    name = _CUE_SUFFIX_RE.sub("", cue or "").strip()
    return re.sub(r"\s+", " ", name).upper()


def _scene_record(number, number_source, slugline, blocks, characters,
                  page_eighths=None, synopsis=""):
    ie, loc, tod = parse_slugline(re.sub(r"\s+--\s+", " - ", slugline))
    text = "\n\n".join(b for b in blocks if b.strip()).strip()
    if page_eighths is None:
        # ~55 lines a page; ~60 characters a line
        page_eighths = max(1, round(len(text) / 60 / 55 * 8))
    chars = []
    for c in characters:
        name = character_cue_name(c)
        if name and name not in chars:
            chars.append(name)
    return {"number": str(number).strip().upper(), "number_source": number_source,
            "slugline": slugline.strip(), "ie": ie, "location": loc, "time": tod,
            "characters": chars, "text": text, "page_eighths": page_eighths,
            "synopsis": synopsis}


def parse_fdx_screenplay(text):
    """Scenes from Final Draft XML (.fdx — Fade In exports it).

    Adapted from sfingali/open-fdx-toolkit (MIT), with two fixes for real
    files: scene numbers are read from the Scene Heading <Paragraph Number>
    (where Final Draft and Fade In put them) as well as <SceneProperties>,
    and character cues lose their (V.O.)/(CONT'D) extensions."""
    import xml.etree.ElementTree as ET
    if "<!DOCTYPE" in text[:4096].upper() or "<!ENTITY" in text.upper():
        raise ApiError("This file declares a DOCTYPE/ENTITY, which isn't allowed", 400)
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise ApiError("Not a valid Final Draft (.fdx) file: %s" % e, 400)
    content = root.find("Content")
    if root.tag != "FinalDraft" or content is None:
        raise ApiError("Not a Final Draft (.fdx) file — no <FinalDraft><Content>", 400)

    def para_text(p):
        return "".join(t.text or "" for t in p.findall("Text")).strip()

    scenes, current = [], None
    auto = 0

    def close():
        if current:
            scenes.append(_scene_record(
                current["number"], current["source"], current["slug"],
                current["blocks"], current["chars"], current["eighths"],
                current["synopsis"]))

    for para in content.findall("Paragraph"):
        ptype = para.get("Type", "")
        text_ = para_text(para)
        if ptype == "Scene Heading":
            if not text_:
                continue
            close()
            auto += 1
            props = para.find("SceneProperties")
            number = (para.get("Number") or
                      (props.get("Number") if props is not None else "") or "").strip()
            eighths = None
            synopsis = ""
            if props is not None:
                m = re.match(r"\s*(\d+)\s*/\s*8", props.get("Length") or "")
                if m:
                    eighths = int(m.group(1))
                summary = props.find("Summary/Paragraph")
                if summary is not None:
                    synopsis = para_text(summary)
            current = {"number": number or str(auto), "source": "script" if number else "auto",
                       "slug": text_, "blocks": [], "chars": [], "eighths": eighths,
                       "synopsis": synopsis}
            continue
        if current is None:
            continue
        dual = para.find("DualDialogue")
        sub = dual.findall("Paragraph") if dual is not None else [para]
        for p in sub:
            ptype_, t = p.get("Type", ""), para_text(p)
            if not t:
                continue
            if ptype_ == "Character":
                current["chars"].append(t)
                current["blocks"].append(t.upper())
            elif ptype_ in ("Dialogue", "Parenthetical") and current["blocks"]:
                if ptype_ == "Parenthetical" and not t.startswith("("):
                    t = "(%s)" % t
                current["blocks"][-1] += "\n" + t
            else:
                current["blocks"].append(t)
    close()
    return scenes


def parse_fountain_screenplay(text):
    """Scenes from Fountain text. Scene numbers come from '#12#' suffixes or
    a '12. INT. ...' prefix; unnumbered headings are numbered in order."""
    head_re = re.compile(r"^\s*(\d+[A-Za-z]?)\.\s+(.+?)\s*$")
    suffix_re = re.compile(r"^(.*?)\s*#([\w.\-]+)#\s*$")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    scenes, current, auto = [], None, 0

    def close():
        if current:
            scenes.append(_scene_record(current["number"], current["source"],
                                        current["slug"], current["blocks"],
                                        current["chars"]))

    block = []

    def flush():
        if current is not None and block:
            current["blocks"].append("\n".join(block))
        block.clear()

    for i, raw in enumerate(lines):
        line = raw.rstrip()
        stripped = line.strip()
        heading = None
        m = head_re.match(stripped)
        if m and _SP_SLUG_RE.match(m.group(2) + " "):
            heading = (m.group(1), m.group(2))
        elif _SP_SLUG_RE.match(stripped + " ") or (stripped.startswith(".") and
                                                    not stripped.startswith("..")):
            body = stripped[1:] if stripped.startswith(".") else stripped
            m2 = suffix_re.match(body)
            heading = (m2.group(2), m2.group(1)) if m2 else ("", body)
        if heading:
            flush()
            close()
            auto += 1
            number, slug = heading
            current = {"number": number or str(auto), "source": "script" if number else "auto",
                       "slug": slug.strip(), "blocks": [], "chars": []}
            continue
        if current is None:
            continue
        if not stripped:
            flush()
            continue
        prev_blank = i == 0 or not lines[i - 1].strip()
        next_text = i + 1 < len(lines) and lines[i + 1].strip()
        cue = stripped[1:] if stripped.startswith("@") else stripped
        if (prev_blank and next_text and not block and
                (stripped.startswith("@") or
                 (cue.upper() == cue and re.search(r"[A-Z]", cue) and
                  not cue.endswith(":") and len(character_cue_name(cue)) <= 40))):
            current["chars"].append(cue)
        block.append(stripped)
    flush()
    close()
    return scenes


def _next_scene_letter(letters):
    """'' -> 'A', 'A' -> 'B', 'Z' -> 'AA', 'AZ' -> 'BA'."""
    if not letters:
        return "A"
    head, last = letters[:-1], letters[-1]
    if last < "Z":
        return head + chr(ord(last) + 1)
    return _next_scene_letter(head) + "A" if head else "AA"


def number_added_headings(scenes):
    """A heading added after a script's numbers were locked has no stored
    number. Fade In prints it with the next whole number when that number is
    free (74, then 75 when no scene is 75 or 75A and the next locked scene
    comes later), otherwise with a letter after the scene before (12, then
    12A, 12B). Give it that same number so the board matches the printed
    script. Headings before the first numbered scene take a letter in front
    (A1, B1). A script with no numbers keeps 1..N."""
    if not any(s["number_source"] == "script" for s in scenes):
        return scenes
    used = {s["number"] for s in scenes if s["number_source"] == "script"}
    first = next(s["number"] for s in scenes if s["number_source"] == "script")
    lead = lambda n: int(re.match(r"^\D*(\d+)", n).group(1)) if re.match(r"^\D*\d", n) else None
    taken = {lead(n) for n in used}
    locked = [s["number"] if s["number_source"] == "script" else None for s in scenes]
    prev, front = None, ""
    for i, s in enumerate(scenes):
        if s["number_source"] == "script":
            prev = s["number"]
            continue
        after = next((lead(n) for n in locked[i + 1:] if n and lead(n) is not None), None)
        if prev is not None and prev.isdigit() and int(prev) + 1 not in taken \
                and (after is None or int(prev) + 1 < after):
            number = prev = str(int(prev) + 1)
            taken.add(int(number))
        elif prev is None:
            front = _next_scene_letter(front)
            while front + first in used:
                front = _next_scene_letter(front)
            number = front + first
        else:
            m = re.match(r"^(.*?\d+)([A-Z]*)$", prev)
            base, letters = (m.group(1), m.group(2)) if m else (prev, "")
            number = base + _next_scene_letter(letters)
            while number in used:
                m = re.match(r"^(.*?\d+)([A-Z]*)$", number)
                number = m.group(1) + _next_scene_letter(m.group(2))
            prev = number
        s["number"], s["number_source"] = number, "derived"
        used.add(number)
    return scenes


TOOLKIT_FORMATS = (".fadein", ".pdf")


def ensure_toolkit_path():
    """Make the open-fdx-toolkit parsers importable when they aren't already.

    This app runs inside a venv that excludes system site-packages, so the
    toolkit (and pymupdf for PDFs) can be installed outside it. Candidates are
    appended, never prepended, so the app's own packages always win.
    """
    candidates = [os.environ.get("SHOTDASH_LIB_PATH"), os.path.join(SCRIPT_DIR, "lib")]
    candidates += glob.glob(os.path.expanduser("~/.local/lib/python*/site-packages"))
    for path in candidates:
        if path and os.path.isdir(path) and path not in sys.path:
            sys.path.append(path)


def toolkit_to_fdx_text(filename, content):
    """Final Draft XML for formats this app can't read on its own.

    A Fade In project (.fadein) or a PDF export is parsed by
    open-fdx-toolkit (MIT), then re-emitted as FDX so the import path is
    identical to a .fdx upload — same numbering, slugline and character
    handling as everything else.
    """
    ensure_toolkit_path()
    try:
        from script_cli import parse_any
        from fdx_builder import FDXDocument, scene_from_parsed
    except ImportError as exc:
        raise ApiError("This server is missing the screenplay converters "
                       "(open-fdx-toolkit, and pymupdf for PDFs): %s" % exc, 500)
    suffix = os.path.splitext(filename or "")[1].lower()
    data = content.encode("utf-8") if isinstance(content, str) else content
    workdir = tempfile.mkdtemp(prefix="screenplay-import-")
    try:
        source = os.path.join(workdir, "upload" + suffix)
        with open(source, "wb") as fh:
            fh.write(data)
        try:
            parsed = parse_any(source)
        except ImportError as exc:
            raise ApiError("PDF import needs pymupdf on the server: %s" % exc, 500)
        except Exception as exc:
            raise ApiError("Could not read %s: %s" % (filename, exc), 400)
        if not parsed:
            raise ApiError("No scenes found in %s" % filename, 400)
        doc = FDXDocument(title=os.path.splitext(filename or "draft")[0])
        for scene in parsed:
            # Fade In keeps scene headings in its own casing; sluglines read
            # as uppercase everywhere else in the app.
            scene.slugline = (scene.slugline or "").strip().upper()
            # The toolkit numbers unnumbered scenes 1..N itself. Don't let
            # those invented numbers reach the FDX as if they were the
            # script's: an empty Number makes the importer see them as
            # unnumbered, so the preview warns instead of reporting 0.
            if getattr(scene, "scene_number_source", "script") != "script":
                scene.scene_number = ""
            doc.add_scene(scene_from_parsed(scene))
        return doc.to_xml()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


_GENERIC_CUES = {"MAN", "WOMAN", "VOICE", "ALL", "BOTH", "EVERYONE", "CROWD", "GIRL",
                 "BOY", "KID", "DRIVER", "VOICES", "OFFICER", "COP", "NURSE", "DOCTOR"}


def _name_in_text(name, text):
    return re.search(r"(?<![\w'])%s(?![\w'])" % re.escape(name), text, re.I) is not None


def add_action_characters(scenes):
    """A character who only appears in action ('BEN wakes', 'Ben stands')
    has no dialogue cue in that scene. Add every character the draft knows
    from its cues whenever their name appears in a scene's text."""
    known = []
    for s in scenes:
        for c in s["characters"]:
            if c not in known and len(c) >= 3 and c not in _GENERIC_CUES:
                known.append(c)
    for s in scenes:
        for c in known:
            if c not in s["characters"] and _name_in_text(c, s["text"]):
                s["characters"].append(c)
    return scenes


def parse_screenplay_file(filename, content):
    ext = os.path.splitext(filename or "")[1].lower()
    if ext == ".fdx":
        scenes = parse_fdx_screenplay(content)
    elif ext == ".fountain":
        scenes = parse_fountain_screenplay(content)
    elif ext in TOOLKIT_FORMATS:
        scenes = parse_fdx_screenplay(toolkit_to_fdx_text(filename, content))
    else:
        raise ApiError("Upload a Fade In project (.fadein), a Final Draft (.fdx), "
                       "a PDF export, or Fountain (.fountain) file", 400)
    if not scenes:
        raise ApiError("No scenes found in %s" % filename, 400)
    return add_action_characters(number_added_headings(scenes))


def _norm_text(s):
    return re.sub(r"\s+", " ", s or "").strip().lower()


def current_scene_map():
    """{number: {slugline, text}} for the draft the board knows today: the
    imported screenplay, else the canon fountain / built-in WAIF tables."""
    sp = screenplay_scene_map()
    if sp:
        return {n: {"slugline": s["slugline"], "text": s["text"]} for n, s in sp.items()}
    out = {}
    for s in canon_scenes():
        out[s["id"]] = {"slugline": s["label"], "text": canon_scene_text(s["id"])}
    return out


def screenplay_preview(filename, content, shots, shotlist):
    """What importing this draft would change — nothing is written."""
    scenes = parse_screenplay_file(filename, content)
    numbers = [s["number"] for s in scenes]
    dupes = sorted({n for n in numbers if numbers.count(n) > 1})
    new = {}
    for s in scenes:
        new.setdefault(s["number"], s)
    old = current_scene_map()
    added = [n for n in new if n not in old]
    removed = [n for n in old if n not in new]
    changed = [n for n in new if n in old and
               (_norm_text(new[n]["text"]) != _norm_text(old[n]["text"]) or
                _norm_text(new[n]["slugline"]) != _norm_text(old[n]["slugline"]))]
    shot_scenes = {}
    for r in shots:
        sc = (r.get("scene_number") or "").strip().upper()
        if sc:
            shot_scenes[sc] = shot_scenes.get(sc, 0) + 1
    to_archive, to_restore = cut_scene_changes(shots, old, new)

    def by_scene(rows):
        out = {}
        for r in rows:
            sc = (r.get("scene_number") or "").strip().upper()
            out[sc] = out.get(sc, 0) + 1
        return out
    auto = sum(1 for s in scenes if s["number_source"] == "auto")
    return {
        # Only a draft whose every scene carries the script's own number can
        # say which scenes were cut; otherwise nothing is archived.
        "cut_archive_allowed": auto == 0 and not dupes,
        "cut_storyboards": by_scene(to_archive),
        "restored_storyboards": by_scene(to_restore),
        "file": filename,
        "scene_count": len(scenes),
        "auto_numbered": sum(1 for s in scenes if s["number_source"] == "auto"),
        # Headings with no stored number, numbered as Fade In prints them.
        "derived_numbers": [s["number"] for s in scenes if s["number_source"] == "derived"],
        "duplicate_numbers": dupes,
        "added": added, "removed": removed, "changed": changed,
        "unchanged": len(new) - len(added) - len(changed),
        "shots_refreshed": sum(n for sc, n in shot_scenes.items() if sc in new),
        "shots_in_removed_scenes": {sc: n for sc, n in shot_scenes.items()
                                    if sc not in new},
        "shotlist_rows_refreshed": sum(
            1 for r in shotlist if (r.get("Scene") or "").strip().upper() in new),
        "scenes": [{"number": s["number"], "number_source": s["number_source"],
                    "slugline": s["slugline"],
                    "characters": s["characters"], "page_eighths": s["page_eighths"]}
                   for s in scenes],
    }


def cut_scene_changes(rows, old, new):
    """Storyboards a new draft archives or restores. A storyboard is "cut"
    when its scene was in the board's previous draft and isn't in the new
    one; one that an earlier draft archived as cut comes back when its
    scene returns. Returns (to_archive, to_restore) lists of rows."""
    archive, restore = [], []
    for r in rows:
        sc = (r.get("scene_number") or "").strip().upper()
        if not sc:
            continue
        if r.get("status") != "archived":
            if sc in old and sc not in new:
                archive.append(r)
        elif (r.get("archived_by") or "").startswith("draft:") and sc in new:
            restore.append(r)
    return archive, restore


def save_screenplay_draft(filename, content, scenes):
    """Store the uploaded file and make it the current draft.
    REQUIRES: SCREENPLAY_LOCK held. Returns the scene map the board knew
    before (the previous import, else the canon/built-in tables)."""
    previous = current_scene_map()
    drafts = os.path.join(screenplay_dir(), "drafts")
    os.makedirs(drafts, exist_ok=True)
    stem, ext = os.path.splitext(os.path.basename(filename))
    draft_name, f = _open_unique(drafts, "%s-%s" % (
        time.strftime("%Y%m%d-%H%M%S"), (_slug(stem)[:60] or "draft")), ext.lower())
    with f:
        # .fadein and .pdf arrive as bytes; the text formats as str.
        f.write(content if isinstance(content, bytes) else content.encode("utf-8"))
    sp = load_screenplay() or {}
    history = list(sp.get("history") or [])
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    history.append({"draft": draft_name, "source": filename, "imported": now,
                    "scene_count": len(scenes)})
    seen, unique = set(), []
    for s in scenes:
        if s["number"] not in seen:
            seen.add(s["number"])
            unique.append(s)
    data = {"source": filename, "draft": draft_name, "imported": now,
            "format": ext.lower().lstrip("."), "scenes": unique, "history": history}
    path = screenplay_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)
    return previous


def refresh_shots_from_screenplay(rows, new, previous):
    """Point existing storyboards at the new draft. fountain_text always
    follows the draft; location follows it only when it is blank or still
    the previous draft's slugline (a hand-edited location is kept).
    Images, prompts and versions are untouched. Returns counts."""
    counts = {"text": 0, "location": 0, "location_kept": 0}
    for r in rows:
        sc = (r.get("scene_number") or "").strip().upper()
        scene = new.get(sc)
        if not scene:
            continue
        if (r.get("fountain_text") or "") != scene["text"]:
            r["fountain_text"] = scene["text"]
            counts["text"] += 1
        loc = (r.get("location") or "").strip()
        old_slug = (previous.get(sc) or {}).get("slugline") or \
            (SCENE_LOOKUP.get(sc) or {}).get("location") or ""
        if not loc or _norm_text(loc) == _norm_text(old_slug):
            if loc != scene["slugline"]:
                r["location"] = scene["slugline"]
                counts["location"] += 1
        elif _norm_text(loc) != _norm_text(scene["slugline"]):
            counts["location_kept"] += 1
    return counts


def refresh_shotlist_from_screenplay(rows, new):
    n = 0
    for r in rows:
        scene = new.get((r.get("Scene") or "").strip().upper())
        if not scene:
            continue
        r["Fountain Excerpt"] = scene["text"][:250]
        pages = scene["page_eighths"] / 8.0
        r["Page(s)"] = "%g" % round(pages, 3)
        r["Length(8ths)"] = "%g" % scene["page_eighths"]
        n += 1
    return n


def screenplay_characters_in(text, scene):
    """Characters of a scene that a shot's instructions name, as 'Marie'."""
    low = (text or "").lower()
    found = []
    for name in scene.get("characters") or []:
        if re.search(r"(?<!\w)%s(?!\w)" % re.escape(name.lower()), low):
            nice = string_capwords(name)
            if nice not in found:
                found.append(nice)
    return ", ".join(found)


def string_capwords(s):
    import string
    return string.capwords(s.lower())


# -- Hero assets for a scene ---------------------------------------------------
# Character variants say which scenes they cover ("VARIANT — ... (Sc. 11–21)",
# "Sc. 5, 8, 42"), so the right costume can be picked per scene.
_SC_REF_RE = re.compile(r"\bSc\.?\s*((?:\d+[A-Za-z]?(?:\s*[–-]\s*\d+[A-Za-z]?)?\s*,?\s*)+)")


def hero_scene_ranges(hero):
    ranges = []
    for m in _SC_REF_RE.finditer(hero.get("description") or ""):
        for part in m.group(1).split(","):
            nums = [int(n) for n in re.findall(r"\d+", part)]
            if len(nums) == 1:
                ranges.append((nums[0], nums[0]))
            elif len(nums) >= 2:
                ranges.append((min(nums[:2]), max(nums[:2])))
    return ranges


def hero_covers_scene(hero, scene_number):
    m = re.match(r"\d+", str(scene_number or "").strip())
    if not m:
        return False
    n = int(m.group(0))
    return any(a <= n <= b for a, b in hero_scene_ranges(hero))


def _norm_name(name):
    name = re.sub(r"\([^)]*\)", "", name or "").strip().lower()
    return re.sub(r"^the\s+", "", name).strip()


def heroes_for_character(character, heroes):
    """Character heroes whose base name ('Ben' in 'Ben — Cabin / Mechanic',
    'Ben (base)') is this screenplay character ('BEN', 'THE WAIF')."""
    want = _norm_name(character_cue_name(character))
    out = []
    for h in heroes:
        if h.get("archived") or h.get("type") not in ("character", "character_variant"):
            continue
        base = _norm_name((h.get("name") or "").split(" — ")[0])
        if base and base == want:
            out.append(h)
    return out


def default_hero_for(character, scene_number, heroes):
    """The variant covering this scene, else the one hero without a scene
    list (the base look), else the only candidate. None when ambiguous."""
    cands = heroes_for_character(character, heroes)
    covering = [h for h in cands if hero_covers_scene(h, scene_number)]
    if covering:
        return covering[0]
    plain = [h for h in cands if not hero_scene_ranges(h)]
    if len(plain) == 1:
        return plain[0]
    return cands[0] if len(cands) == 1 else None


_STOP = {"the", "and", "with", "from", "int", "ext", "day", "night", "room", "house"}


def scene_hero_options(scene, heroes, limit=14):
    """What the setup model may tag: every character variant for the
    scene's characters (with the scene-appropriate default marked), plus
    location and prop heroes whose name words appear in the scene."""
    options, seen = [], set()

    def add(h, role, default=False):
        if h["id"] in seen:
            return
        seen.add(h["id"])
        options.append({"id": h["id"], "name": h.get("name", ""), "role": role,
                        "default": default,
                        "summary": re.sub(r"\s+", " ", h.get("description") or "")[:220]})

    text = ((scene.get("slugline") or "") + " " + (scene.get("text") or "")).lower()
    chars = list(scene.get("characters") or [])
    # Characters named only in the action still need their look.
    for h in heroes:
        if h.get("archived") or h.get("type") not in ("character", "character_variant"):
            continue
        base = re.sub(r"\([^)]*\)", "", (h.get("name") or "").split(" — ")[0]).strip()
        base = re.sub(r"^the\s+", "", base, flags=re.I)
        if (len(base) >= 3 and base.upper() not in _GENERIC_CUES and _name_in_text(base, text)
                and not any(_norm_name(c) == _norm_name(base) for c in chars)):
            chars.append(base.upper())
    for c in chars:
        best = default_hero_for(c, scene["number"], heroes)
        for h in heroes_for_character(c, heroes):
            add(h, "character: " + c, default=h is best)
    extra = []
    for h in heroes:
        if h.get("archived") or h.get("type") not in ("location", "prop"):
            continue
        words = [w for w in re.findall(r"[a-z][a-z'\-]{3,}", (h.get("name") or "").lower())
                 if w not in _STOP]
        hits = sum(1 for w in words if w in text)
        if hits:
            extra.append((-hits, h))
    for _, h in sorted(extra, key=lambda x: x[0])[:limit]:
        add(h, h.get("type"))
    return options


# -- Automatic setups ----------------------------------------------------------
# A text model proposes camera setups for one scene; nothing is written until
# the user picks which to add, and adding never renders images.
SETUP_MODEL = os.environ.get("SHOTDASH_SETUP_MODEL", "gpt-4o")
SETUP_MAX = 8
SETUP_SCENE_CHARS = 12000
SETUP_SYSTEM = (
    "You are a storyboard artist working with a film director, breaking one "
    "screenplay scene into camera setups to storyboard. Reply with JSON only: "
    '{"reason": string, "setups": [{"framing": string, "lens": string, '
    '"characters": [string], "heroes": [string], "beat": string, '
    '"instructions": string}]}.\n'
    "Rules:\n"
    "- A setup is a distinct camera position and framing. Use as few as the "
    "scene needs: ONE when it is a single moment or one continuous action; "
    "more only when the action, geography or dialogue genuinely needs "
    "coverage. Never more than 8.\n"
    "- The scene's existing storyboards are listed. Don't repeat coverage "
    "they already provide; if they cover the scene, return no setups and "
    "say so in reason.\n"
    "- instructions: 1-3 sentences on exactly what the frame shows (who, "
    "what they are doing, framing, composition, light), present tense, "
    "visual only. No dialogue, no on-screen text.\n"
    "- framing: e.g. wide, medium, close-up, insert, over-the-shoulder, "
    "POV, two-shot, aerial. lens: a focal length such as 24mm, 35mm, 85mm.\n"
    "- characters: names exactly as in the scene's character list, only "
    "those visible in the frame. beat: the moment covered, in a few words.\n"
    "- heroes: ids from hero_assets of what is visible in the frame. For a "
    "visible character pick the variant that fits this scene (default: true "
    "marks the one whose scene list covers it). Only offered ids.\n"
    "- Keep continuity with previous_scene and next_scene, and compose for "
    "the project's aspect_ratio and look.\n"
    "- reason: one sentence on why this many setups.")


def setup_scene(scene_number):
    """The scene to break down: the imported draft, else the canon text."""
    sc = str(scene_number or "").strip().upper()
    if not sc:
        raise ApiError("Pick a scene first", 400)
    scene = screenplay_scene_map().get(sc)
    if scene:
        return scene
    text = canon_scene_text(sc)
    label = next((s["label"] for s in canon_scenes() if s["id"] == sc), "")
    if not text:
        raise ApiError("Scene %s isn't in the screenplay" % sc, 404)
    return {"number": sc, "slugline": label, "characters": [], "text": text}


SETUP_NEIGHBOUR_CHARS = 1500


def neighbour_scenes(number):
    """(previous, next) scene dicts from the imported draft, or None."""
    sp = load_screenplay()
    scenes = sp["scenes"] if sp else []
    idx = next((i for i, s in enumerate(scenes) if s["number"] == number), None)
    if idx is None:
        return None, None
    prev = scenes[idx - 1] if idx > 0 else None
    nxt = scenes[idx + 1] if idx + 1 < len(scenes) else None
    return prev, nxt


def _brief_scene(s):
    if not s:
        return None
    return {"scene": s["number"], "heading": s.get("slugline", ""),
            "text": (s.get("text") or "")[:SETUP_NEIGHBOUR_CHARS]}


def build_setup_request(scene, existing, model=None, heroes=None, neighbours=(None, None),
                        project=None):
    """Chat request for one scene's setups — pure, so it is testable."""
    brief = {
        "scene": scene["number"],
        "heading": scene.get("slugline", ""),
        "characters": scene.get("characters") or [],
        "text": (scene.get("text") or "")[:SETUP_SCENE_CHARS],
        "existing_storyboards": existing,
        "hero_assets": heroes or [],
        "previous_scene": _brief_scene(neighbours[0]),
        "next_scene": _brief_scene(neighbours[1]),
        "project": project or {},
    }
    return {"model": model or SETUP_MODEL,
            "response_format": {"type": "json_object"},
            "temperature": 0.4,
            "messages": [{"role": "system", "content": SETUP_SYSTEM},
                         {"role": "user", "content": json.dumps(brief, ensure_ascii=False)}]}


def parse_setup_response(resp, scene, hero_options=None):
    try:
        data = json.loads(resp["choices"][0]["message"]["content"])
    except (KeyError, IndexError, TypeError, ValueError):
        raise ApiError("The model's reply wasn't the expected JSON", 502)
    if not isinstance(data, dict):
        raise ApiError("The model's reply wasn't the expected JSON", 502)
    allowed = {c.upper(): c for c in scene.get("characters") or []}
    setups = []
    for item in data.get("setups") or []:
        if not isinstance(item, dict):
            continue
        instructions = str(item.get("instructions") or "").strip()
        if not instructions:
            continue
        chars = []
        for c in item.get("characters") or []:
            name = character_cue_name(str(c))
            if name and (not allowed or name in allowed) and name not in chars:
                chars.append(name)
        offered = {o["id"]: o for o in hero_options or []}
        picked = [h for h in (item.get("heroes") or []) if isinstance(h, str) and h in offered]
        # A visible character always carries a look: if the model didn't tag
        # one of theirs, use the variant that covers this scene.
        for c in chars:
            role = "character: " + c
            if not any(offered[h]["role"] == role for h in picked):
                default = next((o["id"] for o in offered.values()
                                if o["role"] == role and o["default"]), None)
                if default:
                    picked.append(default)
        picked = list(dict.fromkeys(picked))
        setups.append({
            "heroes": [{"id": h, "name": offered[h]["name"]} for h in picked],
            "framing": str(item.get("framing") or "").strip()[:40],
            "lens": str(item.get("lens") or "").strip()[:40],
            "beat": str(item.get("beat") or "").strip()[:120],
            "characters": chars,
            "instructions": instructions[:1200],
        })
    return {"scene": scene["number"], "heading": scene.get("slugline", ""),
            "reason": str(data.get("reason") or "").strip()[:400],
            "setups": setups[:SETUP_MAX], "model": resp.get("model") or SETUP_MODEL}


def suggest_setups(scene_number, rows):
    scene = setup_scene(scene_number)
    existing = [(r.get("verbatim_instructions") or "").strip()[:400] for r in rows
                if (r.get("scene_number") or "").strip().upper() == scene["number"]
                and (r.get("status") or "") != "archived"
                and (r.get("verbatim_instructions") or "").strip()]
    key = get_openai_key()
    if not key:
        raise ApiError("OpenAI key not found - set OPENAI_API_KEY", 500)
    hero_options = scene_hero_options(scene, load_heroes())
    body = build_setup_request(
        scene, existing, heroes=hero_options, neighbours=neighbour_scenes(scene["number"]),
        project={"aspect_ratio": project_aspect(), "look": project_look()})
    resp = _generic_http_json(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        timeout=120)
    result = parse_setup_response(resp, scene, hero_options)
    result["existing"] = len(existing)
    return result


def canon_scenes():
    """Canonical scene list parsed from .fountain files in the canon dir.
    Scene headers are lines that start with a scene number followed by a
    dot — '1. INT. KITCHEN - DAY', '2A. EXT. YARD - NIGHT' — with a
    secondary pattern for standard fountain '#12#' slugline suffixes.
    Returns an ordered [{id, label}] list; falls back to the built-in
    SCENE_LOOKUP when the canon dir has no fountain scene headers."""
    sp = load_screenplay()
    if sp:
        return [{"id": s["number"], "label": s["slugline"]} for s in sp["scenes"]]
    scenes, seen = [], set()
    head_re = re.compile(r"^\s*(\d+[A-Za-z]?)\.\s+(.+?)\s*$")
    slug_num_re = re.compile(r"^\s*((?:INT|EXT|EST|I/E)[\./\s].*?)\s*"
                             r"#(\d+[A-Za-z]?)#\s*$", re.I)

    def add(sid, label):
        sid = sid.upper()
        if sid not in seen:
            seen.add(sid)
            scenes.append({"id": sid, "label": label})

    cd = canon_dir()
    if cd and os.path.isdir(cd):
        try:
            for p in sorted(Path(cd).iterdir()):
                if not (p.is_file() and p.suffix.lower() == ".fountain"):
                    continue
                try:
                    text = p.read_text(errors="replace")[:800000]
                except OSError:
                    continue
                for line in text.splitlines():
                    m = head_re.match(line)
                    if m:
                        add(m.group(1), m.group(2))
                        continue
                    m = slug_num_re.match(line)
                    if m:
                        add(m.group(2), m.group(1))
        except OSError:
            pass
    if not scenes:
        def skey(k):
            m = re.match(r"(\d+)([A-Za-z]*)", k)
            return (int(m.group(1)), m.group(2)) if m else (10**9, k)
        for sid in sorted(SCENE_LOOKUP, key=skey):
            add(sid, SCENE_LOOKUP[sid]["location"])
    return scenes


def canon_scene_text(scene_number):
    """Raw action/dialogue text of one scene: the body between its scene
    header and the next header in the canon dir's .fountain files, falling
    back to scene_text.json (SCENE_TEXT). The header line itself is
    stripped so callers get body text only; '' when the scene is unknown."""
    sc = str(scene_number or "").strip().upper()
    if not sc:
        return ""
    sp = load_screenplay()
    if sp:
        scene = screenplay_scene_map().get(sc)
        return scene["text"] if scene else ""
    head_re = re.compile(r"^\s*(\d+[A-Za-z]?)\.\s+\S")
    slug_num_re = re.compile(r"^\s*(?:INT|EXT|EST|I/E)[\./\s].*?"
                             r"#(\d+[A-Za-z]?)#\s*$", re.I)

    def line_scene(line):
        m = head_re.match(line) or slug_num_re.match(line)
        return m.group(1).upper() if m else None

    for text in _canon_texts(exts=(".fountain",)):
        lines = text.splitlines()
        start = None
        for i, line in enumerate(lines):
            lsc = line_scene(line)
            if start is None:
                if lsc == sc:
                    start = i + 1
            elif lsc is not None:
                return "\n".join(lines[start:i]).strip()
        if start is not None:
            return "\n".join(lines[start:]).strip()
    body = (SCENE_TEXT.get(sc) or SCENE_TEXT.get(sc.lower()) or "").strip()
    if body:
        # scene_text.json entries start with the slugline ('INT. ... #N#')
        first, _, rest = body.partition("\n")
        if re.match(r"^\s*(INT|EXT|EST|I/E)[\.\s/]", first, re.I):
            return rest.strip()
        return body
    return ""


def canon_sluglines():
    """All INT./EXT. sluglines found in canon docs, falling back to the
    built-in scene lookup (and scene_text.json) for THE WAIF."""
    sp = load_screenplay()
    if sp:
        return [s["slugline"] for s in sp["scenes"]]
    lines = []
    slug_re = re.compile(r"^\s*(?:INT|EXT|I/E)[\./].*$|^\s*(?:INT|EXT)\s.*$",
                         re.M | re.I)
    for t in _canon_texts():
        lines.extend(m.group(0).strip() for m in slug_re.finditer(t))
    if not lines:
        for t in SCENE_TEXT.values():
            first = (t or "").split("\n", 1)[0]
            if re.match(r"^\s*(INT|EXT|I/E)[\.\s/]", first, re.I):
                lines.append(re.sub(r"\s*#\d+#\s*$", "", first).strip())
        lines.extend(v["location"] for v in SCENE_LOOKUP.values())
    return lines


def canon_location_names():
    """Ordered unique major-location names ('house', 'cabin', ...) parsed
    from canon sluglines. Vehicle sluglines are diverted to vehicles."""
    locs, vehicles, seen = [], [], set()
    for line in canon_sluglines():
        _, loc, _ = parse_slugline(line)
        if not loc:
            continue
        # major location = last ' - ' segment; strip parentheticals
        major = loc.split(" - ")[-1]
        major = re.sub(r"\([^)]*\)", "", major).strip()
        if not major or major.upper() in _TOD_WORDS:
            continue
        slug = _slug(major.lower())
        if not slug or slug in seen:
            continue
        seen.add(slug)
        if any(w in major.lower() for w in VEHICLE_WORDS):
            vehicles.append(slug)
        else:
            locs.append(slug)
    return locs, vehicles


def canon_character_names():
    """Character names: dialogue cues found in canon docs, merged with the
    built-in keyword table."""
    names, seen = [], set()
    cue_re = re.compile(r"^\s*@?([A-Z][A-Z\.\-' ]{1,28})(?:\s*\(.*\))?\s*$",
                        re.M)
    counts = {}
    sp = load_screenplay()
    if sp:
        # a character in two or more scenes of the current draft
        for scene in sp["scenes"]:
            for name in scene.get("characters") or []:
                counts[name] = counts.get(name, 0) + 2
    for t in ([] if sp else _canon_texts()):
        for m in cue_re.finditer(t):
            cue = m.group(1).strip().rstrip(".")
            if cue.upper() in ("INT", "EXT", "FADE IN", "FADE OUT", "CUT TO",
                               "THE END") or len(cue) < 2:
                continue
            counts[cue] = counts.get(cue, 0) + 1
    for cue, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        if n >= 3:  # a real character speaks more than twice
            slug = _slug(cue.lower())
            if slug and slug not in seen:
                seen.add(slug)
                names.append(slug)
    for _, name in CHAR_KEYWORDS:
        slug = _slug(name.lower().split("(")[0].strip())
        if slug and slug not in seen:
            seen.add(slug)
            names.append(slug)
    return names


def ensure_ref_categories():
    """Pre-populate the reference category tree (Locations > sub-locations,
    Characters, Hero Props, Vehicles) from canon documents. Runs once per
    project; user-added categories are preserved."""
    if known_categories():
        return
    cats = list(REF_ROOT_CATEGORIES)
    locs, vehicles = canon_location_names()
    cats.extend("locations/" + l for l in locs[:40])
    cats.extend("vehicles/" + v for v in vehicles[:15])
    cats.extend("characters/" + c for c in canon_character_names()[:25])
    save_categories(cats)


def find_in_tree(base_dir, filename):
    """Search recursively for an image by exact basename in base_dir.
    Only ALLOWED_IMAGE_EXTS are matched and only exact (case-insensitive)
    basename matches count — no substring fallback."""
    name_lower = os.path.basename(filename or "").lower()
    if not name_lower or not os.path.isdir(base_dir):
        return None
    if os.path.splitext(name_lower)[1] not in ALLOWED_IMAGE_EXTS:
        return None
    base = Path(base_dir)
    for p in base.rglob("*"):
        if p.is_file() and p.name.lower() == name_lower:
            parts = p.relative_to(base).parts
            if THUMB_DIRNAME in parts or "_archive" in parts:
                continue  # never resolve to a thumbnail or archived file
            return str(p)
    return None


def frame_exists(filename):
    fn = (filename or "").strip()
    if not fn:
        return False
    fd = frames_dir()
    if os.path.exists(os.path.join(fd, fn)):
        return True
    return find_in_tree(fd, os.path.basename(fn)) is not None


def make_thumbnail(src_path, base_dir, width, cache_dirname=THUMB_DIRNAME):
    """SIDE EFFECTS: writes/refreshes cache files under
    base_dir/<cache_dirname>/ (atomic tmp+replace, safe under concurrency).

    Return a cached width-px-wide thumbnail of src_path, generating it
    under base_dir/<cache_dirname>/ (mirroring the source tree) when missing
    or stale. Different widths must use different cache_dirnames so they
    don't overwrite each other. Falls back to src_path when Pillow is
    unavailable, the source is already narrower than width, or the resize
    fails for any reason."""
    if Image is None:
        return src_path
    base = os.path.realpath(base_dir)
    rel = os.path.relpath(os.path.realpath(src_path), base)
    if rel.startswith(".."):
        return src_path
    thumb = os.path.join(base, cache_dirname, rel)
    try:
        if (os.path.isfile(thumb) and
                os.path.getmtime(thumb) >= os.path.getmtime(src_path)):
            return thumb
        with Image.open(src_path) as im:
            if im.width <= width:
                return src_path
            fmt = im.format or "PNG"
            if fmt == "JPEG" and im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            elif im.mode == "P":
                # GIF is palette-based with no true alpha channel; saving an
                # RGBA image back as GIF raises, so drop alpha for GIF sources.
                im = im.convert("RGB" if fmt == "GIF" else "RGBA")
            h = max(1, round(im.height * width / im.width))
            im = im.resize((width, h), Image.LANCZOS)
            os.makedirs(os.path.dirname(thumb), exist_ok=True)
            # unique tmp + atomic replace: concurrent requests for the same
            # thumbnail can't serve a half-written file
            tmp = "%s.tmp%s" % (thumb, os.urandom(4).hex())
            im.save(tmp, format=fmt)
            os.replace(tmp, thumb)
        return thumb
    except Exception:
        return src_path


def safe_path(base_dir, rel_path, must_exist=True):
    """Resolve rel_path strictly inside base_dir. Uses realpath on both
    sides so a relative base_dir or a symlink can't be used to escape
    (the old startswith check compared a relative join against an absolute
    base, so it always failed open for relative dirs)."""
    base = os.path.realpath(base_dir)
    clean = os.path.normpath(rel_path or "").lstrip("/\\")
    full = os.path.realpath(os.path.join(base, clean))
    if full != base and not full.startswith(base + os.sep):
        return None
    if must_exist and not os.path.isfile(full):
        return None
    return full


CT = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "webp": "image/webp", "gif": "image/gif",
    "html": "text/html; charset=utf-8", "json": "application/json",
}


# -- OpenAI client ---------------------------------------------------------
_OPENAI_KEY_CACHE = None
_ENV_FILE_CACHE = None


def _invalidate_key_cache():
    """Reset the cached OpenAI key — call after the user changes it."""
    global _OPENAI_KEY_CACHE, _ENV_FILE_CACHE
    _OPENAI_KEY_CACHE = None
    _ENV_FILE_CACHE = None


def _env_file_values():
    """Parse ENV_PATH once into {name: value}.

    This is THE .env parser for the whole app — get_openai_key() and the
    Generic tab's provider keys both go through it, so quoting/comment rules
    can never drift between them. Cached; _invalidate_key_cache() clears it.
    """
    global _ENV_FILE_CACHE
    if _ENV_FILE_CACHE is not None:
        return _ENV_FILE_CACHE
    values = {}
    if os.path.exists(ENV_PATH):
        try:
            with open(ENV_PATH, encoding="utf-8") as ef:
                for line in ef:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    values[k.strip()] = v.strip().strip("'").strip('"')
        except OSError:
            pass
    _ENV_FILE_CACHE = values
    return values


def get_env_key(*names):
    """First non-empty value for ``names``: the app's own .env wins, then the
    process environment.

    The .env (ENV_PATH) is authoritative because it is THIS app's operator
    config, while the environment is a boot-time snapshot taken from somewhere
    else - e.g. a host-level .env that pinned a stale OPENAI_API_KEY:
    rotating the key in ENV_PATH did nothing while that var was inherited. The
    environment is still consulted, so keys the file leaves empty (FAL_KEY,
    BFL_API_KEY) keep working.
    """
    values = _env_file_values()
    for n in names:
        v = (values.get(n) or "").strip()
        if v:
            return v
    for n in names:
        v = os.environ.get(n, "").strip()
        if v:
            return v
    return None


def get_openai_key():
    """The configured .env wins; the OPENAI_API_KEY env var is the fallback.
    The resolved key is cached in _OPENAI_KEY_CACHE so we don't re-read
    .env on every request; call _invalidate_key_cache() to force a reload."""
    global _OPENAI_KEY_CACHE
    if _OPENAI_KEY_CACHE is not None:
        return _OPENAI_KEY_CACHE
    key = get_env_key("OPENAI_API_KEY", "OPENAI_KEY",
                      "VOICE_TOOLS_OPENAI_KEY")
    if key:
        _OPENAI_KEY_CACHE = key
    return key


def require_openai_key():
    key = ctx().get("openai_key") or get_openai_key()
    if not key:
        raise ApiError("OpenAI API key not found — set OPENAI_API_KEY or "
                       "point --env at a file containing OPENAI_KEY=...", 500)
    return key


def _openai_call(req, timeout, label="GPT Image 2"):
    try:
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode(errors="replace")[:300]
        except Exception:
            pass
        raise ApiError("%s error (HTTP %d): %s" % (label, e.code, detail), 400)
    except urllib.error.URLError as e:
        raise ApiError("Could not reach the OpenAI API: %s" % e.reason, 502)
    except (TimeoutError, OSError) as e:
        raise ApiError("OpenAI API timed out or dropped: %s" % e, 504)


def _extract_image_bytes(resp):
    data = resp.get("data") or []
    if not data:
        raise ApiError("The API returned no image data", 502)
    item = data[0]
    if item.get("b64_json"):
        return base64.b64decode(item["b64_json"])
    if item.get("url"):
        try:
            return urllib.request.urlopen(item["url"], timeout=120).read()
        except Exception as e:
            raise ApiError("Could not download generated image: %s" % e, 502)
    raise ApiError("Unrecognized image payload from API", 502)


def openai_generate_image(prompt, key, quality=None, model=None):
    """Text-to-image via the active project's model + quality settings."""
    model = model if model in IMAGE_MODELS else active_model()
    spec = IMAGE_MODELS[model]
    quality = (quality if quality in quality_levels_for(model)
               else active_quality(model))
    body = json.dumps({
        "model": model, "prompt": prompt, "n": 1,
        "size": spec["size"], "quality": quality,
    }).encode()
    req = urllib.request.Request(
        spec["generate_url"], data=body,
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json"})
    return _extract_image_bytes(_openai_call(req, 180))


def openai_edit_image(source_bytes, prompt, key, quality=None, model=None):
    model = model if model in IMAGE_MODELS else active_model()
    spec = IMAGE_MODELS[model]
    quality = (quality if quality in quality_levels_for(model)
               else active_quality(model))
    boundary = "----Boundary" + os.urandom(16).hex()

    def part(lines):
        return "\r\n".join(lines).encode() + b"\r\n"

    body = b""
    body += part(["--" + boundary,
                  'Content-Disposition: form-data; name="image"; filename="source.png"',
                  "Content-Type: image/png", ""])
    body += source_bytes + b"\r\n"
    for name, value in (("prompt", prompt), ("model", model),
                        ("size", spec["size"]), ("quality", quality), ("n", "1")):
        body += part(["--" + boundary,
                      'Content-Disposition: form-data; name="%s"' % name,
                      "", value])
    body += ("--" + boundary + "--\r\n").encode()
    req = urllib.request.Request(
        spec["edit_url"], data=body,
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "multipart/form-data; boundary=" + boundary})
    return _extract_image_bytes(_openai_call(req, 180))


def openai_describe_image(img_bytes, mime, key):
    """Image -> text via the vision chat model. Returns the description."""
    data_url = "data:%s;base64,%s" % (mime,
                                      base64.b64encode(img_bytes).decode())
    body = json.dumps({
        "model": VISION_MODEL,
        "max_tokens": 600,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": DESCRIBE_PROMPT},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }],
    }).encode()
    req = urllib.request.Request(
        VISION_URL, data=body,
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json"})
    resp = _openai_call(req, 120, label="GPT-4o")
    try:
        text = (resp["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError):
        raise ApiError("Unrecognized response from GPT-4o", 502)
    if not text:
        raise ApiError("GPT-4o returned an empty description", 502)
    return text


# -- Generic pass-through provider clients ----------------------------------
# stdlib only. NOTHING here may modify the prompt: every payload builder takes
# the user's string and puts it in the request unchanged. The builders are
# split out from the HTTP calls so the tests can assert byte-identity of the
# prompt without touching the network.
#
# A provider failure NEVER falls back to another provider — the user picked a
# provider and must see that provider's own error text (the FAL balance
# message in particular).


def generic_require_key(provider):
    spec = GENERIC_PROVIDERS.get(provider)
    if spec is None:
        raise ApiError("Unknown provider: " + str(provider))
    key = get_env_key(spec["key_env"])
    if not key:
        raise ApiError("%s API key not found — set %s or add it to %s"
                       % (spec["label"], spec["key_env"], ENV_PATH), 500)
    return key


def _generic_http(url, data=None, headers=None, timeout=180, method=None):
    """One HTTP round trip returning raw bytes, with provider error text.

    HTTPError bodies are surfaced VERBATIM (truncated) rather than replaced
    with a generic message: for FAL a 401/402/403 body carries the balance
    explanation the user has to read.
    """
    req = urllib.request.Request(url, data=data, headers=headers or {},
                                 method=method)
    try:
        return urllib.request.urlopen(req, timeout=timeout).read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode(errors="replace")[:600]
        except Exception:
            pass
        raise ApiError("HTTP %d from %s: %s" % (e.code, url, detail),
                       502 if e.code >= 500 else 400)
    except urllib.error.URLError as e:
        raise ApiError("Could not reach %s: %s" % (url, e.reason), 502)
    except (TimeoutError, OSError) as e:
        raise ApiError("Request to %s timed out or dropped: %s" % (url, e),
                       504)


def _generic_http_json(url, data=None, headers=None, timeout=180,
                       method=None):
    raw = _generic_http(url, data, headers, timeout, method)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise ApiError("Unreadable JSON from %s: %s"
                       % (url, raw[:300].decode(errors="replace")), 502)


def _data_uri(img_bytes):
    """base64 data URI. BFL and FAL both accept these in place of a URL."""
    return "data:image/png;base64," + base64.b64encode(img_bytes).decode()


def _png_dimensions(data):
    """(width, height) of PNG/JPEG bytes, or None — stdlib parsing only."""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
            return (int.from_bytes(data[16:20], "big"),
                    int.from_bytes(data[20:24], "big"))
        if data[:3] == b"\xff\xd8\xff":
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                # SOF0-SOF15, excluding the non-frame DHT/JPG/DAC markers.
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    return (int.from_bytes(data[i + 7:i + 9], "big"),
                            int.from_bytes(data[i + 5:i + 7], "big"))
                i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    except (IndexError, ValueError):
        pass
    return None


def _white_mask_png(width, height):
    """All-white RGBA PNG with a fully transparent alpha channel.

    Only used as the OpenAI-edit fallback when the API refuses a maskless
    edit. Transparent alpha marks the whole frame as editable, which is what
    "edit this image with no region restriction" means to /v1/images/edits.
    Written with zlib + struct so it stays stdlib-only (Pillow is optional).
    """
    import zlib
    import struct

    row = b"\x00" + (b"\xff\xff\xff\x00" * width)   # filter byte + RGBA px
    raw = row * height

    def chunk(tag, payload):
        c = struct.pack(">I", len(payload)) + tag + payload
        return c + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _multipart_body(fields, files):
    """Encode multipart/form-data. Returns (body_bytes, content_type)."""
    boundary = "----GenericBoundary" + os.urandom(16).hex()
    body = b""
    for name, value in fields:
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n"
                 % (boundary, name)).encode() + str(value).encode() + b"\r\n"
    for name, filename, ctype, payload in files:
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; "
                 "filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"
                 % (boundary, name, filename, ctype)).encode()
        body += payload + b"\r\n"
    body += ("--%s--\r\n" % boundary).encode()
    return body, "multipart/form-data; boundary=" + boundary


# --- payload builders (pure; unit-tested for prompt byte-identity) ---------

def build_openai_generic_payload(prompt, model_id, aspect,
                                 quality="medium", count=1, size_args=None):
    """OpenAI text-to-image body. ``prompt`` is passed through untouched.

    ``quality`` and ``count`` are separate request parameters: neither is ever
    folded into the prompt string.
    """
    body = {"model": model_id, "prompt": prompt, "quality": quality,
            "n": count}
    body.update(size_args if size_args is not None
                else generic_size_args("openai", model_id, aspect))
    return body


def build_bfl_generic_payload(prompt, model_id, aspect, source_bytes=None,
                              quality="medium", count=1, size_args=None):
    """BFL body. ``prompt`` is passed through untouched.

    flux-2-flex defaults prompt_upsampling to TRUE in its schema, which would
    have the provider rewrite the prompt — explicitly disabled here, because
    the Generic tab promises the provider sees exactly what the user typed.

    ``count`` is accepted for symmetry only: no BFL model has a batch
    parameter, and inventing one would be rejected, so the caller loops.
    """
    body = {"prompt": prompt, "output_format": "png", "safety_tolerance": 2}
    body.update(size_args if size_args is not None
                else generic_size_args("bfl", model_id, aspect))
    body.update(generic_quality_args("bfl", model_id, quality))
    if model_id == "flux-2-flex":
        body["prompt_upsampling"] = False
    if source_bytes is not None:
        body["input_image"] = _data_uri(source_bytes)
    return body


def build_fal_generic_payload(prompt, model_id, aspect, source_bytes=None,
                              quality="medium", count=1, size_args=None):
    """FAL queue body. ``prompt`` is passed through untouched."""
    body = {"prompt": prompt, "output_format": "png",
            "enable_safety_checker": False, "num_images": 1}
    body.update(size_args if size_args is not None
                else generic_size_args("fal", model_id, aspect))
    body.update(generic_quality_args("fal", model_id, quality))
    count_arg = generic_count_arg("fal", model_id)
    if count_arg is not None:
        body[count_arg] = count
    if source_bytes is not None:
        body["image_urls"] = [_data_uri(source_bytes)]
    return body


# --- provider calls --------------------------------------------------------

def generic_openai_call(prompt, model_id, aspect, key, source_bytes=None,
                        quality="medium", count=1, size_args=None):
    """Return a list of images — OpenAI batches natively via ``n``."""
    payload = build_openai_generic_payload(prompt, model_id, aspect, quality,
                                           count, size_args=size_args)
    if source_bytes is None:
        resp = _generic_http_json(
            "https://api.openai.com/v1/images/generations",
            data=json.dumps(payload).encode(),
            headers={"Authorization": "Bearer " + key,
                     "Content-Type": "application/json"})
        return _generic_openai_bytes_all(resp)

    # Edit: gpt-image-2 accepts an image with no mask. Only if the API
    # rejects the maskless request do we retry with an all-white mask.
    def _edit(mask=None):
        # "auto" carries no size key (the aspect layer returns {}), and the
        # edits endpoint takes the documented "auto" token — payload["size"]
        # here used to be a KeyError (HTTP 500) for every auto edit.
        fields = [("model", payload["model"]), ("prompt", payload["prompt"]),
                  ("size", payload.get("size") or "auto"),
                  ("quality", payload["quality"]), ("n", str(payload["n"]))]
        files = [("image", "source.png", "image/png", source_bytes)]
        if mask is not None:
            files.append(("mask", "mask.png", "image/png", mask))
        body, ctype = _multipart_body(fields, files)
        return _generic_http_json(
            "https://api.openai.com/v1/images/edits", data=body,
            headers={"Authorization": "Bearer " + key,
                     "Content-Type": ctype})

    try:
        return _generic_openai_bytes_all(_edit())
    except ApiError:
        dims = _png_dimensions(source_bytes)
        if dims is None:
            raise   # can't size a mask — the original error is the useful one
        return _generic_openai_bytes_all(_edit(_white_mask_png(*dims)))


def _generic_openai_bytes_all(resp):
    """Every image in an OpenAI images response, decoded/downloaded in order."""
    data = (resp or {}).get("data") or []
    if not data:
        raise ApiError("OpenAI returned no image data", 502)
    out = []
    for item in data:
        if item.get("b64_json"):
            out.append(base64.b64decode(item["b64_json"]))
        elif item.get("url"):
            out.append(_generic_http(item["url"], timeout=120))
        else:
            raise ApiError("Unrecognized image payload from OpenAI", 502)
    return out


def _generic_openai_bytes(resp):
    """The first image only, for single-image callers."""
    return _generic_openai_bytes_all(resp)[0]


def generic_bfl_call(prompt, model_id, aspect, key, source_bytes=None,
                     quality="medium", count=1, size_args=None):
    """Return a one-image list — no BFL model batches in a single request."""
    payload = build_bfl_generic_payload(prompt, model_id, aspect, source_bytes,
                                        quality, count, size_args=size_args)
    headers = {"x-key": key, "Content-Type": "application/json",
               "accept": "application/json"}
    submit = _generic_http_json("https://api.bfl.ai/v1/" + model_id,
                                data=json.dumps(payload).encode(),
                                headers=headers)
    # The polling URL is regional (api.us2.bfl.ai, ...) and must be used
    # verbatim — reconstructing it from the base host 404s.
    polling_url = (submit or {}).get("polling_url")
    if not polling_url:
        raise ApiError("BFL did not return a polling_url: %s"
                       % json.dumps(submit)[:300], 502)
    deadline = time.time() + GENERIC_POLL_TIMEOUT
    while time.time() < deadline:
        result = _generic_http_json(polling_url, headers={"x-key": key},
                                    timeout=60)
        status = (result or {}).get("status") or ""
        if status == "Ready":
            sample = ((result.get("result") or {}).get("sample") or "")
            if not sample:
                raise ApiError("BFL reported Ready with no image URL", 502)
            # The signed URL expires in ~10 minutes; download immediately.
            return [_generic_http(sample, timeout=120)]
        if status in ("Error", "Failed", "Request Moderated",
                      "Content Moderated"):
            detail = result.get("detail") or result.get("result") or ""
            raise ApiError("BFL %s: %s" % (status, json.dumps(detail)[:400]))
        time.sleep(GENERIC_POLL_INTERVAL)
    raise ApiError("BFL timed out after %ds" % GENERIC_POLL_TIMEOUT, 504)


def generic_fal_call(prompt, model_id, aspect, key, source_bytes=None,
                     quality="medium", count=1, endpoint_id=None,
                     size_args=None):
    """Return every image the queue job produced, in result order."""
    payload = build_fal_generic_payload(prompt, model_id, aspect, source_bytes,
                                        quality, count, size_args=size_args)
    headers = {"Authorization": "Key " + key,
               "Content-Type": "application/json"}
    submit = _generic_http_json(
        "https://queue.fal.run/" + (endpoint_id or model_id),
        data=json.dumps(payload).encode(), headers=headers)
    status_url = (submit or {}).get("status_url")
    response_url = (submit or {}).get("response_url")
    if not status_url or not response_url:
        raise ApiError("FAL did not return queue URLs: %s"
                       % json.dumps(submit)[:300], 502)
    deadline = time.time() + GENERIC_POLL_TIMEOUT
    while time.time() < deadline:
        state = _generic_http_json(status_url, headers=headers, timeout=60)
        status = (state or {}).get("status") or ""
        if status == "COMPLETED":
            break
        if status in ("FAILED", "ERROR"):
            raise ApiError("FAL %s: %s" % (status, json.dumps(state)[:400]))
        time.sleep(GENERIC_POLL_INTERVAL)
    else:
        raise ApiError("FAL timed out after %ds" % GENERIC_POLL_TIMEOUT, 504)
    result = _generic_http_json(response_url, headers=headers, timeout=60)
    images = (result or {}).get("images") or []
    urls = [i.get("url") for i in images if i.get("url")]
    if not urls:
        raise ApiError("FAL returned no image: %s"
                       % json.dumps(result)[:300], 502)
    return [_generic_http(u, timeout=120) for u in urls]


def generic_call_provider(provider, model_id, prompt, aspect,
                          source_bytes=None, quality="medium", count=1,
                          size_args=None):
    """Dispatch to one provider. Never falls back to another on failure.

    Returns a LIST of images: as many as the model's native batch parameter
    yields, or one for a model that has none.
    """
    spec = generic_model_spec(provider, model_id)
    mode = "edit" if source_bytes is not None else "generate"
    if mode not in spec.get("modes", []):
        raise ApiError("%s does not support %s mode"
                       % (spec.get("label", model_id), mode), 400)
    key = generic_require_key(provider)
    # Without a native batch parameter the extra images come from repeated
    # calls (generic_call_provider_batch), so ask this one for a single image.
    n = count if generic_native_batch(provider, model_id) else 1
    if provider == "openai":
        return generic_openai_call(prompt, model_id, aspect, key, source_bytes,
                                   quality, n, size_args=size_args)
    if provider == "bfl":
        return generic_bfl_call(prompt, model_id, aspect, key, source_bytes,
                                quality, n, size_args=size_args)
    if provider == "fal":
        # FAL exposes editing under a separate endpoint id.
        endpoint = spec.get("edit_id") if mode == "edit" else model_id
        return generic_fal_call(prompt, model_id, aspect, key, source_bytes,
                                quality, n, endpoint_id=endpoint,
                                size_args=size_args)
    raise ApiError("Unknown provider: " + str(provider))


def generic_call_provider_batch(provider, model_id, prompt, aspect,
                                source_bytes=None, quality="medium", count=1,
                                size_args=None):
    """Return (images, errors): image bytes produced, error text per failure.

    A model with a native batch parameter issues ONE request. A model without
    one is called sequentially ``count`` times — never in parallel, because
    every provider rate-limits per key and a burst turns a partial batch into
    a total failure. A partial batch is still a success: the images that came
    back are returned alongside one error string per failed call.
    """
    rounds = 1 if generic_native_batch(provider, model_id) else count
    images, errors, first_error = [], [], None
    for _ in range(rounds):
        try:
            # Only pass the override when this request used a detailed aspect;
            # the legacy names keep the original seven-argument call.
            extra = {} if size_args is None else {"size_args": size_args}
            got = generic_call_provider(provider, model_id, prompt, aspect,
                                        source_bytes, quality, count, **extra)
            images.extend(b for b in got if b)
        except ApiError as e:
            if first_error is None:
                first_error = e
            errors.append(str(e))
    if not images:
        # Nothing usable came back: surface the provider's own first error
        # rather than a generic summary of it.
        raise first_error or ApiError("%s returned no images" % provider, 502)
    return images, errors


# -- Generic storage + index -------------------------------------------------

def generic_safe_name(name):
    """Validate a single-component image filename, or raise ApiError.

    The Generic tree is flat, so a legal name has no directory separators at
    all: '../x', 'a/b' and '/abs/path' are all rejected outright rather than
    normalized (same guarantee as the /api/frame/ handler, stated as a
    whitelist instead of a blacklist).
    """
    n = str(name or "").strip()
    if not n or n in (".", ".."):
        raise ApiError("Invalid file name: %r" % (name or ""), 400)
    if "/" in n or "\\" in n or os.path.isabs(n) or n != os.path.basename(n):
        raise ApiError("Invalid file name: %r" % n, 400)
    if os.path.splitext(n)[1].lower() not in ALLOWED_IMAGE_EXTS:
        raise ApiError("Not an image file: %r" % n, 400)
    return n


def generic_file_path(name, must_exist=True):
    """Absolute path of a generic image (output first, then upload source)."""
    safe = generic_safe_name(name)
    for base in (GENERIC_IMAGES_DIR, GENERIC_SOURCES_DIR):
        p = os.path.join(base, safe)
        if os.path.isfile(p):
            return p
    if must_exist:
        return None
    return os.path.join(GENERIC_IMAGES_DIR, safe)


def load_generic_index():
    try:
        with open(GENERIC_INDEX_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def save_generic_index(items):
    """REQUIRES: GENERIC_LOCK held by caller. Atomic tmp + replace."""
    os.makedirs(GENERIC_DIR, exist_ok=True)
    tmp = GENERIC_INDEX_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2)
    os.replace(tmp, GENERIC_INDEX_PATH)


# -- Generic prompt additions + saved templates -----------------------------
# A recurring extra fragment the user keeps, plus named templates of those
# fragments. The fragment is joined to the prompt by ONE space and nothing
# else; neither string is ever rewritten (see compose_generic_prompt).

GENERIC_PROMPTS_PATH = os.path.join(GENERIC_DIR, "generic_prompts.json")
GENERIC_MAX_ADDITION = 4000
GENERIC_MAX_TEMPLATE_NAME = 60
GENERIC_MAX_TEMPLATES = 50
GENERIC_PROMPT_FILL_MODEL = "gpt-4o-mini"
GENERIC_PROMPT_FILL_SYSTEM = (
    "You write fragments for image-generation prompts. Reply with ONLY the "
    "fragment - no preamble, no quotes, no explanation, no lists. Write one "
    "dense, comma-separated clause that can be appended to an existing image "
    "prompt. Never mention the instruction itself.")


def compose_generic_prompt(base, addition, position="append"):
    """Join the prompt and the addition with exactly one space.

    This is the whole operation: no strip, no normalisation, no rewriting of
    either part. An empty addition returns ``base`` unchanged, so every
    existing single-prompt caller keeps its byte-for-byte guarantee.
    """
    extra = "" if addition is None else str(addition)
    if extra == "":
        return base
    if position == "prepend":
        return extra + " " + base
    return base + " " + extra


def _generic_prompts_default():
    return {"addition": "", "position": "append", "templates": []}


def load_generic_prompts():
    try:
        with open(GENERIC_PROMPTS_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return _generic_prompts_default()
    if not isinstance(data, dict):
        return _generic_prompts_default()
    out = _generic_prompts_default()
    if isinstance(data.get("addition"), str):
        out["addition"] = data["addition"]
    if data.get("position") in ("append", "prepend"):
        out["position"] = data["position"]
    templates = data.get("templates")
    if isinstance(templates, list):
        out["templates"] = [
            {"id": str(t["id"]), "name": str(t.get("name") or ""),
             "text": t["text"], "created_at": str(t.get("created_at") or "")}
            for t in templates
            if isinstance(t, dict) and t.get("id")
            and isinstance(t.get("text"), str)]
    return out


def save_generic_prompts(state):
    """REQUIRES: GENERIC_LOCK held by caller. Atomic tmp + replace."""
    os.makedirs(GENERIC_DIR, exist_ok=True)
    tmp = GENERIC_PROMPTS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, GENERIC_PROMPTS_PATH)


def build_prompt_fill_body(instruction):
    """Request body for the drafting call - pure, so it is testable offline."""
    return {"model": GENERIC_PROMPT_FILL_MODEL,
            "messages": [{"role": "system",
                          "content": GENERIC_PROMPT_FILL_SYSTEM},
                         {"role": "user", "content": instruction}],
            "temperature": 0.7}


def generic_prompt_fill(instruction):
    """Draft an addition with the text model. Saves nothing."""
    key = get_openai_key()
    if not key:
        raise ApiError("OpenAI key not found - set OPENAI_API_KEY", 500)
    if not isinstance(instruction, str) or not instruction.strip():
        raise ApiError("Describe what the addition should say", 400)
    if len(instruction) > GENERIC_MAX_ADDITION:
        raise ApiError("Instructions are limited to %d characters"
                       % GENERIC_MAX_ADDITION, 400)
    resp = _generic_http_json(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(build_prompt_fill_body(instruction)).encode(),
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json"},
        timeout=60)
    try:
        text = resp["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ApiError("Unexpected response from the drafting model", 502)
    if not isinstance(text, str) or not text.strip():
        raise ApiError("The drafting model returned nothing usable", 502)
    out = text.strip()
    if len(out) > GENERIC_MAX_ADDITION:
        raise ApiError("The drafting model returned too much text", 502)
    return out


def append_generic_index(entry):
    """Prepend an entry so the index is newest-first on disk and in the UI."""
    with GENERIC_LOCK:
        items = load_generic_index()
        items.insert(0, entry)
        save_generic_index(items)
    return entry


# -- Versioning ------------------------------------------------------------
def _scene_token(scene_number):
    """Return a compact semantic scene token (``s042``) or ``None``.

    Numeric scene numbers are zero-padded to three digits so scene 1 and
    scene 10 sort the same way textually. Non-numeric scene ids (e.g. a
    legacy ``ref`` row) are slugged so they can still be part of a semantic
    name instead of silently colliding with numeric scenes."""
    sc = (scene_number or "").strip()
    if not sc:
        return None
    try:
        return "s%03d" % int(float(sc))
    except (TypeError, ValueError):
        pass
    slug = _slug(sc).lower().strip("_")
    return ("s" + slug) if slug else None


def _location_token(location):
    """Return a short semantic location token for filenames.

    ``INT. LODGE ROOM - CABIN - DAY`` becomes ``lodge``: the INT/EXT prefix
    and time-of-day suffix are stripped by parse_slugline, parentheticals
    such as ``(MOVING)`` are removed, and the first remaining word is used
    as the location hint. This keeps filenames short and stable (the scene
    token is the unique part)."""
    loc = (location or "").strip()
    if not loc:
        return ""
    _, core, _ = parse_slugline(loc)
    core = (core or loc).strip()
    # Drop parenthetical movement/qualifier notes: PICKUP (MOVING) -> PICKUP.
    core = re.sub(r"\([^)]*\)", " ", core)
    words = [w for w in re.split(r"[^A-Za-z0-9]+", core) if w]
    if not words:
        return ""
    token = _slug(words[0]).lower().strip("_")
    return token


def _semantic_base_name(scene_number, location):
    """``waif_s042_lodge_v1.png`` when scene and location are known,
    otherwise ``None`` so the caller falls back to the legacy scheme."""
    scene_token = _scene_token(scene_number)
    location_token = _location_token(location)
    if not scene_token or not location_token:
        return None
    return "%s_%s_%s_v1.png" % (file_prefix(), scene_token, location_token)


def next_version_name(old_file, scene_number, rows=None, location=""):
    """Return (new_output_file, version_number) for a shot's next render.

    A version token (``_vN``) may be followed by a suffix such as ``_copy`` on
    a duplicated shot. That suffix must be preserved so the duplicate keeps its
    own naming chain (``_v6_copy`` -> ``_v7_copy``) instead of shedding the
    suffix and colliding with the original's chain (``_v6`` -> ``_v7``), which
    left duplicate rows pointing at files the CSV no longer matched.

    When ``old_file`` is blank (a fresh shot generating for the first time)
    every shot in a scene would otherwise compute the SAME ``_v1`` name and
    silently overwrite each other's images / share one identity key. Pass
    ``rows`` so the v1 name is uniquified against existing output_files AND
    files already on disk. If ``location`` is also provided the fresh name
    uses a semantic base (``waif_s042_lodge_v1.png``); otherwise the legacy
    ``waif_sc_42_v1.png`` scheme is used unchanged.

    Bumping is uniquified the same way: stacked ``_copy`` suffixes let two
    chains converge on one bumped name (``_v3_copy_copy`` -> ``_v4_copy_copy``
    when that file is already another row's), so keep incrementing ``_vN``
    until the name is free of both the CSV and the frames dir. Existing
    output_file bases are preserved exactly so old files, version_history,
    swap_version and frame-url lookups continue to work."""
    old_file = (old_file or "").strip()
    scene_number = (scene_number or "").strip()
    location = (location or "").strip()

    taken = {(r.get("output_file") or "").strip() for r in (rows or [])}
    fd = frames_dir()

    def is_free(name):
        return name not in taken and not os.path.exists(os.path.join(fd, name))

    if old_file:
        ext = os.path.splitext(old_file)[1] or ".png"
        stem = (old_file[:-len(ext)] if ext and old_file.endswith(ext)
                else os.path.splitext(old_file)[0])
        m = re.search(r"_v(\d+)", stem)
        if m:
            # Suffix after the version token (``_copy``...) is carried over.
            prefix, suffix, new_v = stem[:m.start()], stem[m.end():], \
                int(m.group(1)) + 1
        else:
            prefix, suffix, new_v = stem, "", 2
        candidate = "%s_v%d%s%s" % (prefix, new_v, suffix, ext)
        while not is_free(candidate):
            new_v += 1
            candidate = "%s_v%d%s%s" % (prefix, new_v, suffix, ext)
        return candidate, new_v

    base = _semantic_base_name(scene_number, location)
    if base is None:
        base = "%s_sc_%s_v1.png" % (file_prefix(), scene_number or "XX")
    if is_free(base):
        return base, 1
    stem, ext = os.path.splitext(base)
    n = 2
    while not is_free("%s_%d%s" % (stem, n, ext)):
        n += 1
    return "%s_%d%s" % (stem, n, ext), 1


MAX_VERSION_CLAIMS = 16


def _claim_version_file(shot, old_file, rows, img_bytes):
    """Allocate the next version name and atomically create the file.

    next_version_name() is a pure check; O_CREAT|O_EXCL turns the
    subsequent file creation into an atomic claim, so even a writer that
    skips CSV_LOCK cannot sneak into the chosen name. If the claim loses,
    re-run the bump so the loser advances past the now-existing file.

    REQUIRES: caller holds CSV_LOCK (so ``rows`` and the shot row are
    stable for the duration of the allocation).
    """
    fd = frames_dir()
    os.makedirs(fd, exist_ok=True)
    last_candidate = None
    for _ in range(MAX_VERSION_CLAIMS):
        output_file, new_v = next_version_name(
            old_file, shot.get("scene_number", "XX"), rows,
            location=shot.get("location"))
        last_candidate = output_file
        out_path = os.path.join(fd, output_file)
        try:
            fh = os.open(out_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            continue
        with os.fdopen(fh, "wb") as of:
            of.write(img_bytes)
        return output_file, new_v
    raise ApiError("Version file already exists after %d attempts: %s"
                   % (MAX_VERSION_CLAIMS, last_candidate), 409)


def push_version(shot, old_file):
    """Append old_file to the shot's version_history JSON list.
    CONTRACT: version_history is stored in the CSV as a JSON-encoded list
    string ('["a.png","b.png"]') — both sides must json-parse it, never
    split on commas (filenames could contain them)."""
    try:
        history = json.loads(shot.get("version_history") or "[]")
    except json.JSONDecodeError:
        history = []
    if old_file and old_file not in history:
        history.append(old_file)
    shot["version_history"] = json.dumps(history)
    return history


def clean_version_history(shot):
    """Drop history entries whose files no longer exist on disk, so the UI
    never renders broken thumbnails."""
    try:
        history = json.loads(shot.get("version_history") or "[]")
    except json.JSONDecodeError:
        history = []
    # Build the set of existing frame basenames in ONE rglob pass instead
    # of calling frame_exists (an rglob each) per history entry.
    existing = set()
    base = Path(frames_dir())
    if base.is_dir():
        for p in base.rglob("*"):
            if not p.is_file():
                continue
            parts = p.relative_to(base).parts
            if THUMB_DIRNAME in parts or "_archive" in parts:
                continue
            if os.path.splitext(p.name)[1].lower() in ALLOWED_IMAGE_EXTS:
                existing.add(p.name.lower())
    cleaned = [h for h in history
               if os.path.basename((h or "").strip()).lower() in existing]
    if cleaned != history:
        shot["version_history"] = json.dumps(cleaned)
    return cleaned


def build_generation_prompt(shot):
    """Prompt from curated_description + lens/location/heroes/house style."""
    if prompt_system() == "v2":
        return _build_v2_generation_prompt(shot)
    if shot.get("prompt"):
        return shot["prompt"]
    curated = (shot.get("curated_description") or "").strip()
    if not curated:
        raise ApiError("Shot needs curation first — fill in the curated "
                       "description, then generate", 400)
    # If curated already ends with the house-style marker, it was built
    # during create — use it as-is to avoid double-injection.
    if "No text, no watermark, no logos" in curated:
        return curated
    # Legacy shots: build from curated + components
    parts = [curated]
    lens = (shot.get("lens") or "28mm").strip()
    if lens:
        parts.append("Shot with " + lens + " lens")
    loc = (shot.get("location") or "").strip()
    if loc:
        parts.append(loc)
    for frag in hero_fragments(shot):
        parts.append("Keep this element exactly consistent — " + frag)
    parts.append(style_suffix(shot.get("aspect_ratio")))
    return ". ".join(parts)


def prompt_system():
    """Return the effective prompt compiler flag for the active project."""
    override = os.environ.get("SHOTDASH_PROMPT_SYSTEM", "").strip().lower()
    configured = str(active_project().get("prompt_system") or "v1").strip().lower()
    return override if override in ("v1", "v2") else (
        configured if configured in ("v1", "v2") else "v1")


def _append_v2_prompt_journal(shot, compiled):
    """Best-effort project-level provenance for a v2 compilation.

    RequestJournal's standard storage is per-request under ``requests/``;
    this bridge keeps its event serialization contract while writing the
    milestone's required project-level append-only journal.
    """
    try:
        # Keep all v2 imports lazy: v1 must not depend on the package existing.
        from shotdash_v2.schema import RequestJournal, redact_secrets, utcnow

        class _PromptJournal(RequestJournal):
            def __init__(self, root):
                self.prompt_path = Path(root) / "prompt_journal.jsonl"

            def append_event(self, request_id, event):
                record = dict(event)
                record.setdefault("timestamp", utcnow())
                line = json.dumps(redact_secrets(record),
                                  ensure_ascii=False, sort_keys=True)
                with open(self.prompt_path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                return record

        name = active_project().get("name", "the-waif")
        state = (compiled.get("readiness") or {}).get("state")
        event = {
            "output_file": shot.get("output_file", ""),
            "scene_number": shot.get("scene_number", ""),
            "prompt_hash": compiled.get("prompt_hash", ""),
            "request_fingerprint": compiled.get("request_fingerprint", ""),
            "compiler_version": compiled.get("compiler_version", ""),
            "readiness": state,
            "readiness_state": state,
            "review_reasons": list(compiled.get("review_reasons") or []),
            "blocked_reasons": list(compiled.get("blocked_reasons") or []),
            "timestamp": utcnow(),
        }
        with PROMPT_JOURNAL_LOCK:
            _PromptJournal(project_dir(name)).append_event(None, event)
    except Exception as exc:
        print("Warning: could not write v2 prompt journal: %s" % exc)


def _build_v2_generation_prompt(shot):
    """Compile a live board row through prompt-system v2."""
    # Deliberately local: a missing/broken v2 package must not affect v1
    # import or operation, but must surface when v2 is explicitly selected.
    from shotdash_v2.legacy_adapter import compile_board_row, load_library

    name = active_project().get("name", "the-waif")
    library_path = os.path.join(project_dir(name), "hero_assets.json")
    library = load_library(library_path)
    style = {
        "look": project_look(),
        "aspect_ratio": project_aspect(),
        "model": active_model(),
        "quality": active_quality(),
    }
    compiled = compile_board_row(
        shot,
        library,
        scene_text=canon_scene_text(shot.get("scene_number")),
        style=style,
        model=style["model"],
        quality=style["quality"],
    )
    _append_v2_prompt_journal(shot, compiled)
    readiness = compiled.get("readiness") or {}
    if readiness.get("state") == "blocked":
        reasons = compiled.get("blocked_reasons") or []
        if not reasons:
            reasons = readiness.get("blocked_reasons") or []
        raise ApiError("v2 prompt compilation blocked: %s" %
                       ("; ".join(str(reason) for reason in reasons)
                        or "unknown blocking reason"))
    return compiled["prompt"]


def hero_regen_prompt(hero):
    """Image-to-image instruction used by mass regeneration."""
    bits = ['Update the %s "%s" in this frame so it matches this exact '
            "description: %s" % (hero.get("type", "asset"),
                                 hero.get("name", ""),
                                 (hero.get("description") or "").strip())]
    if hero.get("breakdown"):
        bits.append("Details: " + hero["breakdown"])
    if hero.get("colors"):
        bits.append("Color palette: " + hero["colors"])
    return ". ".join(bits) + EDIT_SUFFIX


def _commit_edit(old_file, img_bytes, edit_prompt, quality=None,
                  model=None, carry_over=None):
    """Write an edited frame to disk and version-bump its CSV row. Shared
    by /api/edit and the mass-regeneration worker.
    REQUIRES: caller must NOT hold CSV_LOCK (this function acquires it).
    SIDE EFFECTS: writes the new frame file AND rewrites the shots CSV.
    When carry_over is not None it is persisted on the shot row (it should
    already be a JSON string from parse_carry_over)."""
    model = model if model in IMAGE_MODELS else active_model()
    quality = (quality if quality in quality_levels_for(model)
               else active_quality(model))
    with CSV_LOCK:
        rows, fieldnames = read_csv()
        # A concurrent generate/edit may have already bumped this shot
        # while our OpenAI call was in flight; the old filename now lives
        # in version_history. Follow that chain to the current row so both
        # in-flight requests succeed with distinct versions instead of one
        # 409ing on a stale identity.
        idx, shot = find_row_by_file_or_history(rows, old_file)
        if idx is None:
            raise ApiError("Shot vanished during edit: " + old_file, 409)
        current_file = (shot.get("output_file") or "").strip()
        if not current_file:
            raise ApiError("Shot has no image to edit")
        output_file, new_v = _claim_version_file(
            shot, current_file, rows, img_bytes)
        push_version(shot, current_file)
        shot["output_file"] = output_file
        shot["status"] = "edited"
        shot["generation_method"] = "edit"
        shot["endpoint"] = "/v1/images/edits (multipart/form-data POST)"
        shot["estimated_cost"] = QUALITY_COST.get(quality, "")
        shot["quality"] = quality
        shot["model"] = model
        shot["prompt"] = edit_prompt
        shot["source_frame"] = old_file  # the file this edit was actually based on
        shot["iteration_count"] = str(new_v)
        if not shot.get("created_at"):
            shot["created_at"] = time.strftime("%Y-%m-%d")
        if carry_over is not None:
            shot["carry_over"] = carry_over
        history = clean_version_history(shot)
        write_csv(rows, fieldnames)
    return output_file, new_v, history


def generate_shot(data, batch_id=None, batch_file=None):
    """Single-shot generation path shared by /api/generate and the batch
    resume worker. When batch_id is supplied, the durable job record's
    matching file entry is marked done/failed as the shot settles."""
    if batch_id:
        if not batch_file:
            of = (data.get("output_file") or "").strip()
            batch_file = of or ("row_index:%s" % data.get("row_index"))
        batch_file = str(batch_file)
    try:
        with CSV_LOCK:
            rows, fieldnames = read_csv()
            idx, shot = resolve_shot_row(rows, data)
            # Fresh shots arrive with no curated_description (the create
            # flow never sets it) — seed it from the verbatim instructions
            # plus scene autofill BEFORE the prompt builder checks it, and
            # persist so it sticks even if the API call fails.
            if not (shot.get("curated_description") or "").strip():
                autofill_shot(shot)
                verbatim = (shot.get("verbatim_instructions") or "").strip()
                if verbatim:
                    shot["curated_description"] = verbatim[:300]
                    write_csv(rows, fieldnames)
            prompt = build_generation_prompt(shot)
            identity = (shot.get("output_file") or "").strip()
            # Capture a content signature so a blank-output_file shot (which can
            # only be re-resolved by volatile row_index) can be validated after
            # the multi-minute API call — a concurrent insert/delete could shift
            # row_index onto a different shot otherwise (TOCTOU).
            row_sig = _shot_signature(shot)
        key = require_openai_key()
        quality = requested_quality(data)
        model = requested_model(data)
        img_bytes = openai_generate_image(prompt, key, quality, model)

        with CSV_LOCK:
            rows, fieldnames = read_csv()
            if identity:
                # A concurrent generate/edit may have bumped this shot
                # while our OpenAI call was in flight; the identity we
                # captured now lives in version_history. Follow it to the
                # current row so both requests succeed with distinct
                # versions instead of one 404ing/409ing on a stale key.
                idx, shot = find_row_by_file_or_history(rows, identity)
                if idx is None:
                    raise ApiError("Shot not found: " + identity, 404)
            else:
                idx, shot = resolve_row(rows, data)
                # row_index is an index into raw CSV order; if the CSV changed
                # during generation it may now point at a different shot. Bail
                # rather than overwrite the wrong row.
                if _shot_signature(shot) != row_sig:
                    raise ApiError("Shot changed during generation — retry", 409)
            old_file = (shot.get("output_file") or "").strip()
            output_file, new_v = _claim_version_file(
                shot, old_file, rows, img_bytes)
            if old_file:
                push_version(shot, old_file)
            shot["status"] = "generated"
            shot["output_file"] = output_file
            shot["prompt"] = prompt
            shot["aspect_ratio"] = shot.get("aspect_ratio") or "2.39:1"
            shot["quality"] = quality
            shot["model"] = model
            shot["generation_method"] = shot.get("generation_method") or "generate"
            shot["estimated_cost"] = QUALITY_COST.get(quality, "")
            shot["iteration_count"] = str(new_v)
            if not shot.get("created_at"):
                shot["created_at"] = time.strftime("%Y-%m-%d")
            if not shot.get("lens"):
                shot["lens"] = "28mm"
            if not shot.get("endpoint"):
                shot["endpoint"] = "/v1/images/generations (JSON POST)"
            if not shot.get("curated_description"):
                shot["curated_description"] = (shot.get("verbatim_instructions") or "")[:300]
            autofill_shot(shot)
            history = clean_version_history(shot)
            write_csv(rows, fieldnames)
        payload = {"ok": True, "output_file": output_file,
                   "size_kb": len(img_bytes) // 1024, "version": new_v,
                   "history": history}
    except Exception as e:
        if batch_id and batch_file:
            try:
                update_durable_job_file(batch_id, batch_file, "failed",
                                        error=str(e))
            except Exception:
                pass
        raise
    if batch_id and batch_file:
        try:
            update_durable_job_file(batch_id, batch_file, "done",
                                    result=payload["output_file"])
        except Exception:
            pass
    return payload


def _run_generate_job(job_id):
    """Resume worker for a generate_all batch: re-queues only files still
    pending or failed through the normal single-shot generation path."""
    job = load_durable_job(job_id)
    if not job:
        return
    quality = job.get("quality") or active_quality()
    model = job.get("model") or active_model()
    for item in job.get("files", []):
        if item.get("status") not in ("pending", "failed"):
            continue
        file_key = str(item.get("file") or "").strip()
        data = {"quality": quality, "model": model}
        if file_key.startswith("row_index:"):
            try:
                data["row_index"] = int(file_key.split(":", 1)[1])
            except ValueError:
                data["output_file"] = file_key
        else:
            data["output_file"] = file_key
        try:
            payload = generate_shot(data)
            job_step(job_id, file=payload.get("output_file"),
                     file_key=file_key, status="done")
        except Exception as e:
            job_step(job_id, error="%s: %s" % (file_key, e),
                     file_key=file_key, status="failed")
    job_finish(job_id, "completed")


def _run_mass_regen_job(job_id):
    """Resume worker for mass_regen: image-to-image edit each incomplete
    tagged frame through _commit_edit."""
    job = load_durable_job(job_id)
    if not job:
        return
    hero = hero_by_id(load_heroes(), job.get("hero_id"))
    if hero is None:
        raise ApiError("Unknown hero: " + str(job.get("hero_id")), 404)
    key = require_openai_key()
    prompt = job.get("prompt") or hero_regen_prompt(hero)
    fd = frames_dir()
    for item in job.get("files", []):
        if item.get("status") not in ("pending", "failed"):
            continue
        of = str(item.get("file") or "").strip()
        try:
            src = os.path.join(fd, of)
            if not os.path.isfile(src):
                src = find_in_tree(fd, os.path.basename(of))
            if not src:
                raise ApiError("Source frame missing: " + of)
            with open(src, "rb") as f:
                source_bytes = f.read()
            img_bytes = openai_edit_image(source_bytes, prompt, key)
            new_file, _, _ = _commit_edit(of, img_bytes, prompt)
            job_step(job_id, file=new_file, file_key=of, status="done")
        except Exception as e:
            job_step(job_id, error="%s: %s" % (of, e),
                     file_key=of, status="failed")
    job_finish(job_id, "completed")


def _run_ref_variations_job(job_id, existing_ok=True):
    """Re-generate each incomplete variation file into its original
    relative path. When ``existing_ok`` is true (resume path), a file that
    already exists is treated as done; the original synchronous endpoint
    passes False to preserve its 409-on-collision behaviour."""
    job = load_durable_job(job_id)
    if not job:
        return
    key = require_openai_key()
    prompt = job.get("prompt") or ""
    quality = job.get("quality") or active_quality()
    for item in job.get("files", []):
        if item.get("status") not in ("pending", "failed"):
            continue
        rel = str(item.get("file") or "").strip()
        out_path = os.path.join(refs_dir(), rel)
        try:
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            if os.path.exists(out_path):
                if not existing_ok:
                    raise ApiError("File already exists: " + os.path.basename(rel), 409)
                job_step(job_id, file=rel, file_key=rel, status="done")
                continue
            img_bytes = openai_generate_image(prompt, key, quality)
            with open(out_path, "wb") as of:
                of.write(img_bytes)
            job_step(job_id, file=rel, file_key=rel, status="done")
        except Exception as e:
            job_step(job_id, error="%s: %s" % (rel, e),
                     file_key=rel, status="failed")
    job_finish(job_id, "completed")


def run_durable_job(job_id):
    """Synchronously work the incomplete files of a durable job. Callers
    that need it async (HTTP handlers) use start_job_worker."""
    job = load_durable_job(job_id)
    if not job:
        return
    kind = job.get("kind")
    if kind == "generate_all":
        _run_generate_job(job_id)
    elif kind == "mass_regen":
        _run_mass_regen_job(job_id)
    elif kind == "ref_variations":
        _run_ref_variations_job(job_id, existing_ok=False)
    else:
        finish_durable_job(job_id, "completed")


def start_job_worker(job_id, req_ctx):
    """Run a durable job in a daemon thread that inherits the request's
    project snapshot."""
    def worker():
        set_ctx(req_ctx)
        try:
            run_durable_job(job_id)
        except Exception as e:
            print("Warning: durable job %s failed: %s" % (job_id, e))
            finish_durable_job(job_id, "failed")
    threading.Thread(target=worker, daemon=True).start()


# -- Request throttling ------------------------------------------------------
# Generate/edit calls hold a worker thread for up to 3 minutes each; a
# per-IP semaphore caps how many can be in flight at once (503 beyond that).
THROTTLED_ROUTES = {"/api/generate", "/api/edit", "/api/generate_ref",
                    "/api/ref_edit", "/api/mass_regen", "/api/describe_ref",
                    "/api/ref_variations", "/api/generate_from_hero",
                    "/api/generic/generate", "/api/generic/prompt-fill"}
_GEN_SEMS = {}
_GEN_SEMS_LOCK = threading.Lock()


def _gen_semaphore(ip):
    with _GEN_SEMS_LOCK:
        sem = _GEN_SEMS.get(ip)
        if sem is None:
            # Bound the registry so it can't grow unbounded across IPs.
            # Worst case a flush costs a few extra semaphore allocations;
            # there's no correctness impact.
            if len(_GEN_SEMS) > 500:
                _GEN_SEMS.clear()
            sem = threading.BoundedSemaphore(GEN_CONCURRENCY)
            _GEN_SEMS[ip] = sem
        return sem


# -- HTTP handler ----------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "ShotDash/2.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # quiet

    # === RESPONSE PLUMBING ===
    # Shared send helpers. Everything user-visible goes through _respond;
    # JSON errors through _error. No endpoint writes to self.wfile directly.
    def _respond(self, status, content_type, body_bytes, cache=False):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body_bytes)))
            if cache:
                # Version-stamped filenames (e.g. _v7.png) never change once
                # written, so they are safe to cache forever.
                self.send_header("Cache-Control",
                                 "public, max-age=31536000, immutable")
            else:
                self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body_bytes)
        except (BrokenPipeError, ConnectionResetError):
            pass  # client disconnected mid-transfer

    def _json(self, data, status=200):
        self._respond(status, "application/json", json.dumps(data).encode())

    def _error(self, msg, status=400):
        self._json({"error": msg}, status)

    def _file(self, path, content_type, cache=False):
        if not os.path.isfile(path):
            return self._error("File not found", 404)
        if cache:
            try:
                st = os.stat(path)
                etag = '"%x-%x"' % (int(st.st_mtime), st.st_size)
            except OSError:
                etag = None
            if etag:
                if self.headers.get("If-None-Match") == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control",
                                     "public, max-age=31536000, immutable")
                    self.end_headers()
                    return
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError as e:
            return self._error("Could not read file: %s" % e, 500)
        if cache and etag:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control",
                             "public, max-age=31536000, immutable")
            self.send_header("ETag", etag)
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
        else:
            self._respond(200, content_type, body, cache=cache)

    def _serve_image(self, filepath, cache=False):
        ext = os.path.splitext(filepath)[1].lower().lstrip(".")
        self._file(filepath, CT.get(ext, "application/octet-stream"),
                   cache=cache)

    def _download(self, body, content_type, filename, extra_headers=None):
        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % filename)
            self.send_header("Content-Length", str(len(body)))
            for _hk, _hv in (extra_headers or {}).items():
                self.send_header(_hk, str(_hv))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            raise ApiError("Bad Content-Length")
        # The Generic tab posts base64 image bytes inline (uploads, and the
        # data URIs an edit forwards), so it gets a larger ceiling. Every
        # other route keeps the 1 MB limit.
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/generic/"):
            limit, label = GENERIC_MAX_UPLOAD_BYTES, "25 MB"
        elif path.startswith("/api/screenplay/"):
            limit, label = SCREENPLAY_MAX_BYTES, "10 MB"
        else:
            limit, label = MAX_BODY_BYTES, "1 MB"
        if length > limit:
            # body is left unread — don't reuse this connection
            self.close_connection = True
            raise ApiError("Request body too large (max %s)" % label, 413)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw)
        except ValueError:   # JSONDecodeError and the int-literal limit
            raise ApiError("Invalid JSON")
        if not isinstance(data, dict):
            raise ApiError("Expected a JSON object")
        return data

    # === GET ENDPOINTS (read-only + image serving) ===
    def do_GET(self):
        snapshot_ctx()
        try:
            self._route_get()
        except ApiError as e:
            self._error(str(e), e.status)
        except Exception as e:
            self._error("Server error: %r" % e, 500)

    def _route_get(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/":
            self._file(HTML_PATH, CT["html"])

        elif path == "/api/health":
            self._json({"ok": True, "time": time.time()})

        elif path == "/api/presentations":
            with PRESENTATIONS_LOCK:
                store = load_presentations()
            self._json(store)

        elif path == "/api/costs":
            with CSV_LOCK:
                rows, _ = read_csv()
            self._json(aggregate_costs(rows))

        elif path == "/favicon.ico":
            self._respond(204, "image/x-icon", b"")

        elif path == "/api/shots":
            with CSV_LOCK:
                rows, _ = read_csv()
            self._json({"shots": rows})

        elif path == "/api/frames":
            images = list_images(frames_dir())

            def prefer(new, old):
                # basename collisions: root frames dir wins, then the
                # alphabetically first subdir
                if old is None:
                    return True
                new_root, old_root = "/" not in new, "/" not in old
                if new_root != old_root:
                    return new_root
                return new < old

            frames, frames_lower = {}, {}
            for img in images:
                base = os.path.basename(img)
                if prefer(img, frames.get(base)):
                    frames[base] = img
                low = base.lower()
                if prefer(img, frames_lower.get(low)):
                    frames_lower[low] = img
            self._json({"frames": frames, "frames_lower": frames_lower,
                        "all": images})

        elif path == "/api/refs":
            cats = refs_by_category()
            flat = [f for imgs in cats.values() for f in imgs]
            self._json({"categories": cats, "images": flat})

        elif path == "/api/archived_refs":
            arch, binned = archived_refs()
            self._json({"archived": arch, "binned": binned})

        elif path == "/api/projects":
            proj = active_project()
            self._json({
                "projects": list_projects(),
                "active": proj.get("name", ""),
                "settings": {k: proj.get(k, "") for k in
                             PROJECT_SETTING_KEYS},
                "models": [{"id": mid, "label": IMAGE_MODELS[mid]["label"]}
                           for mid in IMAGE_MODELS],
                "qualities": list(QUALITY_LEVELS),
                "qualities_by_model": {mid: list(quality_levels_for(mid))
                                       for mid in IMAGE_MODELS},
                "costs": dict(QUALITY_COST),
            })

        elif path == "/api/screenplay":
            sp = load_screenplay()
            self._json({"current": None if not sp else {
                "source": sp.get("source"), "draft": sp.get("draft"),
                "imported": sp.get("imported"), "format": sp.get("format"),
                "scene_count": len(sp["scenes"]), "history": sp.get("history") or []}})

        elif path == "/api/canon":
            scenes = canon_scenes()
            self._json({"scenes": scenes,
                        "map": {s["id"]: s["label"] for s in scenes}})

        elif path == "/api/shotlist":
            with SHOTLIST_LOCK:
                rows = read_shotlist()
            sort_shotlist(rows)
            self._json({"rows": rows, "columns": SHOTLIST_COLUMNS})

        elif path == "/api/heroes":
            self._json({"heroes": load_heroes()})

        elif path == "/api/categories":
            # Pre-populated category tree (locations > sub-locations,
            # characters, hero_props, vehicles) plus any category that has
            # images on disk. Flat 'a/b' paths; the client builds the tree.
            cats = sorted(set(known_categories()) | set(refs_by_category()))
            self._json({"categories": cats, "roots": REF_ROOT_CATEGORIES})

        elif path == "/api/jobs":
            self.api_jobs()

        elif path == "/api/job_status":
            q = urllib.parse.parse_qs(parsed.query)
            jid = (q.get("id") or [""])[0]
            # Durable records carry the authoritative per-file statuses;
            # fall back to the in-memory registry for legacy/non-durable jobs.
            job = load_durable_job(jid)
            if job:
                self._json(job)
            else:
                with JOBS_LOCK:
                    job = dict(JOBS.get(jid) or {})
                if job:
                    self._json(job)
                else:
                    self._error("Unknown job: " + jid, 404)

        elif path == "/api/export":
            self._export(parsed)

        elif path.startswith("/api/presentation_pdf/"):
            filename = urllib.parse.unquote(path[len("/api/presentation_pdf/"):])
            if not filename or "/" in filename or "\\" in filename or ".." in filename:
                raise ApiError("Invalid PDF filename", 400)
            pdf_path = os.path.join(
                project_dir(active_project().get("name", "the-waif")),
                "exports", filename)
            if not os.path.isfile(pdf_path):
                raise ApiError("File not found", 404)
            with open(pdf_path, "rb") as f:
                self._download(f.read(), "application/pdf", filename)

        elif path.startswith("/api/thumb/frame/"):
            rel = urllib.parse.unquote(path[len("/api/thumb/frame/"):])
            filepath = safe_path(frames_dir(), rel)
            if not filepath:
                filepath = find_in_tree(frames_dir(), os.path.basename(rel))
            if filepath:
                self._serve_image(make_thumbnail(filepath, frames_dir(), 200),
                                  cache=True)
            else:
                self._error("Frame not found: " + rel, 404)

        elif path.startswith("/api/thumb/ref/"):
            rel = urllib.parse.unquote(path[len("/api/thumb/ref/"):])
            filepath = safe_path(refs_dir(), rel)
            if not filepath:
                filepath = find_in_tree(refs_dir(), os.path.basename(rel))
            if filepath:
                self._serve_image(make_thumbnail(filepath, refs_dir(), 150),
                                  cache=True)
            else:
                self._error("Reference not found: " + rel, 404)

        elif path.startswith("/api/preview/frame/"):
            rel = urllib.parse.unquote(path[len("/api/preview/frame/"):])
            filepath = safe_path(frames_dir(), rel)
            if not filepath:
                filepath = find_in_tree(frames_dir(), os.path.basename(rel))
            if filepath:
                self._serve_image(make_thumbnail(
                    filepath, frames_dir(), FRAME_PREVIEW_WIDTH,
                    cache_dirname=PREVIEW_DIRNAME), cache=True)
            else:
                self._error("Frame not found: " + rel, 404)

        elif path.startswith("/api/frame/"):
            rel = urllib.parse.unquote(path[len("/api/frame/"):])
            filepath = safe_path(frames_dir(), rel)
            if not filepath:
                filepath = find_in_tree(frames_dir(), os.path.basename(rel))
            if filepath:
                self._serve_image(filepath, cache=True)
            else:
                self._error("Frame not found: " + rel, 404)

        elif path.startswith("/api/ref/"):
            rel = urllib.parse.unquote(path[len("/api/ref/"):])
            filepath = safe_path(refs_dir(), rel)
            if not filepath:
                filepath = find_in_tree(refs_dir(), os.path.basename(rel))
            if filepath:
                self._serve_image(filepath, cache=True)
            else:
                self._error("Reference not found: " + rel, 404)

        elif path == "/api/generic/providers":
            self.api_generic_providers()

        elif path == "/api/generic/list":
            self.api_generic_list()
        elif path == "/api/generic/prompt-state":
            self.api_generic_prompt_state()

        elif path.startswith("/api/thumb/generic/"):
            name = urllib.parse.unquote(path[len("/api/thumb/generic/"):])
            filepath = generic_file_path(name)
            if filepath:
                self._serve_image(
                    make_thumbnail(filepath, GENERIC_DIR,
                                   GENERIC_THUMB_WIDTH), cache=True)
            else:
                self._error("Image not found: " + name, 404)

        elif path.startswith("/api/generic/file/"):
            name = urllib.parse.unquote(path[len("/api/generic/file/"):])
            filepath = generic_file_path(name)
            if filepath:
                self._serve_image(filepath, cache=True)
            else:
                self._error("Image not found: " + name, 404)

        else:
            self._error("Not found", 404)

    # === EXPORT ENDPOINTS ===
    # Absolute filesystem paths that must never leak into an export dump
    # (they expose server layout, especially in --public mode).
    _EXPORT_SENSITIVE_KEYS = {"csv_path", "frames_dir", "refs_dir",
                              "canon_dir", "shotlist_path"}

    def _export(self, parsed):
        """GET /api/export?what=shots|shotlist|all&format=csv|json"""
        q = urllib.parse.parse_qs(parsed.query)
        what = (q.get("what") or ["all"])[0]
        fmt = (q.get("format") or ["json"])[0]
        stamp = time.strftime("%Y%m%d_%H%M%S")
        proj = active_project()
        pname = _slug(proj.get("name", "project")) or "project"
        if fmt == "csv":
            if what == "shots":
                with CSV_LOCK:
                    rows, fieldnames = read_csv()
                body = csv_bytes(rows, fieldnames)
            elif what == "shotlist":
                with SHOTLIST_LOCK:
                    rows = read_shotlist()
                sort_shotlist(rows)
                body = csv_bytes(rows, SHOTLIST_COLUMNS)
            else:
                raise ApiError("CSV export needs what=shots or what=shotlist")
            self._download(body, "text/csv",
                           "%s_%s_%s.csv" % (pname, what, stamp))
            return
        # JSON: full project dump (shots + shotlist + heroes + categories)
        with CSV_LOCK:
            shots, _ = read_csv()
        with SHOTLIST_LOCK:
            shotlist = read_shotlist()
        sort_shotlist(shotlist)
        payload = {
            "project": proj.get("name", ""),
            "exported": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "settings": {k: v for k, v in proj.items()
                         if k not in self._EXPORT_SENSITIVE_KEYS},
            "shots": shots,
            "shotlist": shotlist,
            "heroes": load_heroes(),
            "reference_categories": refs_by_category(),
        }
        if what == "shots":
            payload = {"project": payload["project"],
                       "exported": payload["exported"], "shots": shots}
        elif what == "shotlist":
            payload = {"project": payload["project"],
                       "exported": payload["exported"], "shotlist": shotlist}
        self._download(json.dumps(payload, indent=2).encode(),
                       "application/json",
                       "%s_%s_%s.json" % (pname, what, stamp))

    # === POST DISPATCH ===
    # GOTCHA: POST_ROUTES is populated AFTER the class body (bottom of this
    # file). Any method accidentally dedented out of Handler makes that table
    # raise AttributeError at import — the server won't start. That's the
    # failure mode of careless pasting in this class; keep 4-space method
    # indentation and re-run py_compile after edits here.
    POST_ROUTES = {}  # filled in below the class body

    def do_POST(self):
        snapshot_ctx()
        parsed = urllib.parse.urlparse(self.path)
        self.post_query = urllib.parse.parse_qs(parsed.query)
        handler = self.POST_ROUTES.get(parsed.path)
        if handler is None:
            return self._error("Unknown endpoint: " + parsed.path, 404)
        # CSRF / DNS-rebinding hardening: browsers can't send a cross-origin
        # application/json POST without a preflight, so require it.
        ct = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if ct.lower() != "application/json":
            self.close_connection = True
            return self._error("Content-Type must be application/json", 415)
        sem = None
        if parsed.path in THROTTLED_ROUTES:
            sem = _gen_semaphore(self.client_address[0])
            if not sem.acquire(blocking=False):
                return self._error("Too many concurrent generate/edit "
                                   "requests — try again shortly", 503)
        try:
            data = self._read_body()
            handler(self, data)
        except ApiError as e:
            self._error(str(e), e.status)
        except Exception as e:
            self._error("Server error: %r" % e, 500)
        finally:
            if sem is not None:
                sem.release()

    # === SHOT CSV ENDPOINTS (reorder / create / update / archive) ===
    def api_reorder_scene(self, data):
        """Reorder storyboards within one scene: 'order' lists the rows (by
        output_file, or {row_index} for rows without one) in their new order.
        They exchange their existing scene_order positions, so a filtered
        subset reorders among itself; shot numbers never change."""
        order = data.get("order")
        if not isinstance(order, list) or not order:
            raise ApiError("Missing order")
        with CSV_LOCK:
            rows, fieldnames = read_csv()
            targets, seen = [], set()
            for item in order:
                try:
                    _, r = resolve_row(rows, item if isinstance(item, dict)
                                       else {"output_file": item})
                except ApiError:
                    continue
                if id(r) not in seen:
                    seen.add(id(r))
                    targets.append(r)
            if not targets:
                raise ApiError("No matching storyboards in order list")
            scenes = {(r.get("scene_number") or "").strip().upper() for r in targets}
            if len(scenes) != 1:
                raise ApiError("Storyboards can only be reordered within one scene", 400)
            slots = sorted((_num(r.get("scene_order"), 10 ** 9) for r in targets))
            for r, slot in zip(targets, slots):
                r["scene_order"] = "%d" % slot if slot < 10 ** 9 else ""
            write_csv(rows, fieldnames)
        self._json({"ok": True, "reordered": len(targets)})

    def api_create(self, data):
        with CSV_LOCK:
            rows, fieldnames = read_csv()
            new_row, pos = build_new_shot_row(rows, fieldnames, data)
            rows.insert(pos, new_row)
            write_csv(rows, fieldnames)
        self._json({"ok": True, "row": new_row})

    def api_update(self, data):
        """Set one field. Accepts {field, value} plus a resolve_row payload
        (output_file | row_index). Also accepts the legacy payload
        {row_index, status: X}. GOTCHA: field can be ANY CSV column,
        including output_file — writing a duplicate output_file here breaks
        the identity invariant; the frontend never does this, keep it so."""
        field = data.get("field")
        value = data.get("value")
        if field is None and "status" in data:
            field, value = "status", data.get("status")
        if not field:
            raise ApiError("Missing field")
        with CSV_LOCK:
            rows, fieldnames = read_csv()
            if field not in fieldnames:
                raise ApiError("Unknown field: " + str(field))
            idx, row = resolve_row(rows, data)
            new_value = str(value if value is not None else "")
            # output_file keys file lookups everywhere else; a duplicate would
            # break the identity invariant, so reject one here.
            if field == "output_file" and new_value.strip():
                for j, other in enumerate(rows):
                    if j != idx and (other.get("output_file") or "").strip() == new_value.strip():
                        raise ApiError("Duplicate output_file: " + new_value, 409)
            if field == "status" and new_value not in SHOT_STATUSES:
                raise ApiError("Status must be one of: " + ", ".join(SHOT_STATUSES))
            if field == "shot_number":
                # shot_number is a permanent unique ID
                if _num(new_value) is None:
                    raise ApiError("Shot number must be a number")
                for j, other in enumerate(rows):
                    if j != idx and _num(other.get("shot_number")) == _num(new_value):
                        raise ApiError("Shot %s already exists" % new_value, 409)
            moved_scene = (field == "scene_number" and
                           new_value.strip().upper() != (row.get("scene_number") or "").strip().upper())
            row[field] = new_value
            if moved_scene:
                place_in_scene(rows, row)   # joins the end of its new scene
            write_csv(rows, fieldnames)
        self._json({"ok": True})

    api_edit_text = api_update  # same semantics, kept for URL compatibility

    def api_archive(self, data):
        with CSV_LOCK:
            rows, fieldnames = read_csv()
            idx, row = resolve_row(rows, data)
            prev = row.get("status") or "pending"
            row["status"] = "archived"
            row["archived_by"] = ""      # archived by hand: a draft won't restore it
            write_csv(rows, fieldnames)
        self._json({"ok": True, "previous_status": prev})

    def api_unarchive(self, data):
        """Restore an archived shot. 'restore_status' lets the client undo
        to the exact pre-archive status; otherwise a sensible default is
        chosen (generated if an image exists, else pending)."""
        restore = (data.get("restore_status") or "").strip()
        with CSV_LOCK:
            rows, fieldnames = read_csv()
            idx, row = resolve_row(rows, data)
            row["archived_by"] = ""
            if restore and restore != "archived":
                row["status"] = restore
            elif frame_exists(row.get("output_file")):
                row["status"] = "generated"
            else:
                row["status"] = "pending"
            write_csv(rows, fieldnames)
        self._json({"ok": True, "status": row["status"]})

    # === GENERATION ENDPOINTS (OpenAI image calls) ===
    # The OpenAI call happens OUTSIDE the CSV lock (it can take 3 minutes);
    # the row is re-resolved afterwards in case the CSV changed meanwhile.

    def api_generate(self, data):
        payload = generate_shot(
            data, batch_id=data.get("batch_id") or None,
            batch_file=data.get("batch_file") or None)
        self._json(payload)

    def api_edit(self, data):
        # CONTRACT: body = {edit_instructions, edit_suffix?, hero_tags?,
        # carry_over?, quality?} + resolve_row payload (output_file |
        # row_index). hero_tags is comma-separated names/ids; edit_suffix
        # replaces the built-in suffix when non-empty (frontend "Edit
        # behaviour" field); carry_over is a dict of checkbox values whose
        # explicit keep/free instructions are appended to edit_instructions.
        # The client loops for multi-edit (count is client-side).
        edit_instructions = (data.get("edit_instructions") or "").strip()
        if not edit_instructions:
            raise ApiError("Missing edit_instructions")
        with CSV_LOCK:
            rows, fieldnames = read_csv()
            idx, shot = resolve_shot_row(rows, data)
            old_file = (shot.get("output_file") or "").strip()
            if not old_file:
                raise ApiError("Shot has no image to edit")
            source_path = os.path.join(frames_dir(), old_file)
            if not os.path.exists(source_path):
                source_path = find_in_tree(frames_dir(),
                                           os.path.basename(old_file))
                if not source_path:
                    raise ApiError("Source image not found: " + old_file)
            with open(source_path, "rb") as sf:
                source_data = sf.read()
        # Assemble the final prompt: hero fragments (consistency), then the
        # edit itself, then the behaviour suffix. The old code built the
        # hero-injected string into a variable it never sent (so tagged
        # heroes had no effect on the edit) and dropped the client's
        # edit_suffix field entirely.
        parts = []
        hero_tags = (data.get("hero_tags") or "").strip()
        if hero_tags:
            fragments = hero_fragments({"hero_tags": hero_tags})
            if fragments:
                parts.append(". ".join(
                    "Keep this element exactly consistent — " + f
                    for f in fragments))
        parts.append(edit_instructions)
        carry_over_provided = "carry_over" in data
        if carry_over_provided:
            parts.extend(build_carry_over_instructions(data.get("carry_over")))
        edit_prompt = ". ".join(parts).rstrip(".")
        suffix = (data.get("edit_suffix") or "").strip()
        if suffix:
            edit_prompt += ". " + suffix
        elif carry_over_provided:
            # The carry-over checkboxes already spell out what is locked and
            # what may change, so fall back to the style-only suffix instead
            # of the legacy EDIT_SUFFIX (whose "keep everything else" line
            # would contradict an unchecked box).
            edit_prompt += EDIT_STYLE_SUFFIX
        else:
            edit_prompt += EDIT_SUFFIX
        carry_over_json = json.dumps(parse_carry_over(data.get("carry_over"))) \
            if carry_over_provided else None
        key = require_openai_key()
        quality = requested_quality(data)
        model = requested_model(data)
        img_bytes = openai_edit_image(source_data, edit_prompt, key, quality,
                                      model)
        output_file, new_v, history = _commit_edit(old_file, img_bytes,
                                                   edit_prompt, quality,
                                                   model, carry_over_json)
        self._json({"ok": True, "output_file": output_file,
                    "size_kb": len(img_bytes) // 1024, "version": new_v,
                    "history": history})

    def api_swap_version(self, data):
        swap_file = (data.get("swap_file") or "").strip()
        if not swap_file:
            raise ApiError("Missing swap_file")
        with CSV_LOCK:
            rows, fieldnames = read_csv()
            idx, shot = resolve_row(rows, data)
            try:
                history = json.loads(shot.get("version_history") or "[]")
            except json.JSONDecodeError:
                history = []
            if swap_file not in history:
                raise ApiError("File not in version history")
            if not frame_exists(swap_file):
                raise ApiError("File not found on disk: " + swap_file)
            for j, other in enumerate(rows):
                if j != idx and (other.get("output_file") or "").strip() == swap_file:
                    raise ApiError("Another storyboard is using %s — duplicate it "
                                   "instead of swapping to it" % swap_file, 409)
            current = shot.get("output_file") or ""
            history.remove(swap_file)
            if current:
                history.append(current)
            shot["output_file"] = swap_file
            shot["version_history"] = json.dumps(history)
            cleaned = clean_version_history(shot)
            write_csv(rows, fieldnames)
        self._json({"ok": True, "current": swap_file, "history": cleaned})

    def api_generate_ref(self, data):
        verbatim = (data.get("verbatim_instructions") or "").strip()
        if not verbatim:
            raise ApiError("Missing verbatim_instructions")
        # Slashes are allowed so sub-categories (locations/cabin) keep their
        # directory structure; the filename uses only the last segment.
        category = re.sub(r"[^A-Za-z0-9_\-/]", "_",
                          (data.get("category") or "misc").strip()).strip("/")
        category = "/".join(seg for seg in category.split("/") if seg)
        category = category or "misc"
        cat_leaf = category.split("/")[-1]
        key = require_openai_key()
        quality = requested_quality(data)
        prompt = verbatim + ". " + HOUSE_STYLE
        count = max(1, min(9, int(data.get("count") or 1)))
        files = []
        stamp = time.strftime("%Y%m%d_%H%M%S")
        cat_dir = os.path.join(refs_dir(), category)
        os.makedirs(cat_dir, exist_ok=True)
        for n in range(count):
            img_bytes = openai_generate_image(prompt, key, quality)
            fname = "ref_%s_%s_%d.png" % (cat_leaf, stamp, n + 1)
            out_path = os.path.join(cat_dir, fname)
            if os.path.exists(out_path):
                raise ApiError("File already exists: " + fname, 409)
            with open(out_path, "wb") as of:
                of.write(img_bytes)
            files.append(category + "/" + fname)
        self._json({"ok": True, "files": files, "file": files[0],
                    "category": category, "size_kb": len(img_bytes) // 1024})

    # === REFERENCE FILE ENDPOINTS (archive / bin / move — never delete) ===
    @staticmethod
    def _strip_archive_prefix(rel):
        if rel.startswith(REF_BIN + "/"):
            return rel[len(REF_BIN) + 1:]
        if rel.startswith(REF_ARCHIVE + "/"):
            return rel[len(REF_ARCHIVE) + 1:]
        return rel

    def _move_ref(self, rel, dest_rel):
        """Move a ref inside the refs dir, uniquifying on collision.
        SIDE EFFECTS: renames a file on disk (never copies, never deletes).
        Returns the possibly-uniquified dest rel path — callers must report
        THAT to the client, not the requested one."""
        rd = refs_dir()
        filepath = safe_path(rd, rel)
        if not filepath:
            raise ApiError("Reference not found: " + rel, 404)
        dest = os.path.join(rd, dest_rel)
        if os.path.abspath(dest) == os.path.abspath(filepath):
            return rel
        os.makedirs(os.path.dirname(dest) or rd, exist_ok=True)
        if os.path.exists(dest):
            base, ext = os.path.splitext(dest_rel)
            n = 2
            while os.path.exists(os.path.join(rd, "%s_%d%s" % (base, n, ext))):
                n += 1
            dest_rel = "%s_%d%s" % (base, n, ext)
            dest = os.path.join(rd, dest_rel)
        os.replace(filepath, dest)
        repoint_presentation_ref(rel, dest_rel)
        return dest_rel

    def api_ref_archive(self, data):
        rel = (data.get("file") or "").strip()
        orig = self._strip_archive_prefix(rel)
        moved = self._move_ref(rel, REF_ARCHIVE + "/" + orig)
        self._json({"ok": True, "file": moved})

    def api_ref_bin(self, data):
        """Move a reference to the bin (a subfolder of the archive). This
        replaces deletion — the file stays on disk forever."""
        rel = (data.get("file") or "").strip()
        orig = self._strip_archive_prefix(rel)
        moved = self._move_ref(rel, REF_BIN + "/" + orig)
        self._json({"ok": True, "file": moved})

    api_ref_delete = api_ref_bin  # legacy URL — now bins instead of deleting

    def api_ref_restore(self, data):
        rel = (data.get("file") or "").strip()
        orig = self._strip_archive_prefix(rel)
        if orig == rel:
            raise ApiError("Reference is not archived: " + rel)
        moved = self._move_ref(rel, orig)
        self._json({"ok": True, "file": moved})

    def api_ref_move(self, data):
        rel = (data.get("file") or "").strip()
        category = re.sub(r"[^A-Za-z0-9_\-/]", "_",
                          (data.get("category") or "").strip()).strip("/")
        if not category:
            raise ApiError("Missing category")
        if category == REF_ARCHIVE or category.startswith(REF_ARCHIVE + "/"):
            raise ApiError("Use archive/bin actions instead of moving into "
                           + REF_ARCHIVE)
        filepath = safe_path(refs_dir(), rel)
        if not filepath:
            raise ApiError("Reference not found: " + rel, 404)
        dest_rel = category + "/" + os.path.basename(filepath)
        dest = os.path.join(refs_dir(), dest_rel)
        if os.path.abspath(dest) == os.path.abspath(filepath):
            return self._json({"ok": True, "file": rel})
        if os.path.exists(dest):
            raise ApiError("A file with that name already exists in " + category, 409)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.replace(filepath, dest)
        repoint_presentation_ref(rel, dest_rel)
        cats = known_categories()
        if category not in cats:
            save_categories(cats + [category])
        self._json({"ok": True, "file": dest_rel})

    def api_category_add(self, data):
        category = re.sub(r"[^A-Za-z0-9_\-/]", "_",
                          (data.get("category") or "").strip()).strip("/")
        if not category:
            raise ApiError("Missing category")
        cats = known_categories()
        if category not in cats:
            save_categories(cats + [category])
        self._json({"ok": True, "category": category})


    def api_ref_edit(self, data):
        rel = (data.get("file") or "").strip()
        instructions = (data.get("edit_instructions") or "").strip()
        if not instructions:
            raise ApiError("Missing edit_instructions")
        filepath = safe_path(refs_dir(), rel)
        if not filepath:
            raise ApiError("Reference not found: " + rel, 404)
        count = max(1, min(9, int(data.get("count") or 1)))
        quality = requested_quality(data)
        key = require_openai_key()
        with open(filepath, "rb") as f:
            source_bytes = f.read()
        prompt = instructions + ". " + EDIT_SUFFIX
        rel_dir = os.path.dirname(rel)
        stem = os.path.basename(filepath).rsplit(".", 1)[0]
        stamp = time.strftime("%Y%m%d_%H%M%S")
        files = []
        for n in range(count):
            img_bytes = openai_edit_image(source_bytes, prompt, key, quality)
            fname = "%s_edit_%s_%d.png" % (stem, stamp, n + 1)
            out_path = os.path.join(os.path.dirname(filepath), fname)
            if os.path.exists(out_path):
                raise ApiError("File already exists: " + fname, 409)
            with open(out_path, "wb") as of:
                of.write(img_bytes)
            files.append((rel_dir + "/" if rel_dir else "") + fname)
        self._json({"ok": True, "files": files, "file": files[0]})

    def api_describe_ref(self, data):
        """Reference image -> textual description via GPT-4o vision. The
        result is returned for the client to copy or save onto a hero
        asset's canonical description."""
        rel = (data.get("file") or "").strip()
        if not rel:
            raise ApiError("Missing file")
        filepath = safe_path(refs_dir(), rel)
        if not filepath:
            raise ApiError("Reference not found: " + rel, 404)
        key = require_openai_key()
        with open(filepath, "rb") as f:
            img_bytes = f.read()
        ext = os.path.splitext(filepath)[1].lower()
        mime = CT.get(ext.lstrip(".")) if ext in ALLOWED_IMAGE_EXTS else None
        description = openai_describe_image(img_bytes, mime or "image/png",
                                            key)
        self._json({"ok": True, "file": rel, "description": description,
                    "model": VISION_MODEL})

    # === SHOT DUPLICATION ===
    def api_duplicate(self, data):
        """Copy a shot row under a new unique output_file; the frame file
        (if any) is copied too so the duplicate previews immediately."""
        with CSV_LOCK:
            rows, fieldnames = read_csv()
            idx, row = resolve_row(rows, data)
            new_row = {f: row.get(f, "") or "" for f in fieldnames}
            # Names already spoken for: the CSV's output_files plus anything
            # sitting in the frames dir, so a duplicate never lands on an
            # orphaned file no row points at (the copy below would clobber it).
            taken = {(r.get("output_file") or "").strip() for r in rows}

            def _dup_free(name):
                return (name not in taken
                        and not os.path.exists(os.path.join(frames_dir(),
                                                            name)))

            of = (row.get("output_file") or "").strip()
            if of:
                base, ext = os.path.splitext(of)
                # Copy chains never stack: ``x_v6_copy`` duplicated becomes
                # ``x_v6_copy2`` (or the next free numbered copy), not
                # ``x_v6_copy_copy``. Strip every trailing ``_copyN`` from
                # the source base before re-adding a fresh, non-stacked one.
                copy_base = re.sub(r"(?:_copy\d*)+$", "", base) or base
                new_of = "%s_copy%s" % (copy_base, ext)
                n = 2
                while not _dup_free(new_of):
                    new_of = "%s_copy%d%s" % (copy_base, n, ext)
                    n += 1
            else:
                # Blank source row: fall through to the same fresh-name logic
                # generation uses, so scene + location get a semantic name
                # (and collisions are checked the same way).
                new_of = next_version_name(
                    "", row.get("scene_number", "XX"), rows,
                    location=row.get("location"))[0]
            new_row["output_file"] = new_of
            new_row["version_history"] = "[]"
            new_row["shotlist_ref"] = ""
            new_row["shot_number"] = str(next_shot_number(rows))
            place_in_scene(rows, new_row, after=row)
            new_row["created_at"] = time.strftime("%Y-%m-%d")
            src = None
            fd = frames_dir()
            if of:
                src = os.path.join(fd, of)
                if not os.path.isfile(src):
                    src = find_in_tree(fd, os.path.basename(of))
            if src and os.path.isfile(src):
                os.makedirs(fd, exist_ok=True)
                try:
                    shutil.copy2(src, os.path.join(fd, new_of))
                except OSError:
                    new_row["status"] = "pending"
            else:
                new_row["status"] = "pending"
            rows.insert(idx + 1, new_row)
            write_csv(rows, fieldnames)
        self._json({"ok": True, "row": new_row})

    # === HERO MASS REGENERATION (background job) ===
    def api_mass_regen(self, data):
        """Queue image-to-image edits for every shot tagged with a hero, so
        an updated hero description propagates across the board. Runs in a
        background thread; poll /api/job_status?id=<job_id>."""
        hero_id = (data.get("hero_id") or "").strip()
        if not hero_id:
            raise ApiError("Missing hero_id")
        hero = hero_by_id(load_heroes(), hero_id)
        if hero is None:
            raise ApiError("Unknown hero: " + hero_id, 404)
        with CSV_LOCK:
            rows, _ = read_csv()
            targets = []
            for r in rows:
                if r.get("status") == "archived":
                    continue
                tags = shot_hero_tags(r)
                if hero_id not in tags and (hero.get("name") or "") not in tags:
                    continue
                of = (r.get("output_file") or "").strip()
                if of and frame_exists(of):
                    targets.append(of)
        if not targets:
            raise ApiError("No shots with rendered frames are tagged with "
                           + (hero.get("name") or hero_id), 404)
        require_openai_key()
        prompt = hero_regen_prompt(hero)
        job_id = new_job(
            "mass_regen", len(targets), files=targets,
            meta={"hero_id": hero_id, "prompt": prompt,
                  "title": "Mass regen: %s" % hero.get("name", hero_id)})
        req_ctx = ctx()  # worker keeps writing into THIS project's dirs
        start_job_worker(job_id, req_ctx)
        self._json({"ok": True, "job_id": job_id, "count": len(targets),
                    "hero": hero.get("name", hero_id)})

    # GOTCHA: this staticmethod and everything below it MUST stay indented
    # inside Handler. A past manual edit left a column-0 comment here that
    # made the region look dedented — if a method actually IS dedented, the
    # POST_ROUTES table at the bottom of the file fails at import.
    @staticmethod
    def create_shot_row(data, fieldnames):
        """Build a new CSV row dict with defaults for all fieldnames.
        Callers pass the fieldnames from their own locked read_csv() so this
        never reads the CSV outside CSV_LOCK."""
        row = {f: "" for f in fieldnames}
        row.update(data)
        row.setdefault("status", "pending")
        row.setdefault("generation_method", "generate")
        row.setdefault("created_at", time.strftime("%Y-%m-%d"))
        return row

    # === GENERATE FROM HERO ===
    def api_generate_from_hero(self, data):
        # CONTRACT: body = {hero_id, prompt, quality?}. Creates BOTH a new
        # shots-CSV row (scene_number="ref") AND a stable hero_<id>.png copy
        # in the reference tree recorded as the hero's thumb_file. The
        # client loops for multi-generate.
        hero_id = (data.get("hero_id") or "").strip()
        prompt = (data.get("prompt") or "").strip()
        if not hero_id:
            raise ApiError("Missing hero_id")
        if not prompt:
            raise ApiError("Missing prompt")
        hero = hero_by_id(load_heroes(), hero_id)
        if hero is None:
            raise ApiError("Unknown hero: " + hero_id, 404)
        key = require_openai_key()
        quality = requested_quality(data)
        final_prompt = (HOUSE_STYLE + ". " + prompt) if data.get("apply_style") else prompt
        img_bytes = openai_generate_image(final_prompt, key, quality)
        # Save directly to the reference tree — no storyboard row. This is for
        # generating reference images, not storyboards. The image lands in the
        # hero's reference category and becomes the hero card thumbnail.
        thumb_file = None
        try:
            cat = hero_ref_category(hero)
            hero_slug = _slug(hero.get("name", hero_id)) or _slug(hero_id) or "asset"
            cat_dir = os.path.join(refs_dir(), cat, hero_slug)
            os.makedirs(cat_dir, exist_ok=True)
            # Name by subject: sequential counter + hero-name slug (e.g. 001_ben_motel_divorce.png)
            existing = {os.path.splitext(f)[0] for f in os.listdir(cat_dir) if f.endswith('.png')} if os.path.isdir(cat_dir) else set()
            n = 1
            ref_name = "%03d_%s.png" % (n, hero_slug)
            while os.path.splitext(ref_name)[0] in existing:
                n += 1
                ref_name = "%03d_%s.png" % (n, hero_slug)
            
            out_path = os.path.join(cat_dir, ref_name)
            if os.path.exists(out_path):
                raise ApiError("File already exists: " + ref_name + " — this should not happen. Report this bug.", 409)
            with open(out_path, "wb") as rf:
                rf.write(img_bytes)
            thumb_file = cat + "/" + hero_slug + "/" + ref_name
            with HEROES_LOCK:
                heroes = load_heroes()
                h = hero_by_id(heroes, hero_id)
                if h is not None:
                    h["thumb_file"] = thumb_file
                    h["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    save_heroes(heroes)
        except OSError as e:
            print("Warning: could not save hero thumbnail: %s" % e)
        self._json({"ok": True, "file": thumb_file,
                    "thumb_file": thumb_file})

    # === REFERENCE VARIATIONS ===
    def api_ref_variations(self, data):
        ref_file = (data.get("file") or "").strip()
        prompt = (data.get("prompt") or "").strip()
        quality = data.get("quality", "").strip()
        count = min(9, max(1, int(data.get("count", 1) or 1)))
        if not ref_file:
            raise ApiError("Missing file parameter")
        if not prompt:
            raise ApiError("No prompt — enter one manually")
        require_openai_key()
        q = (quality if quality in quality_levels_for(active_model())
             else active_quality())
        cat = os.path.dirname(ref_file) or "misc"
        base_name = os.path.splitext(os.path.basename(ref_file))[0]
        out_dir = os.path.join(refs_dir(), cat)
        os.makedirs(out_dir, exist_ok=True)
        ts = str(int(time.time()))
        planned = []
        for i in range(count):
            out_name = f"{base_name}_var_{ts}_{i+1}.png"
            rel = (cat + "/" + out_name) if cat not in ("", ".") else out_name
            planned.append(rel)
        # Persist the queue before the first OpenAI call; if the server dies
        # mid-loop, /api/jobs/resume can re-run only the unfinished files.
        job_id = new_job(
            "ref_variations", count, files=planned,
            meta={"prompt": prompt, "quality": q,
                  "title": "Variations: " + ref_file})
        _run_ref_variations_job(job_id)
        job = load_durable_job(job_id)
        saved = [f["file"] for f in (job or {}).get("files", [])
                 if f.get("status") == "done"]
        failed = [f for f in (job or {}).get("files", [])
                  if f.get("status") == "failed"]
        if failed and not saved:
            raise ApiError(failed[0].get("error") or "Variations failed")
        self._json({"ok": True, "files": saved, "category": cat,
                    "count": len(saved), "failed": len(failed),
                    "job_id": job_id})

    # === DURABLE BATCH JOB ENDPOINTS ===
    def api_jobs(self):
        self._json({"jobs": list_durable_jobs()})

    def api_jobs_start(self, data):
        """Create a durable job for a client-driven generate-all batch.
        The frontend still issues the parallel /api/generate calls; each
        call carries batch_id + batch_file so the server can mark that file
        done/failed in this record as it settles."""
        kind = (data.get("kind") or "").strip() or "generate_all"
        if kind != "generate_all":
            raise ApiError("Unsupported batch kind: " + kind)
        raw_files = data.get("files") or []
        if isinstance(raw_files, str):
            raw_files = [raw_files]
        queued = []
        for item in raw_files:
            if isinstance(item, dict):
                f = str(item.get("file") or item.get("output_file") or "").strip()
                if not f and item.get("row_index") is not None:
                    f = "row_index:%s" % item["row_index"]
                queued.append(f)
            else:
                queued.append(str(item or "").strip())
        queued = [f for f in queued if f]
        if not queued:
            raise ApiError("No files queued for batch")
        meta = {
            "title": (data.get("title") or "").strip() or
                     ("Generating %d storyboards" % len(queued)),
            "quality": requested_quality(data),
            "model": requested_model(data),
        }
        job_id = new_job("generate_all", len(queued), files=queued, meta=meta)
        self._json({"ok": True, "job_id": job_id, "count": len(queued)})

    def api_jobs_resume(self, data):
        """Re-queue the pending/failed files of a durable batch through the
        normal generation/edit path, in a background worker."""
        job_id = (data.get("job_id") or "").strip()
        if not job_id:
            raise ApiError("Missing job_id")
        with DURABLE_JOBS_LOCK:
            job = load_durable_job(job_id)
            if job is None:
                raise ApiError("Unknown job: " + job_id, 404)
            queued = 0
            for f in job.get("files", []):
                if f.get("status") in ("pending", "failed"):
                    f["status"] = "pending"
                    f["error"] = ""
                    f["result"] = ""
                    queued += 1
            if not queued:
                raise ApiError("No pending or failed files to resume", 400)
            job["status"] = "running"
            job["finished"] = None
            job["done"] = sum(1 for f in job.get("files", [])
                              if f.get("status") == "done")
            job["fail"] = sum(1 for f in job.get("files", [])
                              if f.get("status") == "failed")
            save_durable_job(job)
            total = job["total"]
            kind = job["kind"]
        # Reset the in-memory mirror (if any) so /api/job_status polls fresh.
        with JOBS_LOCK:
            if job_id in JOBS:
                JOBS[job_id].update(status="running", done=0, errors=[],
                                    files=[], started=time.time(),
                                    total=total, kind=kind)
            else:
                JOBS[job_id] = {"id": job_id, "kind": kind, "total": total,
                                "done": 0, "errors": [], "files": [],
                                "status": "running", "started": time.time()}
        req_ctx = ctx()  # worker keeps writing into THIS project's dirs
        start_job_worker(job_id, req_ctx)
        self._json({"ok": True, "job_id": job_id, "count": queued})

    # === GENERIC PASS-THROUGH ENDPOINTS ===
    # A raw prompt -> image path across three providers, with NO prompt
    # assembly of any kind. Never call build_generation_prompt() or
    # hero_fragments() from here: the contract is that the provider receives
    # exactly the bytes the user typed.
    def api_generic_providers(self):
        providers = []
        for pid, spec in GENERIC_PROVIDERS.items():
            providers.append({
                "id": pid,
                "label": spec["label"],
                "available": bool(get_env_key(spec["key_env"])),
                "models": [{"id": m["id"], "label": m["label"],
                            "modes": list(m["modes"]),
                            "quality_options":
                                generic_quality_options(pid, m["id"]),
                            "aspect_options":
                                generic_aspect_options(pid, m["id"]),
                            "aspect_custom":
                                generic_aspect_custom(pid, m["id"]),
                            "native_batch":
                                generic_native_batch(pid, m["id"]),
                            "max_images": GENERIC_MAX_IMAGES}
                           for m in spec["models"]],
            })
        self._json({"providers": providers,
                    "qualities": list(GENERIC_QUALITIES),
                    "ratios": list(GENERIC_RATIOS),
                    "max_images": GENERIC_MAX_IMAGES})

    def api_generic_list(self):
        with GENERIC_LOCK:
            items = load_generic_index()
        self._json({"items": items})

    def api_generic_upload(self, data):
        """Store a user-supplied source image for edit mode.

        The base64 payload is decoded and then sniffed for real image magic
        bytes — the client's filename and MIME type are never trusted.
        """
        raw = data.get("data") or data.get("data_uri") or ""
        if not isinstance(raw, str) or not raw.strip():
            raise ApiError("Missing image data")
        if raw.startswith("data:"):
            raw = raw.split(",", 1)[-1]
        try:
            img_bytes = base64.b64decode(raw, validate=False)
        except (ValueError, TypeError):
            raise ApiError("Image data is not valid base64")
        if not img_bytes:
            raise ApiError("Image data is empty")
        if len(img_bytes) > GENERIC_MAX_UPLOAD_BYTES:
            raise ApiError("Image too large (max 25 MB decoded)", 413)
        ext = sniff_image_ext(img_bytes)
        if ext is None:
            raise ApiError("Not a valid image — expected PNG, JPEG, WEBP "
                           "or GIF")
        os.makedirs(GENERIC_SOURCES_DIR, exist_ok=True)
        name = "%s.%s" % (uuid.uuid4().hex, ext)
        path = os.path.join(GENERIC_SOURCES_DIR, name)
        with open(path, "wb") as f:
            f.write(img_bytes)
        self._json({"ok": True, "file": path, "name": name,
                    "url": "api/generic/file/" + name,
                    "thumb_url": "api/thumb/generic/" + name,
                    "data_uri": "data:image/%s;base64,%s"
                                % ("jpeg" if ext == "jpg" else ext,
                                   base64.b64encode(img_bytes).decode()),
                    "size_kb": len(img_bytes) // 1024})

    def api_generic_generate(self, data):
        # The prompt is read once and forwarded unchanged: no strip(), no
        # normalization, no suffix. Only the emptiness CHECK is whitespace
        # tolerant, so " " alone is still rejected.
        base_prompt = data.get("prompt")
        if not isinstance(base_prompt, str) or not base_prompt.strip():
            raise ApiError("A prompt is required")
        provider = str(data.get("provider") or "").strip()
        model_id = str(data.get("model") or "").strip()
        # Aspect is a legacy name, a per-model token from
        # /api/generic/providers, or "custom" with explicit dimensions.
        # generic_aspect_args() is the only thing that turns it into args.
        aspect = str(data.get("aspect") or "landscape").strip().lower()
        size_args = generic_aspect_args(provider, model_id, aspect,
                                        data.get("custom"))
        # Recurring additions: two user-supplied strings joined by one space.
        # The base prompt itself is never rewritten - compose_generic_prompt.
        addition = data.get("addition")
        if addition is not None and not isinstance(addition, str):
            raise ApiError("Additions must be text", 400)
        if isinstance(addition, str) and len(addition) > GENERIC_MAX_ADDITION:
            raise ApiError("Additions are limited to %d characters"
                           % GENERIC_MAX_ADDITION, 400)
        position = str(data.get("addition_position") or "append").strip().lower()
        if position not in ("append", "prepend"):
            raise ApiError("Addition position must be append or prepend", 400)
        prompt = compose_generic_prompt(base_prompt, addition, position)
        # Quality and batch size are separate request parameters — they are
        # never expressed as words appended to the prompt.
        quality = generic_parse_quality(data.get("quality"))
        count = generic_parse_count(data.get("count"))
        spec = generic_model_spec(provider, model_id)

        source_file = str(data.get("source_file") or "").strip()
        source_bytes = None
        source_name = ""
        if source_file:
            source_name = os.path.basename(source_file)
            src_path = generic_file_path(source_name)
            if not src_path:
                raise ApiError("Source image not found: " + source_name, 404)
            if "edit" not in spec.get("modes", []):
                raise ApiError(
                    "%s cannot edit images — it is generate-only. Remove the "
                    "source image or pick an edit-capable model."
                    % spec["label"], 400)
            with open(src_path, "rb") as f:
                source_bytes = f.read()
        mode = "edit" if source_bytes is not None else "generate"

        started = time.time()
        # Legacy aspect names go through the untouched generic_size_args()
        # path, so an old caller sees exactly the behaviour it always had.
        batch_args = None if aspect in GENERIC_ASPECTS else size_args
        images, errors = generic_call_provider_batch(
            provider, model_id, prompt, aspect, source_bytes, quality, count,
            size_args=batch_args)
        elapsed = round(time.time() - started, 2)
        if not images:
            raise ApiError("%s returned an empty image" % spec["label"], 502)

        os.makedirs(GENERIC_IMAGES_DIR, exist_ok=True)
        # One gallery entry per image, tied together by a batch id so the UI
        # can tell "four takes of one prompt" from four separate runs.
        batch_id = uuid.uuid4().hex
        created_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        items = []
        for index, img_bytes in enumerate(images):
            while True:
                out_name = "generic_%d_%s.png" % (int(started),
                                                  os.urandom(4).hex())
                out_path = os.path.join(GENERIC_IMAGES_DIR, out_name)
                if not os.path.exists(out_path):
                    break
            with open(out_path, "wb") as f:
                f.write(img_bytes)
            dims = _png_dimensions(img_bytes) or (0, 0)
            entry = {
                "file": out_name,
                "url": "api/generic/file/" + out_name,
                "thumb_url": "api/thumb/generic/" + out_name,
                "prompt": prompt,      # exactly what the provider received
                "base_prompt": base_prompt,
                "addition": addition or "",
                "addition_position": position,
                "aspect": aspect,
                "aspect_args": size_args,
                "provider": provider,
                "model": model_id,
                "mode": mode,
                "source_file": source_name,
                "created_at": created_at,
                "width": dims[0],
                "height": dims[1],
                "elapsed": elapsed,
                "quality": quality,
                "batch_id": batch_id,
                "batch_index": index,
                "batch_count": len(images),
            }
            append_generic_index(entry)
            items.append({"file": out_name, "url": entry["url"],
                          "thumb_url": entry["thumb_url"],
                          "width": dims[0], "height": dims[1],
                          "elapsed": elapsed, "batch_index": index})
        self._json({"ok": True, "count": len(images), "quality": quality,
                    "batch_id": batch_id, "items": items, "errors": errors,
                    "elapsed": elapsed,
                    # Legacy single-image fields, kept for the first image.
                    "file": items[0]["file"], "url": items[0]["url"],
                    "thumb_url": items[0]["thumb_url"],
                    "provider": provider, "model": model_id, "mode": mode,
                    "prompt": prompt,
                    "final_prompt": prompt,
                    "base_prompt": base_prompt,
                    "addition": addition or "",
                    "addition_position": position,
                    "aspect": aspect,
                    "aspect_args": size_args,
                    "size_kb": len(images[0]) // 1024})

    def api_generic_prompt_state(self, data=None):
        """GET returns the saved addition + templates; POST updates them."""
        if data is None:
            with GENERIC_LOCK:
                state = load_generic_prompts()
            self._json(state)
            return
        with GENERIC_LOCK:
            state = load_generic_prompts()
            if "addition" in data:
                addition = data.get("addition")
                if not isinstance(addition, str):
                    raise ApiError("Additions must be text", 400)
                if len(addition) > GENERIC_MAX_ADDITION:
                    raise ApiError("Additions are limited to %d characters"
                                   % GENERIC_MAX_ADDITION, 400)
                state["addition"] = addition
            if "position" in data:
                position = str(data.get("position") or "").strip().lower()
                if position not in ("append", "prepend"):
                    raise ApiError("Position must be append or prepend", 400)
                state["position"] = position
            save_generic_prompts(state)
        self._json(state)

    def api_generic_templates(self, data):
        """Save the current fragment as a named template."""
        name = str(data.get("name") or "").strip()
        text = data.get("text")
        if not name:
            raise ApiError("A template name is required", 400)
        if len(name) > GENERIC_MAX_TEMPLATE_NAME:
            raise ApiError("Template names are limited to %d characters"
                           % GENERIC_MAX_TEMPLATE_NAME, 400)
        if not isinstance(text, str) or not text:
            raise ApiError("Template text is required", 400)
        if len(text) > GENERIC_MAX_ADDITION:
            raise ApiError("Template text is limited to %d characters"
                           % GENERIC_MAX_ADDITION, 400)
        with GENERIC_LOCK:
            state = load_generic_prompts()
            if len(state["templates"]) >= GENERIC_MAX_TEMPLATES:
                raise ApiError("Too many templates (max %d) - delete one first"
                               % GENERIC_MAX_TEMPLATES, 400)
            template = {"id": uuid.uuid4().hex[:12], "name": name,
                        "text": text,
                        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
            state["templates"].append(template)
            save_generic_prompts(state)
        self._json({"ok": True, "template": template,
                    "templates": state["templates"]})

    def api_generic_template_delete(self, data):
        template_id = str(data.get("id") or "").strip()
        with GENERIC_LOCK:
            state = load_generic_prompts()
            kept = [t for t in state["templates"]
                    if t.get("id") != template_id]
            if len(kept) == len(state["templates"]):
                raise ApiError("No such template", 404)
            state["templates"] = kept
            save_generic_prompts(state)
        self._json({"ok": True, "templates": state["templates"]})

    def api_generic_template_update(self, data):
        template_id = str(data.get("id") or "").strip()
        with GENERIC_LOCK:
            state = load_generic_prompts()
            template = None
            for candidate in state["templates"]:
                if candidate.get("id") == template_id:
                    template = candidate
                    break
            if template is None:
                raise ApiError("No such template", 404)
            if "name" in data:
                name = str(data.get("name") or "").strip()
                if not name or len(name) > GENERIC_MAX_TEMPLATE_NAME:
                    raise ApiError("Template name must be 1..%d characters"
                                   % GENERIC_MAX_TEMPLATE_NAME, 400)
                template["name"] = name
            if "text" in data:
                text = data.get("text")
                if (not isinstance(text, str) or not text
                        or len(text) > GENERIC_MAX_ADDITION):
                    raise ApiError("Template text must be 1..%d characters"
                                   % GENERIC_MAX_ADDITION, 400)
                template["text"] = text
            save_generic_prompts(state)
        self._json({"ok": True, "template": template,
                    "templates": state["templates"]})

    def api_generic_prompt_fill(self, data):
        """Draft a fragment with the text model; saves nothing."""
        instruction = data.get("instruction")
        if not isinstance(instruction, str) or not instruction.strip():
            raise ApiError("Describe the addition you want", 400)
        if len(instruction) > 1000:
            raise ApiError("Instruction is limited to 1000 characters", 400)
        self._json({"ok": True, "text": generic_prompt_fill(instruction)})

    def api_generic_delete(self, data):
        """Delete a generic image and its index entry.

        This is the ONE place in the app that unlinks an image, and it is
        confined to the Generic tree: shots/references are still never
        deleted (archive/bin are moves). Generic images have no CSV row,
        no version history and no shot to orphan, so a real delete is the
        honest behaviour for a scratch pad.
        """
        name = generic_safe_name(os.path.basename(
            str(data.get("file") or "").strip()))
        removed = False
        for base in (GENERIC_IMAGES_DIR, GENERIC_SOURCES_DIR):
            p = os.path.join(base, name)
            if os.path.isfile(p):
                try:
                    os.remove(p)
                    removed = True
                except OSError as e:
                    raise ApiError("Could not delete %s: %s" % (name, e), 500)
        with GENERIC_LOCK:
            items = load_generic_index()
            kept = [i for i in items
                    if str(i.get("file") or "") != name]
            if len(kept) != len(items):
                save_generic_index(kept)
                removed = True
        if not removed:
            raise ApiError("Image not found: " + name, 404)
        self._json({"ok": True, "file": name})

    # === SHOTLIST ENDPOINTS (24-column VFX breakdown) ===
    def api_shotlist_create(self, data):
        with SHOTLIST_LOCK:
            rows = read_shotlist()
            row = {c: "" for c in SHOTLIST_COLUMNS}
            for c in SHOTLIST_COLUMNS:
                if c in data:
                    row[c] = coerce_shotlist_value(c, data[c])
            if not row["Order"]:
                row["Order"] = "%g" % next_shotlist_order(rows)
            if not row["Shot Count"]:
                row["Shot Count"] = "1"
            rows.append(row)
            sort_shotlist(rows)
            write_shotlist(rows)
        self._json({"ok": True, "row": row})

    def api_shotlist_update(self, data):
        """Update one cell. Rows are addressed by row_index into the
        Order-sorted list (the same order GET /api/shotlist returns); the
        row's Order value is sent along as a staleness check. Duplicate
        Order values can no longer hit the wrong row the way the old
        first-float-match did."""
        field = data.get("field")
        if field not in SHOTLIST_COLUMNS:
            raise ApiError("Unknown shotlist column: %r" % field)
        value = coerce_shotlist_value(field, data.get("value"))
        idx = data.get("row_index")
        order = str(data.get("Order") if data.get("Order") is not None
                    else "").strip()
        with SHOTLIST_LOCK:
            rows = read_shotlist()
            sort_shotlist(rows)
            target = None
            if isinstance(idx, int) and not isinstance(idx, bool):
                if idx < 0 or idx >= len(rows):
                    raise ApiError("Shotlist row index out of range", 404)
                target = rows[idx]
                if order and (target.get("Order") or "").strip() != order:
                    raise ApiError("Shotlist changed on disk — refresh and "
                                   "retry", 409)
            elif order:
                # legacy fallback: exact Order string match, unique only
                matches = [r for r in rows
                           if (r.get("Order") or "").strip() == order]
                if len(matches) > 1:
                    raise ApiError("Multiple rows share Order %s — update "
                                   "by row_index" % order, 409)
                target = matches[0] if matches else None
            else:
                raise ApiError("Missing row_index")
            if target is None:
                raise ApiError("Shotlist row not found", 404)
            target[field] = value
            sort_shotlist(rows)
            write_shotlist(rows)
        self._json({"ok": True, "row": target})

    def api_shotlist_delete(self, data):
        """Delete one row, addressed by row_index into the Order-sorted
        list (the same scheme as /api/shotlist_update); the row's Order
        value may ride along as a staleness check."""
        idx = data.get("row_index")
        if not isinstance(idx, int) or isinstance(idx, bool):
            raise ApiError("Missing row_index")
        order = str(data.get("Order") if data.get("Order") is not None
                    else "").strip()
        with SHOTLIST_LOCK:
            rows = read_shotlist()
            sort_shotlist(rows)
            if idx < 0 or idx >= len(rows):
                raise ApiError("Shotlist row index out of range", 404)
            if order and (rows[idx].get("Order") or "").strip() != order:
                raise ApiError("Shotlist changed on disk — refresh and "
                               "retry", 409)
            rows.pop(idx)
            write_shotlist(rows)
        self._json({"ok": True})

    def api_shotlist_delete_bulk(self, data):
        """Delete several rows at once, addressed by row_index into the
        Order-sorted list (the same scheme as /api/shotlist_delete).
        Indices are removed highest-first so earlier pops don't shift
        the remaining targets."""
        idxs = data.get("row_indices")
        if not isinstance(idxs, list) or not idxs:
            raise ApiError("Missing row_indices")
        for i in idxs:
            if not isinstance(i, int) or isinstance(i, bool):
                raise ApiError("row_indices must be integers")
        with SHOTLIST_LOCK:
            rows = read_shotlist()
            sort_shotlist(rows)
            uniq = sorted(set(idxs), reverse=True)
            if uniq[-1] < 0 or uniq[0] >= len(rows):
                raise ApiError("Shotlist row index out of range", 404)
            for i in uniq:
                rows.pop(i)
            write_shotlist(rows)
        self._json({"ok": True, "deleted": len(uniq)})

    def api_shotlist_sync(self, data):
        """Create a shotlist row for every Shots-tab shot that doesn't have
        one yet (matched on Setup == output_file)."""
        with CSV_LOCK:
            shots, _ = read_csv()
        created, refmap = 0, {}
        with SHOTLIST_LOCK:
            rows = read_shotlist()
            setups = {(r.get("Setup") or "").strip() for r in rows}
            order = next_shotlist_order(rows)
            for s in shots:
                if s.get("status") == "archived":
                    continue
                of = (s.get("output_file") or "").strip()
                if not of or of in setups:
                    continue
                rows.append(shot_to_shotlist_row(s, order))
                setups.add(of)
                refmap[of] = "%g" % order
                order += 1
                created += 1
            if created:
                sort_shotlist(rows)
                write_shotlist(rows)
        # Back-link the shots to their shotlist rows (separate lock scope —
        # never hold CSV_LOCK and SHOTLIST_LOCK at once).
        if refmap:
            with CSV_LOCK:
                rows2, fn2 = read_csv()
                changed = False
                for r in rows2:
                    of = (r.get("output_file") or "").strip()
                    if of in refmap and r.get("shotlist_ref") != refmap[of]:
                        r["shotlist_ref"] = refmap[of]
                        changed = True
                if changed:
                    write_csv(rows2, fn2)
        self._json({"ok": True, "created": created, "updated": 0})

    def api_shotlist_export(self, data):
        """POST /api/shotlist_export  {"orders": [...], "format": "csv"|"zip"}

        Export the whole shotlist, or just the rows whose Order values were
        given. Empty/missing orders - or a list none of whose values match the
        current shotlist - export every row (the whole-shotlist behaviour).
        Unknown Order values are ignored, never an error. 'csv' appends
        Still/Thumb columns to the 25 SHOTLIST_COLUMNS; 'zip' bundles that CSV
        plus the full-res stills under stills/. Missing/unreadable image files
        are skipped and their count is surfaced in X-Stills-Skipped.
        """
        fmt = str(data.get("format") or "csv").strip().lower()
        if fmt not in ("csv", "zip"):
            raise ApiError("format must be 'csv' or 'zip'")
        raw = data.get("orders")
        if raw is None:
            wanted = set()
        elif isinstance(raw, list):
            wanted = {str(o).strip() for o in raw if str(o or "").strip()}
        else:
            raise ApiError("orders must be a list")
        with SHOTLIST_LOCK:
            sl_rows = read_shotlist()
        sort_shotlist(sl_rows)
        if wanted:
            chosen = [r for r in sl_rows
                      if (r.get("Order") or "").strip() in wanted]
            if not chosen:
                chosen = list(sl_rows)   # nothing matched -> whole shotlist
        else:
            chosen = list(sl_rows)
        with CSV_LOCK:
            shots, _ = read_csv()
        fields = SHOTLIST_COLUMNS + ["Still", "Thumb"]
        out_rows, stills, seen = [], [], set()
        for r in chosen:
            rel = shotlist_row_still_rel(r, shots)
            row = {c: r.get(c, "") for c in SHOTLIST_COLUMNS}
            row["Still"] = rel
            row["Thumb"] = shotlist_still_url(rel)
            out_rows.append(row)
            if rel:
                base = os.path.basename(rel)
                if base and base not in seen:
                    seen.add(base)
                    stills.append((base, rel))
        body = csv_bytes(out_rows, fields)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        pname = _slug(active_project().get("name", "project")) or "project"
        what = "shotlist_selected"
        if fmt == "csv":
            self._download(body, "text/csv",
                           "%s_%s_%s.csv" % (pname, what, stamp))
            return
        skipped = 0
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("shotlist.csv", body)
            for base, rel in stills:
                fp = safe_path(frames_dir(), rel)
                if not fp:
                    fp = find_in_tree(frames_dir(), base)
                try:
                    if not fp:
                        raise OSError("still not found")
                    with open(fp, "rb") as f:
                        zf.writestr("stills/" + base, f.read())
                except OSError:
                    skipped += 1
        self._download(buf.getvalue(), "application/zip",
                       "%s_%s_%s.zip" % (pname, what, stamp),
                       extra_headers={
                           "X-Stills-Included": str(len(stills) - skipped),
                           "X-Stills-Skipped": str(skipped)})

    def api_shotlist_import(self, data):
        """Import CSV text into the shotlist. The CSV rides in the JSON
        body as {"csv": "..."} (the CSRF guard requires application/json).
        ?mode=replace clears the shotlist first; ?mode=merge (default)
        upserts by Order — matching rows are updated column-by-column,
        unmatched rows are appended. Unknown CSV columns are ignored."""
        text = data.get("csv")
        if not isinstance(text, str) or not text.strip():
            raise ApiError("Missing csv text")
        mode = (self.post_query.get("mode") or [data.get("mode") or "merge"])[0]
        mode = (mode or "merge").strip().lower()
        if mode not in ("merge", "replace"):
            raise ApiError("mode must be 'merge' or 'replace'")

        reader = csv.DictReader(io.StringIO(text))
        header = [h.strip() for h in (reader.fieldnames or []) if h]
        known = [h for h in header if h in SHOTLIST_COLUMNS]
        if not known:
            raise ApiError("CSV has no recognized shotlist columns — "
                           "expected headers like: "
                           + ", ".join(SHOTLIST_COLUMNS[:6]) + ", ...")

        def order_key(v):
            v = str(v or "").strip()
            try:
                return "%g" % float(v)
            except ValueError:
                return v

        imported = []
        for n, raw in enumerate(reader, start=2):  # 1 = header line
            raw.pop(None, None)
            row = {c: "" for c in SHOTLIST_COLUMNS}
            for h in known:
                try:
                    row[h] = coerce_shotlist_value(h, raw.get(h))
                except ApiError as e:
                    raise ApiError("CSV line %d: %s" % (n, e))
            if any(row.values()):
                imported.append(row)
        if not imported:
            raise ApiError("CSV contained no data rows")

        created = updated = 0
        with SHOTLIST_LOCK:
            rows = [] if mode == "replace" else read_shotlist()
            by_order = {}
            for r in rows:
                k = order_key(r.get("Order"))
                if k and k not in by_order:
                    by_order[k] = r
            next_order = next_shotlist_order(rows)
            for row in imported:
                k = order_key(row.get("Order"))
                target = by_order.get(k) if k else None
                if target is not None:
                    for h in known:
                        target[h] = row[h]
                    updated += 1
                else:
                    if not row["Order"]:
                        row["Order"] = "%g" % next_order
                        next_order += 1
                    if not row["Shot Count"]:
                        row["Shot Count"] = "1"
                    rows.append(row)
                    if k or row["Order"]:
                        by_order.setdefault(order_key(row["Order"]), row)
                    created += 1
            sort_shotlist(rows)
            write_shotlist(rows)
        self._json({"ok": True, "mode": mode, "created": created,
                    "updated": updated, "total": len(rows)})

    # === SCREENPLAY ENDPOINTS ===
    @staticmethod
    def _screenplay_upload(data):
        filename = os.path.basename(str(data.get("filename") or "").strip())
        content = data.get("content")
        if not filename:
            raise ApiError("Missing filename")
        if data.get("binary"):
            # .fadein and .pdf arrive base64-encoded; the text formats do not.
            try:
                content = base64.b64decode(str(content or ""), validate=True)
            except Exception:
                raise ApiError("Could not read the uploaded file")
            if not content:
                raise ApiError("The file is empty")
            return filename, content
        if not isinstance(content, str) or not content.strip():
            raise ApiError("The file is empty")
        return filename, content

    def api_screenplay_preview(self, data):
        """Parse an uploaded draft and report what importing it would change."""
        filename, content = self._screenplay_upload(data)
        with CSV_LOCK:
            shots, _ = read_csv()
        with SHOTLIST_LOCK:
            shotlist = read_shotlist()
        result = screenplay_preview(filename, content, shots, shotlist)
        self._json(result)
        return result

    def api_screenplay_import(self, data):
        """Make an uploaded draft the project's screenplay. With refresh
        (default on), existing storyboards and shotlist rows take the new
        scene text; images, prompts and versions are never touched.
        Locks are taken one after another, never nested."""
        filename, content = self._screenplay_upload(data)
        scenes = parse_screenplay_file(filename, content)
        with SCREENPLAY_LOCK:
            previous = save_screenplay_draft(filename, content, scenes)
            new = screenplay_scene_map()
        counts = {"text": 0, "location": 0, "location_kept": 0}
        shotlist_rows = 0
        refresh = data.get("refresh", True) is not False
        numbered = (all(s["number_source"] in ("script", "derived") for s in scenes)
                    and len({s["number"] for s in scenes}) == len(scenes))
        # Refresh off means "leave the board alone": no archiving unless asked.
        archive_cut = numbered and data.get("archive_cut", refresh) is not False
        archived = restored = 0
        draft_name = (load_screenplay() or {}).get("draft") or filename
        with CSV_LOCK:
            rows, fieldnames = read_csv()
            if refresh:
                counts = refresh_shots_from_screenplay(rows, new, previous)
            if archive_cut:
                to_archive, to_restore = cut_scene_changes(rows, previous, new)
                for r in to_archive:
                    r["status"] = "archived"
                    r["archived_by"] = "draft:" + draft_name
                for r in to_restore:
                    r["status"] = "generated" if frame_exists(r.get("output_file")) else "pending"
                    r["archived_by"] = ""
                archived, restored = len(to_archive), len(to_restore)
            if counts["text"] or counts["location"] or archived or restored:
                write_csv(rows, fieldnames)
        if refresh:
            with SHOTLIST_LOCK:
                sl_rows = read_shotlist()
                shotlist_rows = refresh_shotlist_from_screenplay(sl_rows, new)
                if shotlist_rows:
                    write_shotlist(sl_rows)
        # New locations/characters join the reference categories (additive).
        try:
            cats = known_categories()
            if cats:
                locs, vehicles = canon_location_names()
                extra = (["locations/" + l for l in locs[:60]] +
                         ["vehicles/" + v for v in vehicles[:20]] +
                         ["characters/" + c for c in canon_character_names()[:40]])
                if any(c not in cats for c in extra):
                    save_categories(cats + extra)
        except OSError as e:
            print("Warning: could not update reference categories: %s" % e)
        sp = load_screenplay()
        result = {"ok": True, "draft": sp.get("draft"), "scene_count": len(sp["scenes"]),
                  "shots": counts, "shotlist_rows": shotlist_rows,
                  "cut_archived": archived, "cut_restored": restored,
                  "cut_archive_skipped": None if numbered else
                  "draft has scenes without script numbers — nothing archived"}
        self._json(result)
        return result

    def api_screenplay_setups(self, data):
        """Suggest camera setups for one scene. Writes nothing."""
        with CSV_LOCK:
            rows, _ = read_csv()
        result = suggest_setups(data.get("scene"), rows)
        self._json(result)
        return result

    def api_screenplay_setups_create(self, data):
        """Add chosen setups to the board as storyboards, after the scene's
        last existing storyboard. Never renders: images are generated only
        when the user asks."""
        scene = setup_scene(data.get("scene"))
        setups = data.get("setups")
        if not isinstance(setups, list) or not setups:
            raise ApiError("Pick at least one setup", 400)
        if len(setups) > SETUP_MAX:
            raise ApiError("At most %d setups at a time" % SETUP_MAX, 400)
        status = data.get("status") or "pending"
        if status != "pending":
            raise ApiError("New setups are always pending", 400)
        prefix = active_project().get("file_prefix") or "shot"
        heroes_by_id = {h.get("id"): h for h in load_heroes() if not h.get("archived")}
        created = []
        with CSV_LOCK:
            rows, fieldnames = read_csv()
            after = ""
            for r in rows:
                if (r.get("scene_number") or "").strip().upper() == scene["number"]:
                    after = (r.get("output_file") or "").strip() or after
            for item in setups:
                if not isinstance(item, dict):
                    raise ApiError("Each setup must be an object", 400)
                instructions = str(item.get("instructions") or "").strip()
                if not instructions:
                    raise ApiError("Each setup needs instructions", 400)
                chars = [string_capwords(character_cue_name(str(c)))
                         for c in item.get("characters") or [] if str(c).strip()]
                hero_ids = [h.get("id") if isinstance(h, dict) else h
                            for h in item.get("heroes") or []]
                tags = [heroes_by_id[h]["name"] for h in hero_ids if h in heroes_by_id]
                row, pos = build_new_shot_row(rows, fieldnames, {
                    "scene_number": scene["number"],
                    "verbatim_instructions": instructions,
                    "lens": str(item.get("lens") or "").strip(),
                    "characters": ", ".join(chars),
                    "hero_tags": ", ".join(tags),
                    "status": status,
                    "output_file": "%s_sc_%s_v1.png" % (prefix, _slug(scene["number"]) or "x"),
                    "after_file": after,
                })
                rows.insert(pos, row)
                after = row["output_file"]
                created.append(row)
            write_csv(rows, fieldnames)
        result = {"ok": True, "created": [r["output_file"] for r in created]}
        self._json(result)
        return result

    # === PRESENTATION ENDPOINTS ===
    def _presentation_response(self, data, action):
        result = mutate_presentation(data, action)
        self._json(result)
        return result

    def api_presentations(self, data):
        return self._presentation_response(data, "create")

    def api_presentations_rename(self, data):
        return self._presentation_response(data, "rename")

    def api_presentations_delete(self, data):
        return self._presentation_response(data, "delete")

    def api_presentations_add(self, data):
        return self._presentation_response(data, "add")

    def api_presentations_remove(self, data):
        return self._presentation_response(data, "remove")

    def api_presentations_reorder(self, data):
        return self._presentation_response(data, "reorder")

    def api_presentations_caption(self, data):
        return self._presentation_response(data, "caption")

    def api_presentations_export(self, data):
        presentation_id = presentation_text(data.get("id"), "Presentation id is required")
        with PRESENTATIONS_LOCK:
            store = load_presentations()
            presentation = next((p for p in store["presentations"]
                                 if p.get("id") == presentation_id), None)
        if presentation is None:
            raise ApiError("Presentation not found", 404)
        filename, skipped = build_presentation_pdf(presentation)
        result = {"pdf": "exports/" + filename,
                  "url": "api/presentation_pdf/" + filename,
                  "skipped": skipped}
        self._json(result)
        return result

    # === HERO ASSET ENDPOINTS ===
    HERO_FIELDS = ("name", "type", "category", "description", "breakdown",
                   "colors", "notes", "ref_image", "thumb_file")

    def api_hero_create(self, data):
        name = (data.get("name") or "").strip()
        if not name:
            raise ApiError("Missing name")
        with HEROES_LOCK:
            heroes = load_heroes()
            top = 0
            for h in heroes:
                m = re.match(r"hero_(\d+)$", h.get("id") or "")
                if m:
                    top = max(top, int(m.group(1)))
            hero = {"id": "hero_%d" % (top + 1), "archived": False,
                    "updated": time.strftime("%Y-%m-%dT%H:%M:%S")}
            for f in self.HERO_FIELDS:
                hero[f] = str(data.get(f, "") or "").strip()
            hero["name"] = name
            if not hero["type"]:
                hero["type"] = "prop"
            heroes.append(hero)
            save_heroes(heroes)
        self._json({"ok": True, "hero": hero})

    def api_hero_update(self, data):
        hero_id = (data.get("id") or "").strip()
        field = data.get("field")
        if field != "archived" and field not in self.HERO_FIELDS:
            raise ApiError("Unknown hero field: %r" % field)
        with HEROES_LOCK:
            heroes = load_heroes()
            hero = hero_by_id(heroes, hero_id)
            if hero is None:
                raise ApiError("Unknown hero: " + hero_id, 404)
            if field == "archived":
                hero["archived"] = bool(data.get("value"))
            else:
                hero[field] = str(data.get("value", "") or "").strip()
            hero["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            save_heroes(heroes)
        self._json({"ok": True, "hero": hero})

    def api_hero_delete(self, data):
        """Archive, never delete — the hero stays in hero_assets.json and
        can be restored by flipping archived back off."""
        hero_id = (data.get("id") or "").strip()
        with HEROES_LOCK:
            heroes = load_heroes()
            hero = hero_by_id(heroes, hero_id)
            if hero is None:
                raise ApiError("Unknown hero: " + hero_id, 404)
            hero["archived"] = not data.get("restore", False)
            hero["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            save_heroes(heroes)
        self._json({"ok": True, "hero": hero})

    # === PROJECT ENDPOINTS ===
    def api_project_create(self, data):
        name = _slug((data.get("name") or "").strip().lower()
                     .replace(" ", "-"))
        if not name:
            raise ApiError("Project name must contain letters or digits")
        if os.path.isfile(settings_path(name)):
            raise ApiError("Project already exists: " + name, 409)
        save_settings(default_settings(name))
        load_project(name)
        check_board()
        self._json({"ok": True, "name": name, "projects": list_projects()})

    def api_project_switch(self, data):
        name = (data.get("name") or "").strip()
        if not name:
            raise ApiError("Missing name")
        settings = load_project(name)
        check_board()
        self._json({"ok": True, "name": name,
                    "settings": {k: settings.get(k, "") for k in
                                 PROJECT_SETTING_KEYS}})

    def api_project_update(self, data):
        """Persist one project setting (quality / model / file_prefix) —
        backs the toolbar selectors. canon_dir is deliberately NOT writable
        here: it points the server at arbitrary directories to read, so it
        can only be set via the --canon-dir CLI flag."""
        field = data.get("field")
        value = str(data.get("value", "") or "").strip()
        if field not in ("quality", "model", "file_prefix", "look",
                         "aspect_ratio", "prompt_system"):
            raise ApiError("Unknown project setting: %r" % field)
        if field == "look" and len(value) > 600:
            raise ApiError("Keep the look under 600 characters")
        if field == "aspect_ratio" and value and not re.fullmatch(
                r"\d+(\.\d+)?:\d+(\.\d+)?", value):
            raise ApiError("Aspect ratio looks like 2.39:1 or 16:9")
        if field == "quality":
            _qm = PROJECT.get("model") or DEFAULT_MODEL
            _allowed = quality_levels_for(_qm)
            if value not in _allowed:
                raise ApiError("Quality for %s must be one of: %s"
                               % (_qm, ", ".join(_allowed)))
        if field == "model" and value not in IMAGE_MODELS:
            raise ApiError("Unknown model: " + value)
        if field == "prompt_system" and value not in ("v1", "v2"):
            raise ApiError("Prompt system must be v1 or v2")
        with PROJECT_LOCK:
            if not PROJECT.get("name"):
                raise ApiError("No project loaded — restart or switch to a "
                               "project first", 500)
            PROJECT[field] = value
            name = PROJECT["name"]
            settings = dict(PROJECT)
        # Persist based on the on-disk settings plus the single changed field,
        # not the live PROJECT dict: PROJECT carries session-scoped CLI path
        # overrides (--csv-path etc.) that must never be baked into
        # project.json (they are re-applied from CLI_OVERRIDES on every load).
        try:
            with open(settings_path(name), encoding="utf-8") as f:
                persisted = json.load(f)
        except (OSError, json.JSONDecodeError):
            persisted = {}
        persisted["name"] = name
        persisted[field] = value
        save_settings(persisted)
        self._json({"ok": True,
                    "settings": {k: settings.get(k, "") for k in
                                 PROJECT_SETTING_KEYS}})


Handler.POST_ROUTES = {
    "/api/screenplay/preview": Handler.api_screenplay_preview,
    "/api/screenplay/import": Handler.api_screenplay_import,
    "/api/screenplay/setups": Handler.api_screenplay_setups,
    "/api/screenplay/setups/create": Handler.api_screenplay_setups_create,
    "/api/presentations": Handler.api_presentations,
    "/api/presentations/rename": Handler.api_presentations_rename,
    "/api/presentations/delete": Handler.api_presentations_delete,
    "/api/presentations/add": Handler.api_presentations_add,
    "/api/presentations/remove": Handler.api_presentations_remove,
    "/api/presentations/reorder": Handler.api_presentations_reorder,
    "/api/presentations/caption": Handler.api_presentations_caption,
    "/api/presentations/export": Handler.api_presentations_export,
    "/api/jobs/start": Handler.api_jobs_start,
    "/api/jobs/resume": Handler.api_jobs_resume,
    "/api/reorder_scene": Handler.api_reorder_scene,
    "/api/create": Handler.api_create,
    "/api/update": Handler.api_update,
    "/api/edit_text": Handler.api_edit_text,
    "/api/archive": Handler.api_archive,
    "/api/unarchive": Handler.api_unarchive,
    "/api/generate": Handler.api_generate,
    "/api/edit": Handler.api_edit,
    "/api/swap_version": Handler.api_swap_version,
    "/api/generate_ref": Handler.api_generate_ref,
    "/api/ref_delete": Handler.api_ref_delete,
    "/api/ref_archive": Handler.api_ref_archive,
    "/api/ref_bin": Handler.api_ref_bin,
    "/api/ref_restore": Handler.api_ref_restore,
    "/api/ref_move": Handler.api_ref_move,
    "/api/ref_edit": Handler.api_ref_edit,
    "/api/ref_variations": Handler.api_ref_variations,
    "/api/describe_ref": Handler.api_describe_ref,
    "/api/category_add": Handler.api_category_add,
    "/api/duplicate": Handler.api_duplicate,
    "/api/mass_regen": Handler.api_mass_regen,
    "/api/generate_from_hero": Handler.api_generate_from_hero,
    "/api/shotlist_create": Handler.api_shotlist_create,
    "/api/shotlist_update": Handler.api_shotlist_update,
    "/api/shotlist_delete": Handler.api_shotlist_delete,
    "/api/shotlist_delete_bulk": Handler.api_shotlist_delete_bulk,
    "/api/shotlist_sync": Handler.api_shotlist_sync,
    "/api/shotlist_import": Handler.api_shotlist_import,
    "/api/shotlist_export": Handler.api_shotlist_export,
    "/api/hero_create": Handler.api_hero_create,
    "/api/hero_update": Handler.api_hero_update,
    "/api/hero_delete": Handler.api_hero_delete,
    "/api/generic/upload": Handler.api_generic_upload,
    "/api/generic/generate": Handler.api_generic_generate,
    "/api/generic/delete": Handler.api_generic_delete,
    "/api/generic/prompt-state": Handler.api_generic_prompt_state,
    "/api/generic/templates": Handler.api_generic_templates,
    "/api/generic/templates/delete": Handler.api_generic_template_delete,
    "/api/generic/templates/update": Handler.api_generic_template_update,
    "/api/generic/prompt-fill": Handler.api_generic_prompt_fill,
    "/api/project_create": Handler.api_project_create,
    "/api/project_switch": Handler.api_project_switch,
    "/api/project_update": Handler.api_project_update,
}


# -- Main ------------------------------------------------------------------
def main():
    global CLI_BOUND_PROJECT
    parse_args()
    _load_scene_text()
    ensure_default_project()
    CLI_BOUND_PROJECT = CLI_PROJECT or load_active_name()
    try:
        load_project(CLI_BOUND_PROJECT)
        check_board()
    except ApiError as e:
        print("Warning: %s — using legacy default paths" % e)
    start_backup_thread()
    global SERVER_STARTED_AT
    SERVER_STARTED_AT = time.time()
    interrupted = find_interrupted_jobs()
    if interrupted:
        print("   Interrupted batches detected (use the progress dock to resume):")
        for j in interrupted:
            print("     - %s  (%s)" % (j.get("id"), j.get("kind")))
    print("Shot Dash v2")
    print("   Project:  %s" % PROJECT.get("name", "?"))
    print("   CSV:      %s%s" % (CSV_PATH, "" if os.path.exists(CSV_PATH) else "  (missing — starting empty)"))
    print("   Frames:   %s" % FRAMES_DIR)
    print("   Refs:     %s" % REFS_DIR)
    if not get_openai_key():
        print("   WARNING:  no OpenAI key found — generate/edit will fail")
    if BIND_HOST != "127.0.0.1":
        # SECURITY WARNING: --public binds 0.0.0.0, exposing this server to
        # every host that can reach this machine on PORT. There is NO
        # authentication, authorization, or rate limiting anywhere in the
        # request pipeline — anyone who reaches the port can read/edit shots,
        # trigger paid OpenAI generations, and browse the frames/refs trees.
        # This is an intentional, unmitigated exposure: only use --public on a
        # trusted, firewalled network (never the open internet), and put an
        # authenticating reverse proxy in front if you need real exposure.
        print("   PUBLIC:   listening on %s — reachable from the network" % BIND_HOST)
    print("   -> http://localhost:%d" % PORT)
    print("   Ctrl+C to stop\n")
    server = ThreadingHTTPServer((BIND_HOST, PORT), Handler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.server_close()


if __name__ == "__main__":
    main()
