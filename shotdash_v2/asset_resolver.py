"""Staged, typed asset resolution (spec 5).

Replaces unrestricted name-word substring matching with an ordered resolver::

    1 explicit asset id / approved scene binding
    2 normalised whole-name / alias match, with an entity-class constraint
    3 semantic candidates as *suggestions only*, each with recorded evidence
    4 the caller picks a compatible id, or reports ``unmatched_entity``
    5 validation against the final shot's visible entities, not the scene

Being in the same scene is never sufficient: a ball cannot satisfy a dinosaur
request, the keys used later in scene 31 must not attach to an unloading
frame, and Marie's thesis cannot bind to Preston's book.
"""

from __future__ import annotations

import re

from .assets import KINDS, visual_view

_PUNCT_RE = re.compile(r"[^a-z0-9 ]+")
_WS_RE = re.compile(r"\s+")
_SCENE_ID_RE = re.compile(r"^(\d+)\s*([A-Za-z]*)$")


def normalize(s):
    """Lowercase, strip punctuation, collapse whitespace."""
    s = _PUNCT_RE.sub(" ", str(s or "").lower())
    return _WS_RE.sub(" ", s).strip()


def scene_key(scene_id):
    """Screenplay-order key for a scene id, preserving the letter suffix.

    ``5A`` sorts after ``5`` and before ``6``; ids are never interpreted as
    plain integers and never sorted lexicographically (spec 4.2).
    """
    m = _SCENE_ID_RE.match(str(scene_id or "").strip())
    if not m:
        return None
    return (int(m.group(1)), m.group(2).upper())


def _scene_ge(a, b):
    ka, kb = scene_key(a), scene_key(b)
    if ka is None or kb is None:
        return None
    return ka >= kb


def _scene_le(a, b):
    ka, kb = scene_key(a), scene_key(b)
    if ka is None or kb is None:
        return None
    return ka <= kb


def phrase_in(term, text):
    """Whole-name / whole-phrase containment, never a bare substring."""
    t = normalize(term)
    if not t:
        return False
    return re.search(r"(?:^|\s)" + re.escape(t) + r"(?:\s|$)", normalize(text)) is not None


def asset_names(asset):
    out = []
    for n in [asset.get("name")] + list(asset.get("aliases") or []):
        if n and str(n).strip():
            out.append(str(n))
    return out


# --------------------------------------------------------------------------
# stage 1-4: resolve one term to an asset
# --------------------------------------------------------------------------
def resolve_term(term, assets, kind=None, explicit_id=None):
    """Return {matched, asset, stage, candidates, reason}.

    ``stage`` names how it was resolved so the evidence can be recorded. An
    unmatched term is a first-class result — never silently dropped, never
    substituted with a near neighbour.
    """
    assets = list(assets or [])
    if explicit_id:
        hit = next((a for a in assets if a.get("asset_id") == explicit_id
                    or a.get("entity_id") == explicit_id), None)
        if hit is None:
            return {"matched": False, "asset": None, "stage": "explicit_id",
                    "candidates": [], "reason": "unknown_id:%s" % explicit_id}
        if kind and hit.get("kind") != kind:
            return {"matched": False, "asset": None, "stage": "explicit_id",
                    "candidates": [], "reason": "class_mismatch:%s!=%s" % (kind, hit.get("kind"))}
        return {"matched": True, "asset": hit, "stage": "explicit_id",
                "candidates": [], "reason": ""}

    if not term:
        return {"matched": False, "asset": None, "stage": "empty",
                "candidates": [], "reason": "empty_term"}

    pool = [a for a in assets if not kind or a.get("kind") == kind]
    exact = [a for a in pool
             if any(normalize(n) == normalize(term) for n in asset_names(a))]
    if len(exact) == 1:
        return {"matched": True, "asset": exact[0], "stage": "exact_alias",
                "candidates": [], "reason": ""}
    if len(exact) > 1:
        return {"matched": False, "asset": None, "stage": "exact_alias",
                "candidates": [a.get("asset_id") for a in exact],
                "reason": "ambiguous_alias"}

    def phrase_match(a):
        t = normalize(term)
        if not t:
            return False
        for n in asset_names(a):
            if phrase_in(n, term):
                return True
            # A short term may be a phrase *inside* the asset name
            # ("Ford F-250" in "Ford F-250 Super Duty"), but only when the
            # term is long enough to be specific — never a two-letter stub.
            if len(t) >= 4 and phrase_in(term, n):
                return True
        return False

    phrase = [a for a in pool if phrase_match(a)]
    if len(phrase) == 1:
        return {"matched": True, "asset": phrase[0], "stage": "phrase_alias",
                "candidates": [], "reason": ""}
    if len(phrase) > 1:
        return {"matched": False, "asset": None, "stage": "phrase_alias",
                "candidates": [a.get("asset_id") for a in phrase],
                "reason": "ambiguous_phrase"}

    # Stage 3: suggestions only, carrying their evidence. Never auto-chosen.
    toks = set(normalize(term).split())
    words = [{w for n in asset_names(a) for w in normalize(n).split() if len(w) >= 4}
             for a in pool]
    sugg = []
    for a, ws in zip(pool, words):
        overlap = sorted(toks & ws)
        if overlap:
            sugg.append({"asset_id": a.get("asset_id"), "name": a.get("name"),
                         "kind": a.get("kind"), "evidence": "shared_words:" + ",".join(overlap)})
    sugg.sort(key=lambda s: s["asset_id"] or "")
    return {"matched": False, "asset": None, "stage": "semantic_suggestions",
            "candidates": sugg, "reason": "unmatched_entity"}


