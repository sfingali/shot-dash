"""Historical audit record -> v2 shot revision, with binding validation.

The review found that the resolver had been exercised on its own while the
complete historical-record conversion had not (11 Oct, finding 1). The
consequence: a blue rubber ball still rendered a dinosaur, and a
quantum-immortality book still rendered Marie's thesis, because the legacy
binding recorded in ``canon_text_sources`` was carried straight through
unchecked — and ``expected`` was filled in from the asset rather than from the
shot, which made validation tautological.

This module is the missing path. Rules:

* A legacy binding is carried forward only when the SHOT warrants it. Being in
  the same scene is not enough (spec 5): the scene-31 keys must not reach an
  unloading-boxes frame.
* Physical presence is not canonical identity. Ordinary objects use explicit
  shot-local descriptions; identity-critical objects need evidence and a binding.
* ``expected`` is derived from the SHOT's own words, so the compiler's binding
  check can actually fail.
* Sequential action is not silently collapsed into one instant: it becomes
  ordered keyframes and the shot is sent to review.
* Setting (heading, location, time of day) travels as structured input, so
  removing biographies never removes continuity information.
"""

from __future__ import annotations

import re

from . import asset_resolver as R
from . import assets as A
from .frame_requirements import inventory_from_text
from .schema import text_hash


def historical_prompt(rec):
    """The exact prompt the legacy pipeline sent, as recorded in the export."""
    p = rec.get("prompt")
    if isinstance(p, dict):
        return str(p.get("final_prompt") or "")
    return str(p or "")

# --------------------------------------------------------------------------
# what the shot acts on
# --------------------------------------------------------------------------

_ACTION_STEMS = (
    "pick", "lift", "pull", "take", "put", "set", "hold", "carr", "unload",
    "load", "open", "reach", "grab", "place", "present", "hand", "examin",
    "inspect", "retriev", "collect", "rais", "remov", "slide", "withdraw",
    "clutch", "grip", "brandish", "read", "turn",
)
_ACTION_OBJECT_RE = re.compile(
    r"\b(?:%s)(?:s|es|ing|ed)?\b\s+(?:up\s+|out\s+|down\s+|over\s+|for\s+|back\s+)?"
    r"(?:the|a|an|his|her|their|its|one|two|three|some)\s+([^.;,]{3,70})"
    % "|".join(_ACTION_STEMS), re.I)

# A head that is a body part, a person, a place or an abstraction is not a prop
# requirement, however it is phrased.
_NON_OBJECT_HEADS = {
    "hand", "hands", "arm", "arms", "finger", "fingers", "thumb", "leg", "legs",
    "face", "head", "eye", "eyes", "hair", "shoulder", "shoulders", "knee",
    "knees", "knuckles", "wrist", "wrists", "chest", "back", "mouth", "lip",
    "lips", "foot", "feet", "breath", "voice", "attention", "gaze", "look",
    "glance", "time", "place", "position", "space", "corner", "floor",
    "ground", "air", "light", "lights", "way", "moment", "instant", "camera",
    "shot", "frame", "view", "distance", "room", "doorway", "window", "wall",
    "driveway", "house", "cabin", "street", "state", "element", "focus",
    "expression", "presence", "actions", "action", "background", "foreground",
    "scene", "image", "detail", "sense", "sign", "significance", "feeling",
    "silence", "stillness", "world", "side", "edge", "top", "bottom", "end",
    "surface", "glass", "reflection", "mirror",
    "away", "page", "pages", "word", "words", "side", "kind", "sort",
}

_TRAILING_PREP = re.compile(
    r"\s+\b(?:from|on|onto|in|into|at|by|with|for|of|to|near|beside|behind|"
    r"under|over|against|around|through|across|toward|towards|as|while|and)\b.*$",
    re.I)

_CONTENT_STOP = {
    "the", "a", "an", "his", "her", "their", "its", "one", "two", "three",
    "some", "small", "large", "little", "old", "new", "slender", "brown",
    "gray", "grey", "red", "blue", "white", "black", "green", "flat-packed",
    "flat", "packed", "dusty", "sagging", "portable",
}


