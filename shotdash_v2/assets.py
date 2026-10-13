"""Asset revisions — visual-only rendering facts, narrative kept separate.

The whole point (spec 3.2, 4.1): a render prompt may contain only what is
visible. Narrative background is preserved verbatim as ``narrative_context``
for planning and audit, and is *compiler-inaccessible* — ``visual_view()`` is
the single accessor the compiler is allowed to call, and it can only ever
return typed visual fields.

Extraction from the legacy library is automated but never authoritative:
every revision is produced with ``approval.state == "proposed"`` and any prose
that could not be classified with high confidence is listed in a review queue
rather than guessed at.
"""

from __future__ import annotations

import re

from .schema import SCHEMA_VERSION, safe_id, text_hash, utcnow

# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------
KINDS = ("character", "prop", "location")
KIND_BY_LEGACY_TYPE = {
    "character": "character",
    "character_variant": "character",
    "prop": "prop",
    "location": "location",
}

# Typed visual fields. Anything not in here is not a render fact.
VISUAL_FIELDS = ("cast", "physical", "materials", "geometry",
                 "distinguishing_marks", "wardrobe", "palette")

# Lighting is deliberately NOT a VISUAL_FIELD. A location's generic lighting is
# not part of its stable identity: scene state resolves lighting first and the
# asset's own lighting is only a fallback, never a second clause appended to it.
# (Review, 11 Oct: "move lighting out of stable location identity and resolve it
# from scene state. Do not concatenate incompatible lighting instructions.")
LIGHTING_FIELD = "lighting"
VISUAL_LIGHTING = "visual_lighting"


def empty_visual_core():
    return {f: [] for f in VISUAL_FIELDS}


def make_asset_revision(asset_id, kind, name, *, aliases=(), visual_core=None,
                        variants=(), narrative_context="", references=(),
                        provenance=None, approval=None, entity_id=None,
                        visual_lighting=(), unreconciled=(), completeness=None,
                        required_attributes=(), variant_of=None):
    if kind not in KINDS:
        raise ValueError("unknown asset kind: %r" % (kind,))
    core = empty_visual_core()
    core.update({k: list(v) for k, v in (visual_core or {}).items() if k in VISUAL_FIELDS})
    unreconciled = [dict(u) for u in unreconciled if isinstance(u, dict)]
    comp = dict(completeness or {})
    comp.setdefault("state", "unknown")
    comp["unreconciled_count"] = len(unreconciled)
    comp.setdefault("missing_required", [])
    return {
        "schema_version": SCHEMA_VERSION,
        "asset_id": asset_id,
        "entity_id": entity_id or asset_id,
        "variant_of": variant_of,
        "kind": kind,
        "name": name,
        "aliases": list(aliases),
        "visual_core": core,
        VISUAL_LIGHTING: [str(v).strip() for v in visual_lighting if str(v).strip()],
        "variants": [dict(v) for v in variants],
        # Clauses that looked descriptive but matched no rule are KEPT, with
        # their source, so a reviewer can reconcile them. Never auto-promoted.
        "unreconciled": unreconciled,
        "completeness": comp,
        "required_attributes": [dict(a) if isinstance(a, dict) else {"attribute": str(a)}
                                for a in (required_attributes or [])],
        "narrative_context": narrative_context,
        "references": list(references),
        "provenance": dict(provenance or {}),
        "approval": dict(approval or {"state": "proposed", "reviewer": None, "at": None}),
    }


def visual_view(asset_rev, variant_id=None):
    """The ONLY asset facts a compiler may read (spec 4.1, 7).

    Merges the chosen variant's visual fields over the base and returns typed
    fields only. ``narrative_context`` is never returned, so a narrative field
    cannot leak into a render prompt even if a caller passes the whole record.
    """
    if not isinstance(asset_rev, dict):
        raise TypeError("asset revision must be a mapping")
    out = empty_visual_core()
    for f in VISUAL_FIELDS:
        vals = (asset_rev.get("visual_core") or {}).get(f) or []
        out[f] = [str(v).strip() for v in vals if str(v).strip()]
    if variant_id:
        variant = variant_by_id(asset_rev, variant_id)
        if variant is None:
            raise KeyError("variant %r not on asset %s"
                           % (variant_id, asset_rev.get("asset_id")))
        vcore = variant.get("visual_core") or {}
        for f in VISUAL_FIELDS:
            for v in (vcore.get(f) or []):
                s = str(v).strip()
                if s and s not in out[f]:
                    out[f].append(s)
    return out


