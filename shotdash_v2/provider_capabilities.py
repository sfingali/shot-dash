"""Declared provider capabilities + pre-dispatch validation (spec 3.9, 10).

Three operations stay distinct::

    text_only             prompt -> image, no reference images
    source_frame_edit     one source frame + instruction -> image
    reference_conditioned N ordered reference images + prompt -> image

Nothing here is invented. ``DECLARED`` mirrors the live registries in
``shot_dash.py`` (``IMAGE_MODELS``, ``QUALITY_LEVELS_BY_MODEL``) and the
OpenAI image-model size rules verified in this repo's
``references/openai-image-models.md``; ``test_v2_declared_capabilities_match_registry``
fails if they drift apart. An unknown model id yields ``verified=False`` and
cannot be dispatched until someone declares its capability deliberately.

Spec 3.9: no seed, reference support, output size, price or provider parameter
is invented — an unsupported setting fails validation BEFORE dispatch.
"""

from __future__ import annotations

TEXT_ONLY = "text_only"
SOURCE_FRAME_EDIT = "source_frame_edit"
REFERENCE_CONDITIONED = "reference_conditioned"

OPERATIONS = (TEXT_ONLY, SOURCE_FRAME_EDIT, REFERENCE_CONDITIONED)

# OpenAI family size rules (divisible by 16, ratio within 1:3..3:1, edge <=3840).
_OPENAI_DIVISOR = 16
_OPENAI_MAX_EDGE = 3840
_OPENAI_RATIO_LIMIT = 3.0


class CapabilityError(ValueError):
    """Raised before dispatch when the declared capability cannot honour a request."""


# ratio -> declared output size, per model. These are the app's own per-model
# defaults; a ratio with no declared size is mapped to ``None`` and MUST NOT be
# silently substituted with an incompatible one (spec 7.2).
DECLARED = {
    "gpt-image-2": {
        "verified": True,
        "reference_images": 0,
        "sizes": {"2.39:1": "2560x1072"},
        "default_size": "2560x1072",
        "qualities": ("low", "medium", "high"),
        "operations": (TEXT_ONLY, SOURCE_FRAME_EDIT),
        "note": "sizes as shipped by IMAGE_MODELS['gpt-image-2']['size']",
    },
    "gpt-image-2.5-sunburst": {
        "verified": True,
        "reference_images": 0,
        "sizes": {"2.39:1": "2560x1072"},
        "default_size": "2560x1072",
        "qualities": ("low", "medium", "high", "xhigh", "max"),
        "operations": (TEXT_ONLY, SOURCE_FRAME_EDIT),
    },
    "gpt-image-2.5-flare": {
        "verified": True,
        "reference_images": 0,
        "sizes": {"2.39:1": "2560x1072"},
        "default_size": "2560x1072",
        "qualities": ("low", "medium", "high", "xhigh", "max"),
        "operations": (TEXT_ONLY, SOURCE_FRAME_EDIT),
    },
    "gpt-image-1": {
        "verified": True,
        "reference_images": 0,
        "sizes": {"2.39:1": "1536x1024"},
        "default_size": "1536x1024",
        "qualities": ("low", "medium", "high"),
        "operations": (TEXT_ONLY, SOURCE_FRAME_EDIT),
    },
}


def capability_for(model):
    """The declared capability record, or an unverified stub for unknown ids."""
    cap = DECLARED.get(model)
    if cap is None:
        return {"model": model, "verified": False, "reference_images": 0,
                "sizes": {}, "default_size": None, "qualities": (),
                "operations": ()}
    out = dict(cap)
    out["model"] = model
    return out


def supported_operations(model):
    return tuple(capability_for(model)["operations"])


def supports_references(model):
    return capability_for(model)["reference_images"] > 0


def map_aspect_to_size(model, ratio):
    """(size, exact) for a requested ratio.

    ``exact`` is True only when the ratio is a declared output shape. A ratio
    with no declared size returns ``(None, False)`` so the caller must block or
    choose explicitly — never silently fall back to an incompatible size.
    """
    cap = capability_for(model)
    sizes = cap.get("sizes") or {}
    r = str(ratio or "").strip()
    if r in sizes:
        return sizes[r], True
    if cap.get("default_size"):
        # Report the default the app would send, but flag it as a mismatch.
        return cap["default_size"], False
    return None, False