def content_terms(phrase):
    """Identity-bearing words of an object phrase, in order."""
    words = re.findall(r"[A-Za-z][A-Za-z0-9'\-]*", str(phrase or ""))
    out = []
    for w in words:
        low = w.lower()
        if low in _CONTENT_STOP or low in _NON_OBJECT_HEADS:
            continue
        if low not in out:
            out.append(low)
    return out


def action_objects(instructions):
    """Object phrases the shot acts on — the shot's subject matter.

    "bends down to pick up a small dinosaur toy from the floor" yields
    "small dinosaur toy"; "pulls out the slender brown volume from the
    bookcase" yields "slender brown volume".
    """
    out = []
    for m in _ACTION_OBJECT_RE.finditer(str(instructions or "")):
        phrase = _TRAILING_PREP.sub("", m.group(1).strip()).strip(" ,")
        if not phrase:
            continue
        words = phrase.split()
        head = re.sub(r"[^a-z]", "", words[-1].lower())
        if head in _NON_OBJECT_HEADS or head.endswith("ly"):
            continue
        if len(words) > 5:
            phrase = " ".join(words[:5])
        terms = content_terms(phrase)
        if not terms:
            continue
        if phrase.lower() not in [p.lower() for p in out]:
            out.append(phrase)
    return out


_PROPER_RE = re.compile(r"\b([A-Z][A-Za-z0-9\-]*(?:\s+[A-Z][A-Za-z0-9\-]*)+)\b")


_ALL_CAPS_RE = re.compile(r"^[^a-z]*$")
_FOCUS_RE = re.compile(
    r"(focus(?:es|ed|ing)?\s+on|close-?\s?up\s+of|insert\s+of|centres?\s+on|"
    r"centers?\s+on)", re.I)


def sentence_of(text, phrase):
    for s in re.split(r"(?<=[.;])\s+", str(text or "")):
        if str(phrase).lower() in s.lower():
            return s
    return str(text or "")


_NOMINAL_RE = re.compile(
    r"(?=\b(?:the|a|an|his|her|their|its|some)\s+([^.;,!?]+))", re.I)
_CLAUSE_RE = re.compile(r"\s+\b(?:is|are|was|were|which|that|whose)\b.*$", re.I)


def frame_requirements(instructions):
    """Compatibility entry point for the extraction/classification contract."""
    inventory, issues, _details, _diagnostics = inventory_from_text(str(instructions or ""))
    for requirement in inventory:
        requirement["terms"] = requirement_terms(requirement)
    return inventory, issues


def proper_objects(instructions):
    """Named objects, e.g. "Ford F-250", "Toyota Corolla".

    Single capitalised words are ignored (sentence starts, character names),
    and so is ALL-CAPS text: that is lettering on an object — a certificate or
    a book title — which belongs to text_policy, not to a missing prop.
    """
    out = []
    for m in _PROPER_RE.finditer(str(instructions or "")):
        phrase = m.group(1).strip()
        if _ALL_CAPS_RE.match(phrase):
            continue
        if len(phrase.split()) > 3:
            continue
        if phrase.lower() not in [p.lower() for p in out]:
            out.append(phrase)
    return out


# --------------------------------------------------------------------------
# sequence -> keyframes (one instant, never "then")
# --------------------------------------------------------------------------

_SEQUENCE_RE = re.compile(r",?\s+(?:and\s+)?then\s+", re.I)


def split_sequence(instructions):
    """[(keyframe_index, instant, continues)] — never a "then" chain.

    A "one instant" prefix does not resolve contradictory content underneath it,
    so the sequence itself is split and each keyframe is a separate render
    (spec 6: linked by setup_id and keyframe_index).
    """
    text = str(instructions or "").strip()
    if not _SEQUENCE_RE.search(text):
        return [(1, text, None)], False
    segs = [s.strip(" ,") for s in _SEQUENCE_RE.split(text) if s.strip(" ,")]
    if len(segs) < 2:
        return [(1, text, None)], False
    frames = []
    for i, seg in enumerate(segs):
        frames.append((i + 1, seg, (segs[i - 1][:60] + "…") if i else None))
    return frames, True


# --------------------------------------------------------------------------
# setting and scene state
# --------------------------------------------------------------------------