def variant_by_id(asset_rev, variant_id):
    for v in asset_rev.get("variants") or []:
        if v.get("variant_id") == variant_id:
            return v
    return None


def assert_visual_only(payload):
    """Raise when a compile input still carries a narrative field (spec 7)."""
    if isinstance(payload, dict):
        for k, v in payload.items():
            if str(k) == "narrative_context" and v:
                raise ValueError("narrative_context reached the compiler")
            assert_visual_only(v)
    elif isinstance(payload, (list, tuple)):
        for v in payload:
            assert_visual_only(v)
    return True


# --------------------------------------------------------------------------
# legacy extraction
# --------------------------------------------------------------------------
_CAST_RE = re.compile(r"^[^—\-]{2,60}[—\-]\s*cast\s*$", re.I)
_SCENE_REF_RE = re.compile(r"\(\s*Sc\.?\s*[^)]*\)", re.I)
_QUOTE_RE = re.compile(r"[\"'\u2018\u2019\u201c\u201d]")
_PALETTE_RE = re.compile(r"\bpalette\b\s*[:\u2014-]?\s*([^.]*?)(?:\.|$)", re.I)
_SCENE_RANGE_RE = re.compile(
    r"\(\s*Sc\.?\s*([0-9]+[A-Za-z]?)\s*(?:[\u2013\u2014-]\s*([0-9]+[A-Za-z]?))?\s*\)",
    re.I)
_TATTOO_RE = re.compile(r"\b(tattoo|tattoos|scar|scars|birthmark|brand|mark)\b", re.I)
_VARIANT_HEAD_RE = re.compile(r"^VARIANT\s*[\u2014-]\s*([^(]+?)\s*(\(.*\))?\s*:", re.I)
_COMMON_BASE_RE = re.compile(r"^COMMON BASE", re.I)

# Clauses that describe what happens LATER or to whom — never a render fact.
_NARRATIVE_MARKERS = re.compile(
    r"\b(climax|later|finally|then |afterwards|sequel|revealed as|tries to|"
    r"catches|chisels|tossed|repurposed|discovers|finds |finds$|reads it|"
    r"he says|she says|deadpans|gets high|quickdraws|guts and rebuilds|"
    r"interrupted by|suicide|fire every time|it will|eventually|once |"
    r"the (first|second|third) (alternate )?timeline|the others|tears through|"
    r"entombing|crumpling|instead|rather than|one timeline later|no longer|"
    r"escape|escapes|escaped|at escape)\b",
    re.I)

_WARDROBE_WORDS = (
    "flannel", "flannel shirt", "jeans", "worn jeans", "work boots", "boots",
    "suit jacket", "dress shirt", "jacket", "shirt", "t-shirt", "tee", "suit",
    "coat", "overcoat", "parka", "sweater", "sweatshirt", "hoodie", "overalls",
    "trousers", "slacks", "skirt", "blouse", "dress", "vest", "tie", "cap",
    "hat", "beanie", "gloves", "scarf", "robe", "pyjamas", "pajamas",
    "uniform", "raincoat", "poncho",
)

_MATERIAL_WORDS = (
    "steel", "matte steel", "iron", "brass", "copper", "aluminium", "aluminum",
    "wood", "cedar", "cedar-siding", "siding", "timber", "concrete", "glass",
    "plastic", "ceramic", "porcelain", "leather", "velvet", "felt", "canvas",
    "linen", "cotton", "denim", "rubber", "chrome", "paint", "enamel",
    "cardboard", "paper", "wax", "bronze", "tungsten", "neon", "vinyl",
    "polyester", "brick", "stone", "tile", "stucco", "asphalt", "gravel",
    "metal", "bar",
)

_GEOMETRY_WORDS = (
    "cylinder", "heptagonal", "hexagonal", "rectangular", "square", "circular",
    "curved", "slanted", "tapered", "double", "single", "three locks",
    "two-lane", "corner", "storey", "floorboards", "shutters",
    "rafters", "porch", "staircase", "hallway", "windows", "window", "doors",
    "door", "roof", "swing", "bars", "locks", "lock", "supports", "railing",
    "steps", "ledge", "chimney", "fence", "gate", "driveway",
)