def _valid_openai_size(size):
    try:
        w, h = (int(x) for x in str(size).lower().split("x"))
    except (TypeError, ValueError):
        return False, "size %r is not WxH" % (size,)
    if w <= 0 or h <= 0:
        return False, "size %r has a non-positive edge" % (size,)
    if w % _OPENAI_DIVISOR or h % _OPENAI_DIVISOR:
        return False, "size %s: edges must be divisible by %d" % (size, _OPENAI_DIVISOR)
    if max(w, h) > _OPENAI_MAX_EDGE:
        return False, "size %s: max edge is %d" % (size, _OPENAI_MAX_EDGE)
    if max(w / h, h / w) > _OPENAI_RATIO_LIMIT:
        return False, "size %s: ratio must stay within 1:%g..%g:1" % (
            size, _OPENAI_RATIO_LIMIT, _OPENAI_RATIO_LIMIT)
    return True, ""


def validate_settings(model, quality=None, size=None, reference_count=0):
    """Return (errors, warnings). Never mutates; never guesses a setting."""
    errors, warnings = [], []
    cap = capability_for(model)
    if not cap.get("verified"):
        errors.append("capability_unverified: model %r has no declared capability" % (model,))
        return errors, warnings

    if quality is not None:
        q = str(quality).strip().lower()
        if q not in cap["qualities"]:
            errors.append("quality_unsupported: %s does not accept %r (declared: %s)"
                          % (model, quality, ", ".join(cap["qualities"]) or "none"))
    if size is not None:
        ok, why = _valid_openai_size(size)
        if not ok:
            errors.append("size_invalid: " + why)
        elif cap.get("default_size") and size not in cap["sizes"].values() \
                and size != cap["default_size"]:
            warnings.append("size_undeclared: %s is valid for the family but not a "
                            "declared output size for %s" % (size, model))
    if reference_count:
        if cap["reference_images"] <= 0:
            errors.append("references_unsupported: %s declares no reference-image "
                          "support (max 0)" % (model,))
        elif reference_count > cap["reference_images"]:
            errors.append("references_over_limit: %s accepts at most %d reference "
                          "images, %d requested"
                          % (model, cap["reference_images"], reference_count))
    return errors, warnings


def validate_operation(model, operation, reference_count=0):
    """Validate an operation + its reference payload against the capability."""
    errors = []
    cap = capability_for(model)
    if not cap.get("verified"):
        return ["capability_unverified: model %r has no declared capability" % (model,)]
    if operation not in OPERATIONS:
        return ["operation_unknown: %r is not one of %s" % (operation, ", ".join(OPERATIONS))]
    if operation not in cap["operations"]:
        errors.append("operation_unsupported: %s cannot perform %s (declared: %s)"
                      % (model, operation, ", ".join(cap["operations"]) or "none"))
    if operation in (REFERENCE_CONDITIONED, SOURCE_FRAME_EDIT) and reference_count <= 0:
        errors.append("references_required: %s needs at least one image and none were "
                      "supplied" % operation)
    return errors + [e for e in validate_settings(model, reference_count=reference_count)[0]
                     if e.startswith("references_")]


def from_shot_dash_registry(image_models, quality_levels_by_model=None, default_qualities=()):
    """Build declarations from the live registries, for drift assertions in tests."""
    qlm = quality_levels_by_model or {}
    out = {}
    for mid, spec in (image_models or {}).items():
        out[mid] = {
            "verified": True,
            "reference_images": 0,
            "sizes": {"2.39:1": spec.get("size")} if spec.get("size") else {},
            "default_size": spec.get("size"),
            "qualities": tuple(qlm.get(mid) or default_qualities),
            "operations": (TEXT_ONLY, SOURCE_FRAME_EDIT),
        }
    return out