_TIME_RE = re.compile(
    r"\b(DAY|NIGHT|DAWN|DUSK|MORNING|EVENING|AFTERNOON|CONTINUOUS|LATER|"
    r"MOMENTS LATER|MAGIC HOUR|GOLDEN HOUR)\b")


def setting_from_record(rec):
    """Structured setting — slugline, location and time of day (finding 6)."""
    si = rec.get("source_input") or {}
    heading = str(si.get("scene_heading") or "").strip()
    tm = _TIME_RE.search(heading.upper()) if heading else None
    return {
        "scene_id": rec.get("scene_id"),
        "scene_heading": heading or None,
        "scene_location": (str(si.get("scene_location") or "").strip() or None),
        "time_of_day": tm.group(1).title() if tm else None,
        "interior_exterior": ("INT" if heading.upper().startswith("INT")
                              else "EXT" if heading.upper().startswith("EXT") else None),
    }


_LIGHT_FRAG_RE = re.compile(
    r"(?:\bas\b|\bwith\b|\bwhile\b|\bby\b)?\s*"
    r"([^.;,\n]{0,45}\b(?:houselights?|lighting|daylight|sunlight|moonlight|"
    r"shadows?|backlit|silhouette|darkness|gloom|lamplight|lit)\b[^.;,\n]{0,45})",
    re.I)
# Not lighting design: a switch being operated, a continuity note, or a
# direction about emphasis.
_LIGHT_EXCLUDE_RE = re.compile(
    r"light\s+switch|lighting\s+and\s+feel|different\s+lighting|emphasiz", re.I)


def lighting_from_text(instructions, scene_text=""):
    """Lighting the SHOT motivates, as short fragments.

    Taken from the shot's own instruction only. The raw screenplay is not a
    lighting spec, and scene state outranks an asset's generic identity.
    """
    out = []
    for m in _LIGHT_FRAG_RE.finditer(str(instructions or "")):
        frag = " ".join(m.group(1).split()).strip(" ,")
        if not frag or _LIGHT_EXCLUDE_RE.search(frag):
            continue
        if len(frag.split()) > 12:
            frag = " ".join(frag.split()[:12])
        if frag.lower() not in [o.lower() for o in out]:
            out.append(frag)
    return out[:2]


# --------------------------------------------------------------------------
# bindings
# --------------------------------------------------------------------------

_NAME_STOP = {"the", "a", "an", "and", "of", "with", "for", "his", "her",
              "their", "its", "s"}
# Modifiers are not identity: "Small Blue Rubber Ball" must not be warranted by
# the word "small" appearing in a shot that shows something else entirely.
_MODIFIER_STOP = {
    "small", "large", "little", "big", "old", "new", "young", "slender",
    "flat-packed", "flat", "packed", "dusty", "sagging", "portable", "empty",
    "full", "double", "single", "long", "short", "main", "front", "back",
    "side", "top", "bottom", "red", "blue", "green", "yellow", "white",
    "black", "gray", "grey", "brown", "gold", "silver", "dark", "light",
    "worn", "open", "closed", "broken", "clean", "dirty",
}
_POSSESSIVE_RE = re.compile(r"\b[A-Za-z]+'s\b")
_NAME_SPLIT_RE = re.compile(r"[+\u2014\u2013()\[\]/|]|\s+-\s+|\s*,\s*")


def identity_terms(name):
    """Identity-bearing words of an ASSET NAME.

    Distinct from :func:`content_terms`: modifiers and possessors are dropped,
    because "Ben's House Keys" is identified by its keys and not by the fact
    that the shot happens to contain Ben.
    """
    s = _POSSESSIVE_RE.sub(" ", str(name or ""))
    out = []
    for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]*|\d+", s):
        low = w.lower()
        if low in _NAME_STOP or low in _MODIFIER_STOP:
            continue
        if low not in out:
            out.append(low)
    return out