_MARK_PHRASE_RE = re.compile(
    r"([A-Z][^.;\u2014(]{0,90}?\b(?:[Tt]attoo(?:s)?|[Ss]car(?:s)?|[Bb]irthmark|[Bb]rand)\b"
    r"[^.;\u2014(]{0,70})")
_DIRECTION_RE = re.compile(
    r"\b(photograph|shot|shoot it|key stagings|shot with|frame it|light it|camera)\b", re.I)
# A finite/action verb means the clause describes what HAPPENS, not what the
# asset looks like — it is narrative, and it must not become a render fact.
# Boundaries are hyphen-aware so "cast-iron" is not read as the verb "cast".
_VERB_STEMS = (
    "drift", "emerge", "captur", "focus", "reveal", "cast", "spin", "emit",
    "break", "push", "punch", "press", "pull", "lift", "open", "clos", "climb",
    "walk", "run", "sit", "stand", "turn", "look", "watch", "hold", "drop",
    "throw", "tear", "crash", "creak", "find", "discover", "hurl", "wipe",
    "make", "unlatch", "reach", "touch", "grab", "kneel", "lean", "lie", "lay",
    "carr", "wear", "sway", "tilt", "flicker", "gape", "spill", "settle",
)
_ACTION_VERB_RE = re.compile(
    r"(?<![\w-])(?:%s)(?:s|es|ing|ed)?(?![\w-])" % "|".join(_VERB_STEMS), re.I)
_AUX_RE = re.compile(
    r"\b(will|would|shall|should|can|could|may|might|must|is|are|was|were|"
    r"has|have|had|does|do|did)\b", re.I)
# Deliberate later modification of an asset is scene state, not its identity.
_STATE_RE = re.compile(
    r"\b(levered|burnt|burned|soldered|cleared|torn|cracked|smashed|damaged|"
    r"gutted|demolished|repaired|broken|broke|destroyed|wrecked)\b", re.I)
_LABELLED_FIELD_RE = re.compile(
    r"^\s*(Physical|Geometry|Materials|Distinguishing marks|Palette)\s*:\s*"
    r"(.*?)(?=\s+(?:Physical|Geometry|Materials|Distinguishing marks|Palette)\s*:|\s*$)",
    re.I)
_COMMON_BASE_LABEL_RE = re.compile(r"^\s*COMMON\s+BASE\b[^:]*:\s*", re.I)
_PRONOUN_LEAD_RE = re.compile(r"^(He|She|They|It|We|I)\b")
_DIALOGUE_RE = re.compile(
    r"[\u201c\"\u2018]([^\u201c\u201d\"\u2018\u2019]{12,})[\u201d\"\u2019]|'([^']{14,})'")
_REFERENCE_CLAUSE_RE = re.compile(
    r"\bregister\b|\b\d{2,3}mm\b|\b(session|secret window|the shining)\s*\d", re.I)
_GLYPH_WORDS = ("sigil", "glyph", "insignia", "engraving", "emblem", "carving")
_PHYSICAL_WORDS = (
    "broad-shouldered", "muscular", "slim", "tall", "short", "stocky", "lean",
    "hair", "jaw", "beard", "stubble", "unshaven", "eyes", "face", "build",
    "hands", "skin", "freckles", "pale", "complexion", "mid-40s", "mid-30s",
    "twenties", "forties", "fifties", "teenager", "child",
)


# A clause that reads as lighting is lighting, whatever else it mentions: a
# location's "warm tungsten and deep shadow" must not become stable identity.
_LIGHTING_RE = re.compile(
    r"\b(houselights?|lighting|lights?|lit|backlit|backlight|lamplight|daylight|"
    r"sunlight|moonlight|shadows?|tungsten|glow|gloom|darkness|dim|dusk|dawn|"
    r"floodlit|silhouette|practicals?|lantern-light)\b", re.I)


def _blocks(text):
    return [b.strip() for b in re.split(r"\n\s*\n", str(text or "")) if b.strip()]


def _sentences(text):
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", str(text or "")) if s.strip()]


def _clauses(text):
    return [c.strip(" \t\u2014-") for c in
            re.split(r",|;|\u2014| - ", str(text or "")) if c.strip(" \t\u2014-")]