def resolve_all(requirements, assets):
    """Resolve a list of {term, kind, explicit_id} requirements.

    Returns (resolved, unmatched) — unmatched terms are reported, never
    silently removed (spec 5, 14).
    """
    resolved, unmatched = [], []
    for req in requirements or []:
        if not isinstance(req, dict):
            continue
        r = resolve_term(req.get("term"), assets, kind=req.get("kind"),
                         explicit_id=req.get("explicit_id"))
        r["requirement"] = req
        if r["matched"]:
            resolved.append(r)
        else:
            unmatched.append(r)
    return resolved, unmatched


# --------------------------------------------------------------------------
# variant resolution (spec 5)
# --------------------------------------------------------------------------
def variant_applies(variant, timeline_id=None, scene_order=None):
    """Explicit timeline + scene-order applicability. No guessing."""
    apps = variant.get("applies") or {}
    tls = [str(t) for t in (apps.get("timeline_ids") or [])]
    if timeline_id is not None and tls and str(timeline_id) not in tls:
        return False
    start, end = apps.get("scene_start"), apps.get("scene_end")
    if start is None or scene_order is None:
        return False  # unknown applicability is not a match
    if _scene_ge(scene_order, start) is not True:
        return False
    if end is not None and _scene_le(scene_order, end) is not True:
        return False
    return True


def resolve_variant(asset_rev, timeline_id=None, scene_order=None):
    """Return (variant, ambiguity_names).

    Two applicable variants is an AMBIGUITY, not a first-match win (spec 5).
    """
    matches = [v for v in (asset_rev.get("variants") or [])
               if variant_applies(v, timeline_id, scene_order)]
    if len(matches) == 1:
        return matches[0], []
    if len(matches) > 1:
        return None, [v.get("name") or v.get("variant_id") for v in matches]
    return None, []


# --------------------------------------------------------------------------
# stage 5: validate a binding against the shot's visible entities
# --------------------------------------------------------------------------
def check_binding(asset_rev, expected, timeline_id=None, scene_order=None):
    """Errors for a chosen asset vs an entity's stated requirement."""
    errors = []
    if not expected:
        return errors
    want_kind = expected.get("kind")
    if want_kind and asset_rev.get("kind") != want_kind:
        errors.append("asset_class_mismatch: expected %s, asset %s is %s"
                      % (want_kind, asset_rev.get("asset_id"), asset_rev.get("kind")))
    terms = expected.get("name_terms") or []
    if terms:
        names = asset_names(asset_rev)
        # One complete identity label must cover the requirement. Do not pool
        # unrelated aliases or accept a single shared generic word.
        if not any(all(phrase_in(t, n) for t in terms) for n in names):
            errors.append("asset_identity_mismatch: %s does not match %s"
                          % (asset_rev.get("name") or asset_rev.get("asset_id"),
                             "/".join(terms)))
    for phrase in expected.get("identity_phrases") or []:
        if not any(phrase_in(phrase, n) for n in asset_names(asset_rev)):
            errors.append("asset_identity_mismatch: %s does not match %s"
                          % (asset_rev.get("name"), phrase))
    if want_kind in ("character", "prop") and (asset_rev.get("variants") or []):
        v, ambiguous = resolve_variant(asset_rev, timeline_id, scene_order)
        if ambiguous:
            errors.append("variant_ambiguous: %s covers this scene with %s"
                          % (asset_rev.get("asset_id"), ", ".join(ambiguous)))
    return errors


# --------------------------------------------------------------------------
# candidate budgets report omissions (spec 5)
# --------------------------------------------------------------------------
def apply_budget(required, candidates, limit):
    """Trim candidate *suggestions* to a limit and report what was omitted.

    Required entities are never trimmed by this helper — only the extra,
    optional candidates are.
    """
    cands = list(candidates or [])
    if limit is not None and limit >= 0 and len(cands) > limit:
        return cands[:limit], cands[limit:]
    return cands, []


def entity_class_pool(assets):
    out = {k: [] for k in KINDS}
    for a in assets or []:
        if a.get("kind") in out:
            out[a["kind"]].append(a)
    return out


def seen_names(assets):
    """Visual summaries for the setup brief — concise, typed facts only."""
    out = {}
    for a in assets or []:
        view = visual_view(a)
        bits = []
        for f in ("physical", "wardrobe", "materials", "geometry",
                  "distinguishing_marks", "palette"):
            bits.extend(view.get(f) or [])
        out[a.get("asset_id")] = {"name": a.get("name"), "kind": a.get("kind"),
                                  "visual": "; ".join(bits)[:300]}
    return out