def _warranted(asset, kind, instructions, scene_location, characters, requirements):
    """Return shot-sourced identity evidence, never shared asset-name words.

    Props must match a classified mention. Characters/locations also support
    complete declared aliases in their existing source fields. This does not
    merge legacy variants or change which sequence frame is imported.
    """
    matches = [r for r in requirements if r["critical"] is True
               and not R.check_binding(asset, requirement_expected(r))]
    if matches:
        return requirement_expected(matches[0]), matches
    if kind == "character":
        probe = " ".join([str(instructions or "")] + [str(c) for c in (characters or [])])
    elif kind == "location":
        probe = " ".join(x for x in (instructions, scene_location) if x)
    else:
        return None, []
    for label in R.asset_names(asset):
        # Parenthesized legacy character qualifiers are not person identity.
        label = label.split("(")[0].strip()
        label = re.sub(r"^(?:the|a|an)\s+", "", label, flags=re.I)
        matches = re.finditer(r"(?<!\w)" + re.escape(label) + r"(?!\w)", probe, re.I) if label else []
        for match in matches:
            # A full label in a typed prop mention cannot warrant a character
            # (or location) of the same name through the fallback path.
            if any(match.start() < r["source_span"][1]
                   and r["source_span"][0] < match.end()
                   and requirement_expected(r)["kind"] != kind for r in requirements):
                continue
            return {"kind": kind, "name_terms": [match.group()],
                    "source": "shot_character_or_setting", "evidence": match.group()}, []
    return None, []


def legacy_bindings(rec, library):
    out = []
    for c in (rec.get("canon_text_sources") or []):
        hid = c.get("hero_id")
        asset = library.get(hid)
        if asset is None:
            asset = library.get("legacy_%s" % hid)
        out.append({"hero_id": hid, "name": c.get("name"),
                    "legacy_type": c.get("type"), "asset": asset})
    return out


def _resolve_variant(asset, scene_order):
    """(variant_id, review_note). Never a first-match guess (spec 5)."""
    variants = asset.get("variants") or []
    if not variants:
        return None, None
    v, ambiguous = R.resolve_variant(asset, None, scene_order)
    if ambiguous:
        return None, "variant_ambiguous:%s(%s)" % (asset.get("asset_id"),
                                                   "|".join(ambiguous))
    if v is not None:
        return v.get("variant_id"), None
    return None, ("variant_applicability_unknown:%s(%d variant(s), no applicable "
                  "scene range)" % (asset.get("asset_id"), len(variants)))


_PLACE_HEADS = {"state", "city", "county", "avenue", "road", "highway", "street",
                "lane", "drive", "park", "prison", "station", "hospital",
                "school", "church", "office", "york", "island", "county"}
# People named in a shot are not missing props.
_PERSON_HEADS = {
    "sergeant", "detective", "officer", "doctor", "nurse", "mother", "father",
    "woman", "man", "boy", "girl", "neighbor", "neighbour", "waiter", "guard",
    "priest", "driver", "teacher", "captain", "lieutenant", "agent", "chief",
    "attorney", "lawyer", "judge", "paramedic", "orderly", "clerk", "deputy",
}
_STOP_LEAD = {"from", "over", "in", "to", "at", "by", "with", "for", "of", "on",
              "into", "under", "after", "before", "about", "and", "the", "a", "an"}


def _character_terms(all_assets):
    out = []
    for a in all_assets or []:
        if a.get("kind") != "character":
            continue
        for n in [a.get("name")] + list(a.get("aliases") or []):
            if n:
                out.append(str(n).split(" \u2014 ")[0].split(" - ")[0].strip().lower())
    return [c for c in out if c]


def _asset_covers(asset, terms):
    """True only when the asset's own name covers EVERY term of the
    requirement. A shared generic word is not identity: "The Toy Car" must not
    stand in for "small dinosaur toy" (spec 5 — never substitute)."""
    name = str(asset.get("name") or "")
    return bool(terms) and all(R.phrase_in(t, name) for t in terms)


def _asset_covers_loose(asset, terms):
    """As above, but also matches when the requirement names a PART of a known
    object ("the toy car's tail fin"). That is a missing binding, not a missing
    asset, and must not be reported as a gap in the library."""
    if _asset_covers(asset, terms):
        return True
    head = list(terms)[:2]
    name = str(asset.get("name") or "")
    return len(head) >= 2 and all(R.phrase_in(t, name) for t in head)