def _clean(s):
    s = _SCENE_REF_RE.sub(" ", str(s or ""))
    s = re.sub(r"[()\s]+", " ", s).strip(" \t.,;:\u2014-\u2018\u2019\u201c\u201d\"'")
    s = re.sub(r"^(and|with|in|on|the|a|an)\s+", "", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def _is_narrative(s):
    return bool(_NARRATIVE_MARKERS.search(str(s or ""))) or bool(
        re.search(r"\(Sc\b", str(s or ""), re.I))


def _is_reference(s):
    """Film-reference / lens clauses that belong to the shot, not the asset."""
    return bool(_REFERENCE_CLAUSE_RE.search(str(s or "")))


def _is_direction(s):
    """Camera/lighting direction — belongs to the shot, never to an asset."""
    return bool(_DIRECTION_RE.search(str(s or "")))


def _is_descriptive(clause, max_words=12):
    """A visual fact about the asset, not an action staged around it.

    Precision beats recall here: a missed material fact is a reviewer's
    addition, whereas a narrative clause admitted to ``visual_core`` is the
    exact failure this system exists to prevent (spec 3.2).
    """
    s = str(clause or "").strip()
    if not s or (max_words and len(s.split()) > max_words):
        return False
    if (_ACTION_VERB_RE.search(s) or _AUX_RE.search(s) or _STATE_RE.search(s)
            or _PRONOUN_LEAD_RE.match(s)):
        return False
    return True


def is_render_safe_fact(text):
    """Last line of defence, applied by the COMPILER to every visual fact.

    A fact may enter a render prompt only if it carries no narrative signal:
    no plot marker, no scene reference, no dialogue, no camera direction, no
    later-modification state verb. The verdict is deliberately about *strong*
    narrative signals rather than verbs in general — a genuine appearance fact
    ("...tattoo sits on his inner wrist") is allowed to contain a verb, whereas
    "Ben quickdraws six rounds at tomato cans" is not.
    """
    s = str(text or "").strip()
    if not s:
        return False
    if (_is_narrative(s) or _is_direction(s) or _is_reference(s)
            or _has_dialogue(s) or _STATE_RE.search(s)):
        return False
    return True


def _has_dialogue(s):
    """True when a *quoted span* looks like dialogue.

    A possessive apostrophe ("a mechanic's build") is not dialogue; a quoted
    phrase of three or more words is.
    """
    for m in _DIALOGUE_RE.finditer(str(s or "")):
        span = m.group(1) or m.group(2) or ""
        if len(span.split()) >= 3:
            return True
    return False


def _palette_of(text):
    out = []
    for m in re.finditer(r"\bpalette\b(?:\s+here)?\s*[:\u2014-]?\s*([^.]*?)(?:\.|$)",
                         str(text or ""), re.I):
        c = _clean(m.group(1))
        if c and c.lower() not in ("here",):
            out.append(c)
    return out


def _wardrobe_of(text):
    low = str(text or "").lower()
    found = []
    for w in sorted(_WARDROBE_WORDS, key=len, reverse=True):
        if re.search(r"\b" + re.escape(w) + r"\b", low):
            if not any(w in f for f in found):
                found.append(w)
    return found[:8]


def _marks_of(text):
    out = []
    for m in _MARK_PHRASE_RE.finditer(str(text or "")):
        raw = m.group(1)
        if _is_narrative(raw) or _PRONOUN_LEAD_RE.match(raw.strip()):
            continue
        c = _clean(raw)
        if c:
            out.append(c)
    return out[:4]


def _clause_field(clause):
    low = clause.lower()
    if _LIGHTING_RE.search(low):
        return LIGHTING_FIELD
    if any(re.search(r"\b" + re.escape(w) + r"\b", low) for w in _MATERIAL_WORDS):
        return "materials"
    if any(re.search(r"\b" + re.escape(w) + r"\b", low) for w in _GEOMETRY_WORDS):
        return "geometry"
    if any(w in low for w in _GLYPH_WORDS):
        return "distinguishing_marks"
    return None


_LABELLED_FIELD_MAP = {
    "physical": "physical",
    "geometry": "geometry",
    "materials": "materials",
    "distinguishing marks": "distinguishing_marks",
    "palette": "palette",
}


def _labelled_fields(text):
    """Extract explicit visual-field lines and remove them from free prose."""
    found, remaining = [], []
    for line in str(text or "").splitlines():
        match = _LABELLED_FIELD_RE.match(line)
        if not match:
            remaining.append(line)
            continue
        field = _LABELLED_FIELD_MAP[match.group(1).lower()]
        value = _clean(match.group(2))
        if value:
            found.append((field, value))
    return found, "\n".join(remaining)


def extract_visual_core(kind, text, *, scene_refs_ok=False):
    """Conservative clause-level extraction.

    Returns ``(visual_core, kept, dropped, lighting)``.

    ``kept`` records exactly which source clauses became facts (provenance);
    ``dropped`` lists clauses that looked descriptive but could not be
    classified, so a reviewer reconciles them instead of the extractor
    guessing; ``lighting`` is held apart from stable appearance so scene state
    can resolve it without a competing clause left behind.
    """
    core = empty_visual_core()
    kept, dropped, lighting = [], [], []
    text = _COMMON_BASE_LABEL_RE.sub("", str(text or ""))

    labelled, text = _labelled_fields(text)
    labelled_values = set()
    for field, value in labelled:
        if value not in core[field]:
            core[field].append(value)
            kept.append(field + ": " + value)
        labelled_values.add((field, value))

    pal = _palette_of(text)
    if pal:
        core["palette"].extend(pal)
        kept.extend("palette: " + p for p in pal)

    if kind == "character":
        for s in _sentences(text):
            if (_has_dialogue(s) or _is_narrative(s) or _is_direction(s)
                    or _is_reference(s) or re.search(r"\bpalette\b", s, re.I)):
                continue
            low = s.lower()
            if (any(re.search(r"\b" + re.escape(w) + r"\b", low)
                    for w in _PHYSICAL_WORDS) and len(s) > 30):
                c = _clean(s)
                if c and c not in core["physical"]:
                    core["physical"].append(c)
                    kept.append("physical: " + c)

    wardrobe = _wardrobe_of(text)
    if wardrobe:
        core["wardrobe"].extend(wardrobe)
        kept.extend("wardrobe: " + w for w in wardrobe)

    marks = _marks_of(text)
    if marks:
        core["distinguishing_marks"].extend(marks)
        kept.extend("mark: " + m for m in marks)

    if kind in ("prop", "location"):
        for sent in _sentences(text):
            for cl in _clauses(sent):
                if (len(cl.split()) < 2 or _is_narrative(cl) or _is_reference(cl)
                        or _is_direction(cl) or not _is_descriptive(cl)):
                    continue
                c = _clean(cl)
                if not c or len(c.split()) < 2:
                    continue
                field = _clause_field(c)
                if field == LIGHTING_FIELD:
                    if c not in lighting:
                        lighting.append(c)
                        kept.append("lighting: " + c)
                elif field:
                    if c not in core[field]:
                        core[field].append(c)
                        kept.append(field + ": " + c)
                else:
                    dropped.append(cl)

    if kind in ("prop", "location"):
        # Palette is stable; a lighting clause is not identity and never enters
        # the appearance sentence.
        core["palette"] = [p for p in core["palette"]
                           if ("palette", p) in labelled_values
                           or not _LIGHTING_RE.search(p)]

    for f in VISUAL_FIELDS:
        core[f] = core[f][:10]
    return core, kept, dropped, lighting[:10]


def parse_variants(text, kind):
    """``VARIANT — NAME (Sc. N–M): prose`` blocks -> variant records."""
    variants = []
    for block in _blocks(text):
        head = _VARIANT_HEAD_RE.match(block)
        if not head:
            continue
        name = head.group(1).strip().strip("\u2014- ").strip()
        applies = {"raw": (head.group(2) or "").strip(), "scene_start": None,
                   "scene_end": None, "timeline_ids": []}
        m = _SCENE_RANGE_RE.search(head.group(2) or "")
        if m:
            applies["scene_start"] = m.group(1)
            applies["scene_end"] = m.group(2) or m.group(1)
        body = block[head.end():].strip()
        vcore, kept, dropped, vlighting = extract_visual_core(kind, body)
        variants.append({
            "variant_id": safe_id(name, "variant"),
            "name": name,
            "visual_core": vcore,
            VISUAL_LIGHTING: vlighting,
            "applies": applies,
            "parent_asset_id": None,   # filled in by the builder: explicit link,
            "entity_id": None,         # so renaming an asset cannot change identity
            "extraction": {"kept": kept, "dropped_clause_count": len(dropped),
                           "unreconciled": dropped[:12]},
        })
    return variants


def asset_revision_from_legacy_hero(hero, source=None, asset_id=None):
    """Legacy hero record -> (v2 asset revision, review items).

    The legacy ``description`` is preserved VERBATIM as ``narrative_context``;
    the visual core holds only what was extracted with a recorded rule, and
    everything else is queued for review.
    """
    legacy_type = (hero.get("type") or "").strip().lower()
    kind = KIND_BY_LEGACY_TYPE.get(legacy_type)
    if kind is None:
        raise ValueError("unsupported legacy hero type: %r" % (legacy_type,))
    name = (hero.get("name") or "").strip()
    desc = hero.get("description") or ""
    breakdown = (hero.get("breakdown") or "").strip()

    base_blocks = [b for b in _blocks(desc) if not _VARIANT_HEAD_RE.match(b)]
    base_text = "\n\n".join(base_blocks)
    core, kept, dropped, lighting = extract_visual_core(kind, base_text)
    if breakdown and _CAST_RE.match(breakdown):
        core["cast"] = [breakdown]

    variants = parse_variants(desc, kind) if kind in ("character", "prop") else []

    aliases = []
    base_name = name.split(" \u2014 ")[0].split(" - ")[0].strip()
    if base_name and base_name.lower() != name.lower():
        aliases.append(base_name)
    if name.lower().startswith("the "):
        aliases.append(name[4:])

    # Omissions are preserved for reconciliation, never silently discarded and
    # never promoted: an asset with unreconciled prose stays a migration draft
    # until a reviewer resolves it (review, 11 Oct, finding 3).
    unreconciled = [{"clause": c, "source": source or "hero_assets.json",
                     "legacy_id": hero.get("id"), "sha256": text_hash(c)}
                    for c in dropped]
    has_any = any(core[f] for f in VISUAL_FIELDS)
    completeness = {
        "state": "incomplete" if (unreconciled or not has_any) else "complete",
        "unreconciled_count": len(unreconciled),
        "missing_required": [],
        "note": "migration draft — not approved render canon",
    }

    rev = make_asset_revision(
        asset_id or ("legacy_" + safe_id(hero.get("id") or name)),
        kind, name,
        aliases=aliases,
        visual_core=core,
        visual_lighting=lighting,
        variants=variants,
        unreconciled=unreconciled,
        completeness=completeness,
        required_attributes=hero.get("required_attributes") or [],
        narrative_context=desc,
        references=[hero.get("thumb_file")] if hero.get("thumb_file") else [],
        provenance={
            "source": source or "hero_assets.json",
            "legacy_id": hero.get("id"),
            "legacy_type": legacy_type,
            "legacy_description_sha256": text_hash(desc),
            "extracted_at": utcnow(),
            "rules": kept,
        },
        approval={"state": "proposed", "reviewer": None, "at": None},
    )

    # Persist explicit entity relationships: a variant points at its parent and
    # shares its entity_id, so renaming an asset cannot silently change identity
    # (review, 11 Oct, answer 5).
    for v in rev["variants"]:
        v["parent_asset_id"] = rev["asset_id"]
        v["entity_id"] = rev["entity_id"]

    review = []
    if not any(core[f] for f in VISUAL_FIELDS):
        review.append({"asset_id": rev["asset_id"], "reason": "no_visual_facts_extracted",
                       "detail": "nothing in the legacy prose matched a visual rule"})
    if dropped:
        review.append({"asset_id": rev["asset_id"], "reason": "unclassified_clauses",
                       "detail": "%d descriptive clause(s) not classified" % len(dropped),
                       "clauses": dropped[:12], "preserved": len(dropped)})
    for v in variants:
        if not any(v["visual_core"][f] for f in VISUAL_FIELDS):
            review.append({"asset_id": rev["asset_id"], "reason": "variant_has_no_visual_facts",
                           "detail": v["name"]})
        if v["applies"]["scene_start"] is None:
            review.append({"asset_id": rev["asset_id"], "reason": "variant_no_scene_applicability",
                           "detail": v["name"]})
    if kind in ("prop", "location") and len(desc) > 400:
        review.append({"asset_id": rev["asset_id"], "reason": "verbose_prose_trimmed",
                       "detail": "%s: %d chars of staging prose retained only as narrative"
                                 % (name, len(desc))})
    return rev, review