def requirement_terms(requirement):
    """Terms of a classified entity, without the old non-object-head filter."""
    target = ((requirement.get("parent") or requirement["requirement"])
              if requirement["kind"] == "prop_detail" else requirement["requirement"])
    # A requirement's named owner is evidence, not a disposable modifier.
    # Keep it even though the legacy asset-name helper drops possessors.
    terms = identity_terms(re.sub(r"['’]s\b", "", target))
    terms = [{"tapes": "tape", "papers": "paper", "cans": "can"}.get(t, t) for t in terms]
    terms = [t for t in terms if t not in {"same", "recurring", "identifiable", "distinctive"}]
    if requirement["kind"] == "character" and target.lower() == "other":
        terms = ["others"]  # audited collective alias, not a fuzzy singularizer
    return terms


def requirement_expected(requirement):
    """The mention supplies identity, not the selected asset or legacy label."""
    expected = {
        "kind": requirement.get("parent_kind", "prop" if requirement["kind"] == "prop_detail" else requirement["kind"]),
        "name_terms": requirement_terms(requirement),
        "requirement_id": requirement["requirement_id"],
        "source": requirement["source"], "source_span": requirement["source_span"],
        "evidence": requirement["description"],
    }
    title = requirement.get("title_evidence")
    if title:
        # The extractor's evidence ends at the title, before its closing quote.
        quoted = re.search(r"['\"‘“]([^'\"’”]+)", title["evidence"])
        if quoted:
            expected["identity_phrases"] = [quoted.group(1)]
    return expected


def import_record(rec, library, scene_text=""):
    """(shot_revision, findings). Deterministic; makes no model or network call."""
    si = rec.get("source_input") or {}
    instructions = str(si.get("setup_instructions_verbatim") or "").strip()
    raw_characters = si.get("characters") or []
    characters = ([c.strip() for c in raw_characters.split(",")]
                  if isinstance(raw_characters, str) else [str(c) for c in raw_characters])
    scene_location = str(si.get("scene_location") or "").strip()
    setting = setting_from_record(rec)

    keyframes, sequential = split_sequence(instructions)
    instant = keyframes[0][1]

    entities, bindings, findings = [], [], []
    missing, unwarranted = [], []
    incidental = []
    unbound = []
    binding_findings = []
    review_reasons = []

    # Identify requirements before evaluating any proposed legacy binding.
    # A designation supplies intent, not proof that its selected asset fits.
    designations = [{"name": lb["name"], "kind": lb["asset"].get("kind")}
                    for lb in legacy_bindings(rec, library) if lb["asset"]]
    inventory, issues, requirement_details, parser_diagnostics = inventory_from_text(
        instructions, assets=list(library.values()), characters=characters,
        legacy=designations)
    for requirement in inventory:
        requirement["terms"] = requirement_terms(requirement)
        requirement["expected"] = requirement_expected(requirement)

    for lb in legacy_bindings(rec, library):
        asset, hid, name = lb["asset"], lb["hero_id"], lb["name"]
        if asset is None:
            missing.append({"requirement": name, "terms": [], "kind": "prop",
                            "critical": True, "reason": "unknown_legacy_asset",
                            "source": "canon_text_sources"})
            binding_findings.append({"hero_id": hid, "name": name, "status": "unresolved"})
            continue
        kind = asset.get("kind")
        expected, matched_requirements = _warranted(
            asset, kind, instructions, scene_location, characters, inventory)
        if expected is None:
            unwarranted.append({"hero_id": hid, "name": name, "kind": kind,
                                "reason": "not_visible_in_this_shot"})
            binding_findings.append({"hero_id": hid, "name": name, "kind": kind,
                                     "status": "rejected",
                                     "reason": "shot does not show this asset; "
                                               "being in the same scene is not enough"})
            continue
        eid = "legacy_%s" % hid
        # A character's applicable variant must be resolved explicitly. If it
        # cannot be, the wardrobe is genuinely unknown and the shot goes to
        # review rather than being described from the base record — which is
        # how "Ben's cabin wardrobe" collapsed to "wearing shirt" (finding 6).
        variant_id, variant_note = _resolve_variant(asset, rec.get("scene_id"))
        if variant_note:
            review_reasons.append(variant_note)
        terms = expected["name_terms"]
        requirement_ids = [r["requirement_id"] for r in matched_requirements]
        entities.append({"entity_id": eid, "presence": "in_frame",
                         "name": name.split(" \u2014 ")[0].split(" - ")[0].strip(),
                         "expected": expected, "requirement_ids": requirement_ids,
                         "asset_id": asset.get("asset_id")})
        bindings.append({"entity_id": eid, "visibility": "in_frame",
                         "requirement_ids": requirement_ids,
                         "asset_id": asset.get("asset_id"),
                         "variant_id": variant_id})
        binding_findings.append({"hero_id": hid, "name": name, "kind": kind,
                                 "status": "accepted", "terms": terms,
                                 "entity_id": eid, "asset_id": asset.get("asset_id"),
                                 "requirement_ids": requirement_ids})

    for requirement in inventory:
        phrase = requirement["requirement"]
        target = (requirement.get("parent") or phrase) if requirement["kind"] == "prop_detail" else phrase
        terms = requirement_terms(requirement)
        requirement["terms"] = terms
        kind = requirement.get("parent_kind", "prop" if requirement["kind"] == "prop_detail" else requirement["kind"])
        if requirement["critical"] is False:
            requirement["status"] = "incidental"
            incidental.append(dict(requirement, reason="Physical depiction specified by the shot; no canonical identity evidence."))
            continue
        if requirement["critical"] is None:
            requirement["status"] = "review_required"
            continue

        linked = [bf for bf in binding_findings if bf["status"] == "accepted"
                  and requirement["requirement_id"] in bf["requirement_ids"]]
        if linked:
            link = linked[0]
            requirement["entity_id"] = link["entity_id"]
            requirement["asset_id"] = link["asset_id"]
            requirement["status"] = "bound"
            requirement["disposition"] = "bound_parent_detail" if kind != requirement["kind"] else "bound_identity"
            if requirement.get("part") and requirement.get("parent"):
                # Parent identity is not proof of the required part's appearance.
                # Missing visual extraction is reviewed, not a fictional fin asset.
                parents = [lb["asset"] for lb in legacy_bindings(rec, library)
                           if lb["asset"] and lb["asset"]["asset_id"] == link["asset_id"]]
                visual = " ".join(str(v) for a in parents
                                  for values in a.get("visual_core", {}).values() for v in values)
                if not R.phrase_in(requirement["part"], visual.replace("-", " ")):
                    requirement["detail_status"] = "review_required"
                    issues.append({"requirement_id": requirement["requirement_id"],
                                   "mention": phrase, "source_span": requirement["source_span"],
                                   "reason": "parent_detail_appearance_unverified",
                                   "evidence": requirement["description"],
                                   "impact": "Parent binding does not establish the required part's appearance."})
            continue
        # Audited singular of the collective, not a fuzzy match to Waif.
        # Availability is still NOT a binding.
        def covers(asset):
            if asset.get("kind") != kind:
                return False
            if kind == "character" and target.lower() == "other":
                return asset.get("name", "").lower() == "the others"
            return _asset_covers(asset, terms)

        avail = [a for a in library.values() if covers(a)]
        requirement["available_asset_ids"] = [a["asset_id"] for a in avail]
        requirement["status"] = "unbound" if avail else "missing"
        requirement["disposition"] = ("unbound_parent_detail" if kind != requirement["kind"] and avail
                                      else "unbound_identity" if avail else "missing_identity")
        entry = dict(requirement, requirement=target, kind=kind,
                     reason="canonical_identity_unbound" if avail else "canonical_identity_missing")
        (unbound if avail else missing).append(entry)

    # Reconcile by mention ID, never by a frame-wide success boolean.
    # Parser diagnostics cannot create a readiness penalty.
    unresolved_ids = {r["requirement_id"] for r in inventory
                      if r["status"] == "review_required" or r.get("detail_status") == "review_required"}
    uncertain_spans = [issue for issue in issues if issue["requirement_id"] in unresolved_ids]
    if uncertain_spans:
        review_reasons.append("frame_requirement_extraction_uncertain")

    scene_state = {}
    lit = lighting_from_text(instructions, scene_text)
    if lit:
        scene_state["lighting"] = lit
    if setting.get("time_of_day"):
        scene_state["time_of_day"] = setting["time_of_day"]

    location_ids = [b["entity_id"] for b in bindings
                    if (library.get(b["entity_id"]) or {}).get("kind") == "location"]

    shot = {
        "schema_version": 2,
        "shot_uid": "audit_%s" % rec.get("record_id"),
        "revision": 1,
        "setup_id": "audit_%s" % rec.get("record_id"),
        "keyframe_index": 1,
        "keyframe_count": len(keyframes),
        "keyframes": [{"keyframe_index": i, "instant": t, "continues": c}
                      for i, t, c in keyframes],
        "scene_id": rec.get("scene_id"),
        "scene_order": rec.get("scene_id"),
        "timeline_id": "unknown",
        "source_record_id": rec.get("record_id"),
        "beat": str((si.get("llm_setup_choice") or {}).get("beat") or "").strip(),
        "instant": instant,
        "instant_choice": ("first_of_sequence" if sequential else "stated"),
        "sequence_split": sequential,
        "layout": "single_frame",
        "framing": str(si.get("llm_setup_choice", {}).get("framing") or "").strip(),
        "lens_mm": _lens_mm(si.get("lens") or si.get("llm_setup_choice", {}).get("lens")),
        "camera": {"view_direction": None, "position": None, "height": None,
                   "movement_note": None},
        "setting": setting,
        "location_entity_ids": location_ids,
        "visible_entities": entities,
        "asset_bindings": bindings,
        "scene_state": scene_state,
        "composition": [],
        "lighting": {},
        "text_policy": _text_policy(instructions),
        "aspect_ratio": "2.39:1",
        "critical_requirements": sorted(set(
            [m["requirement"] for m in missing]
            + [u["requirement"] for u in unbound]
            + [r["requirement"] for r in inventory if r["critical"] is True])),
        "requirement_inventory": inventory,
        "frame_requirement_details": requirement_details,
        "requirement_parser_diagnostics": parser_diagnostics,
        "requirement_extraction_uncertain": uncertain_spans,
        "missing_assets": [m["requirement"] for m in missing],
        "incidental_objects": incidental,
        "unbound_requirements": [u["requirement"] for u in unbound],
        "legacy_prompt_sha256": text_hash(historical_prompt(rec)),
        "reference_policy": "text_only",
        "approval_state": "proposed",
        "binding_findings": binding_findings,
        "unwarranted_bindings": unwarranted,
        "import_review_reasons": sorted(set(review_reasons)),
    }
    findings = {
        "record_id": rec.get("record_id"),
        "scene_id": rec.get("scene_id"),
        "binding_findings": binding_findings,
        "unwarranted_bindings": unwarranted,
        "missing_assets": missing,
        "incidental_objects": incidental,
        "unbound_requirements": unbound,
        "requirement_inventory": inventory,
        "requirement_extraction_uncertain": uncertain_spans,
        "sequence_split": sequential,
        "keyframe_count": len(keyframes),
        "scene_state_lighting": lit,
    }
    return shot, findings


def _lens_mm(lens):
    m = re.search(r"(\d+(?:\.\d+)?)", str(lens or ""))
    return float(m.group(1)) if m else None


_TITLE_RE = re.compile(r"[\"'\u2018\u2019\u201c\u201d]([^\"'\u2018\u2019\u201c\u201d]{4,60})[\"'\u2018\u2019\u201c\u201d]")
_TITLE_CUE_RE = re.compile(r"\b(?:title|reads?|lettering|inscription|sign\s+reading|"
                           r"written)\b[^.;]{0,60}$", re.I)


def _text_policy(instructions):
    """Diegetic text the shot requires — never a blanket 'no text' (spec 6)."""
    items = []
    for m in _TITLE_RE.finditer(str(instructions or "")):
        s = m.group(1).strip()
        if len(s) < 4:
            continue
        items.append({"exact_text": s, "surface": None, "priority": "story_critical",
                      "required_legibility": True})
    if not items:
        return {"mode": "none", "items": []}
    return {"mode": "required", "items": items}


def import_all(records, library):
    shots, findings = [], []
    for rec in records:
        si = rec.get("source_input") or {}
        shot, f = import_record(rec, library,
                                scene_text=str(si.get("scene_fountain_text") or ""))
        shots.append(shot)
        findings.append(f)
    return shots, findings
