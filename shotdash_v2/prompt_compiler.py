"""Deterministic render-prompt compiler (spec 7).

Pure and total: no model call, no clock, no filesystem access, no randomness,
no network. The same inputs always produce a byte-identical prompt and hash,
which is what makes previews, fingerprints and diffs meaningful.

Assembly order (spec 7)::

    1 output layout and the chosen instant
    2 framing, camera position and subject placement
    3 visible action, identities and reflection relationships
    4 relevant appearance, current wardrobe and condition
    5 visible prop and location attributes, including scene state
    6 motivated scene lighting, then compatible house style
    7 text policy and narrow output constraints

Two hard refusals enforce the separation this whole system exists for:

* a shot revision carrying a stored legacy ``prompt`` is refused — stored
  prompts may never take precedence over a fresh compile (spec 8); and
* an asset record that is not a v2 revision (i.e. still an unrestricted legacy
  description) is refused, rather than sampled for text (spec 7).

Assets are read only through ``assets.visual_view``, so ``narrative_context``
cannot reach a render prompt even when a caller passes whole records.
"""

from __future__ import annotations

import re

from . import provider_capabilities as _caps
from .assets import KINDS, VISUAL_LIGHTING, is_render_safe_fact, visual_view
from .schema import COMPILER_VERSION, SCHEMA_VERSION, obj_hash, text_hash

LAYOUT_SINGLE_FRAME = "single_frame"
LAYOUT_MULTI_PANEL = "multi_panel"
LAYOUTS = (LAYOUT_SINGLE_FRAME, LAYOUT_MULTI_PANEL)

SINGLE_FRAME_CLAUSE = (
    "One continuous cinematic image from one camera at one instant. No panels, "
    "montage, contact sheet, split screen or inset images."
)

# Only appended when text_policy.mode == "none"; it deliberately does NOT
# forbid incidental real-world markings the shot may need (spec 7.2).
TEXT_NONE_CLAUSE = (
    "Do not add captions, subtitles, titles, labels or watermark overlays; "
    "any markings already part of the depicted objects stay as they are."
)
TEXT_REQUIRED_CLAUSE = (
    "Do not add any overlay, caption or watermark text beyond the listed items."
)

WORD_TARGET_SIMPLE = (120, 250)
WORD_WARN = 400
WORD_JUSTIFY = 600

_PRESENCES = ("in_frame", "reflection", "partial", "offscreen")

# A "then" chain is a sequence, not an instant. A "one instant" prefix does not
# resolve contradictory content underneath it (review, 11 Oct, finding 4).
SEQUENCE_RE = re.compile(r",?\s+(?:and\s+)?then\s+", re.I)

_SETTING_TAIL_RE = re.compile(
    r"\s*[-\u2013\u2014]\s*(?:DAY|NIGHT|DAWN|DUSK|MORNING|EVENING|AFTERNOON|"
    r"CONTINUOUS|LATER|MOMENTS LATER|MAGIC HOUR|GOLDEN HOUR)\s*$", re.I)
_SETTING_HEAD_RE = re.compile(r"^(?:INT|EXT)\.?\s*", re.I)


def setting_sentence(setting):
    """Structured location + time of day.

    Removing narrative biographies must not remove the setting information a
    storyboard needs for continuity (review, 11 Oct, finding 6).
    """
    if not isinstance(setting, dict):
        return ""
    loc = str(setting.get("scene_location") or setting.get("scene_heading") or "").strip()
    loc = _SETTING_TAIL_RE.sub("", _SETTING_HEAD_RE.sub("", loc)).strip(" .-")
    loc = re.sub(r"\s+[-\u2013\u2014]\s+", ", ", loc).lower()
    ie = str(setting.get("interior_exterior") or "").upper()
    head = "interior" if ie == "INT" else "exterior" if ie == "EXT" else ""
    parts = [p for p in (head, loc) if p]
    if not parts:
        return ""
    phrase = " ".join(parts)
    tod = str(setting.get("time_of_day") or "").strip().lower()
    if tod and tod not in phrase:
        phrase += ", " + tod
    return _sentence("Setting " + phrase)


def _sentence(s):
    s = re.sub(r"\s+", " ", str(s or "")).strip(" ,;")
    if not s:
        return ""
    return s[0].upper() + s[1:] + ("" if s.endswith(".") else ".")


def _join(words):
    words = [w for w in words if w]
    if not words:
        return ""
    if len(words) == 1:
        return words[0]
    return ", ".join(words[:-1]) + " and " + words[-1]


def _typed_asset(asset, entity_id, errors):
    """Refuse anything that is not a v2 asset revision (typed allowlist)."""
    if not isinstance(asset, dict):
        errors.append("no_matching_asset: %s has no asset record" % entity_id)
        return None
    if int(asset.get("schema_version") or 0) != SCHEMA_VERSION:
        errors.append("legacy_asset_rejected: %s is not a v2 asset revision "
                      "(unrestricted legacy description is not a compile input)" % entity_id)
        return None
    if "visual_core" not in asset:
        errors.append("legacy_asset_rejected: %s has no typed visual_core" % entity_id)
        return None
    return asset


def _strip_lead_the(name):
    s = str(name or "").strip()
    return re.sub(r"^the\s+", "", s, flags=re.I) or s


def _entity_sentence(ent, asset):
    """Describe the entity's presence/action. Empty when there is nothing to
    say beyond its name — a bare asset name is not a render instruction."""
    eid = ent.get("entity_id")
    name = (ent.get("name") or (asset or {}).get("name") or str(eid)).strip()
    presence = (ent.get("presence") or "in_frame").strip().lower()
    desc = (ent.get("depiction") or "").strip().rstrip(".")
    age = (ent.get("apparent_age") or "").strip()
    note = str(ent.get("physical_presence_note") or "").strip().rstrip(".")
    occlusion = str(ent.get("occlusion") or "").strip().rstrip(".")
    if not (desc or age or note or occlusion or presence != "in_frame"):
        return ""
    who = name + ((", a " + age) if age else "")
    if presence == "reflection":
        surface = (ent.get("reflection_surface") or "mirror").strip()
        base = "%s appears only as a reflection in the %s" % (who, surface)
        if note:
            base += ", " + note
    elif presence == "partial":
        base = "%s is partly visible" % who
        if occlusion:
            base += ", " + occlusion
    else:
        base = who
    if desc:
        base += (", " if presence in ("reflection", "partial") else " ") + desc
    return _sentence(base)


def _appearance_sentence(asset, kind_hint, lead_name=None):
    """(sentence, rejected_facts). Every fact is re-validated here, so a leaky
    extraction cannot reach a prompt (spec 7)."""
    view = visual_view(asset)
    safe, rejected = [], []

    def take(values, transform=None):
        for v in values:
            s = str(v).strip()
            if not s:
                continue
            if is_render_safe_fact(s):
                safe.append(transform(s) if transform else s)
            else:
                rejected.append(s)

    if kind_hint == "prop":
        take(view["materials"])
        take(view["geometry"])
        take(view["distinguishing_marks"])
    elif kind_hint == "location":
        take(view["geometry"])
        take(view["materials"])
    else:
        wardrobe = [w for w in view["wardrobe"][:6] if is_render_safe_fact(w)]
        rejected.extend(w for w in view["wardrobe"][:6] if not is_render_safe_fact(w))
        if wardrobe:
            safe.append("wearing " + _join(wardrobe))
        take(view["physical"][:1])
        take(view["distinguishing_marks"][:1])
    if not safe:
        return "", rejected
    name = _strip_lead_the(lead_name or asset.get("name") or "")
    lead = (name + ": ") if name else ""
    return _sentence(lead + "; ".join(safe)), rejected


def compile_render_request(shot, resolved_assets, project_style=None,
                           capabilities=None, model=None, quality=None):
    """Compile one shot revision into an immutable render request.

    Returns a dict with ``prompt``, ``prompt_hash``, ``request_spec``,
    ``reference_manifest``, ``dependency_hashes``, ``request_fingerprint``,
    ``compiler_version`` and a ``validation`` report (blocking errors and
    non-blocking warnings).
    """
    caps = capabilities or _caps
    style = dict(project_style or {})
    assets_by_id = dict(resolved_assets or {})
    errors, warnings, infos = [], [], []
    suspect_facts = []

    if not isinstance(shot, dict):
        raise TypeError("shot revision must be a mapping")

    # -- spec 8: a stored prompt is never an implicit authority -------------
    if (shot.get("prompt") or "").strip():
        errors.append("stale_prompt_present: shot revision carries a stored prompt; "
                      "compile never defers to a stored prompt (spec 8)")

    layout = (shot.get("layout") or LAYOUT_SINGLE_FRAME).strip()
    if layout not in LAYOUTS:
        errors.append("layout_unknown: %r is not one of %s" % (layout, ", ".join(LAYOUTS)))
    elif layout == LAYOUT_MULTI_PANEL:
        errors.append("layout_multi_panel_requires_explicit_mode: a multi-panel output "
                      "is only legal in an explicit layout mode (spec 3.1)")

    # -- an instant is one instant; a sequence is not an instant (spec 3.1) --
    instant_text = str(shot.get("instant") or "").strip()
    if SEQUENCE_RE.search(instant_text):
        errors.append("instant_contains_sequence: the chosen instant still chains "
                      "actions (%r); split it into keyframes and render them "
                      "separately" % instant_text[:90])

    # -- an object the shot acts on must resolve to a real asset ------------
    for req in (shot.get("missing_assets") or []):
        req = str(req).strip()
        if req:
            errors.append("required_entity_unmatched: %s has no canon asset; the shot "
                          "stops for a missing asset rather than being substituted "
                          "with a different entity (spec 5, 11.5)" % req)

    critical = set(shot.get("critical_requirements") or [])
    for req in (shot.get("unbound_requirements") or []):
        if req in critical:
            errors.append("required_entity_unbound: %s is critical but has no "
                          "resolved binding; a library candidate is not a binding" % req)
    for req in (shot.get("requirement_inventory") or []):
        if req.get("critical") is True and req.get("status") != "bound":
            errors.append("required_entity_unresolved: %s" % req.get("requirement"))

    model = style.get("model") or model or ""
    quality = quality if quality is not None else style.get("quality")

    # -- bindings and visible entities --------------------------------------
    bindings = [b for b in (shot.get("asset_bindings") or []) if isinstance(b, dict)]
    by_entity = {}
    for b in bindings:
        eid = b.get("entity_id")
        if eid is not None:
            by_entity.setdefault(eid, b)

    entities = [e for e in (shot.get("visible_entities") or []) if isinstance(e, dict)]
    # A recorded status is not a binding. Recheck the explicit relationship
    # against the actual supplied asset, even if summary lists were cleared.
    entities_by_id = {e.get("entity_id"): e for e in entities}
    for req in shot.get("requirement_inventory") or []:
        if req.get("status") != "bound":
            continue
        eid, rid = req.get("entity_id"), req.get("requirement_id")
        ent, binding = entities_by_id.get(eid), by_entity.get(eid)
        asset = assets_by_id.get(eid)
        expected = req.get("expected") or {}
        kind = req.get("parent_kind", "prop" if req.get("kind") == "prop_detail" else req.get("kind"))
        linked = (rid and ent and binding and isinstance(asset, dict)
                  and rid in ent.get("requirement_ids", [])
                  and rid in binding.get("requirement_ids", [])
                  and (ent.get("presence") or "in_frame") in _PRESENCES[:-1]
                  and (binding.get("visibility") or "in_frame") != "offscreen"
                  and req.get("asset_id")
                  == ent.get("asset_id") == binding.get("asset_id") == asset.get("asset_id")
                  and expected.get("requirement_id") == rid
                  and expected.get("kind") == kind
                  and expected.get("name_terms") == req.get("terms")
                  and expected.get("name_terms"))
        if not linked:
            errors.append("requirement_binding_invalid: %s lacks a complete requirement-to-entity-to-asset link"
                          % req.get("requirement"))
        else:
            for err in _binding_errors(asset, expected, shot):
                errors.append("%s (requirement %s)" % (err, rid))
    visible_ids = {e.get("entity_id") for e in entities
                   if (e.get("presence") or "in_frame").lower() != "offscreen"}
    for eid in by_entity:
        if eid not in visible_ids:
            # Spec 3.2 / 4.3: background narrative entities never compile.
            infos.append("binding_not_visible:%s" % eid)

    used_assets = {}
    appearance_lines, prop_lines, loc_lines = [], [], []
    for ent in entities:
        eid = ent.get("entity_id")
        presence = (ent.get("presence") or "in_frame").strip().lower()
        if presence not in _PRESENCES:
            errors.append("presence_unknown: %r for entity %s" % (presence, eid))
            continue
        if presence == "offscreen":
            continue
        expected = ent.get("expected") or {}
        binding = by_entity.get(eid)
        if binding is None:
            # A visible entity that names what it needs but has no resolved
            # asset is a blocking gap, not a note (spec 5, 11.5): it goes to
            # the review queue instead of being drawn from a near neighbour.
            if expected:
                errors.append("no_matching_asset: %s has no resolved asset for the "
                              "required %s%s" % (eid, expected.get("kind") or "entity",
                                                 (" (" + ", ".join(
                                                     expected.get("name_terms") or []) + ")")
                                                 if expected.get("name_terms") else ""))
            else:
                warnings.append("visible_entity_unbound: %s is visible but has no asset "
                                "binding" % eid)
            continue
        if (binding.get("visibility") or "in_frame").strip().lower() == "offscreen":
            infos.append("binding_marked_offscreen:%s" % eid)
            continue
        asset = _typed_asset(assets_by_id.get(eid), eid, errors)
        if asset is None:
            continue
        used_assets[eid] = (asset, binding.get("variant_id"))
        for err in _binding_errors(asset, expected, shot):
            errors.append("%s (entity %s)" % (err, eid))
        sent = _entity_sentence(ent, asset)
        if sent:
            appearance_lines.append(sent)
        kind = expected.get("kind") or asset.get("kind")
        line, rejected = _appearance_sentence(
            asset, kind, lead_name=(ent.get("name") or asset.get("name")))
        for r in rejected:
            # Held out of the prompt, but never silently dropped: a keyword rule
            # is not a definition of visual truth, so the fact is flagged for
            # correction and the shot goes to review (review, 11 Oct, answer 1).
            suspect_facts.append({"entity_id": eid, "fact": r})
        if line:
            (prop_lines if kind == "prop" else
             loc_lines if kind == "location" else appearance_lines).append(line)

    # -- scene state overrides are current *visual* facts -------------------
    state_lines = []
    state = shot.get("scene_state") or {}
    for key in ("weather", "time_of_day"):
        if state.get(key):
            state_lines.append("%s" % str(state[key]).strip())
    for key in ("damage", "wounds", "wardrobe_overrides"):
        vals = [str(v).strip() for v in (state.get(key) or []) if str(v).strip()]
        if vals:
            state_lines.append("%s: %s" % (key.replace("_", " "), _join(vals)))

    # -- spec 7 assembly order ---------------------------------------------
    parts = []
    if layout == LAYOUT_SINGLE_FRAME:
        parts.append(SINGLE_FRAME_CLAUSE)

    framing = (shot.get("framing") or "").strip()
    cam = shot.get("camera") or {}
    lens_mm = shot.get("lens_mm")
    cam_bits = []
    if framing:
        cam_bits.append(framing)
    if lens_mm:
        try:
            cam_bits.append("%gmm lens" % float(lens_mm))
        except (TypeError, ValueError):
            errors.append("lens_not_numeric: %r" % (lens_mm,))
    if cam.get("view_direction"):
        cam_bits.append("looking " + str(cam["view_direction"]).strip())
    if cam.get("position"):
        cam_bits.append("camera " + str(cam["position"]).strip())
    if cam.get("height"):
        cam_bits.append("camera height " + str(cam["height"]).strip())
    if cam_bits:
        parts.append(_sentence(_join(cam_bits)))

    set_text = setting_sentence(shot.get("setting") or {})
    if set_text:
        parts.append(set_text)

    instant = (shot.get("instant") or "").strip()
    if instant:
        parts.append(_sentence(instant))
    elif (shot.get("beat") or "").strip():
        parts.append(_sentence(str(shot["beat"]).strip()))

    parts.extend(p for p in appearance_lines if p)
    parts.extend(p for p in prop_lines if p)
    parts.extend(p for p in loc_lines if p)
    if state_lines:
        _seen = re.sub(r"\s+", " ", " ".join(parts)).lower()
        state_lines = [s for s in state_lines
                       if re.sub(r"\s+", " ", s).lower() not in _seen]
        if state_lines:
            parts.append(_sentence(_join(state_lines)))

    # -- lighting: scene state resolves it; asset identity is only a fallback -
    # Two incompatible lighting instructions are never concatenated, and a
    # clause already carried by the instant is not repeated.
    shot_light = shot.get("lighting") or {}
    if isinstance(shot_light, dict):
        shot_light = [str(shot_light[k]).strip() for k in ("motivated", "source", "quality")
                      if shot_light.get(k)]
    else:
        shot_light = [str(shot_light).strip()] if str(shot_light).strip() else []
    asset_light = []
    for eid in sorted(used_assets):
        a, _v = used_assets[eid]
        asset_light.extend(str(x).strip() for x in (a.get(VISUAL_LIGHTING) or [])
                           if str(x).strip())
    state_light = [str(x).strip() for x in
                   ((state.get("lighting") or []) if isinstance(state, dict) else [])
                   if str(x).strip()]
    if state_light:
        light_bits, lighting_source = state_light, "scene_state"
    elif shot_light:
        light_bits, lighting_source = shot_light, "shot"
    elif asset_light:
        light_bits, lighting_source = asset_light[:2], "asset_fallback"
    else:
        light_bits, lighting_source = [], "none"
    _so_far = re.sub(r"\s+", " ", " ".join(parts)).lower()
    light_bits = [b for b in light_bits
                  if re.sub(r"\s+", " ", b).lower() not in _so_far]
    if light_bits:
        parts.append(_sentence(_join(light_bits)))
    look = (style.get("look") or "").strip()
    if look:
        parts.append(_sentence(look))

    # -- text policy --------------------------------------------------------
    tp = shot.get("text_policy") or {}
    mode = str(tp.get("mode") or "none").strip().lower()
    items = [i for i in (tp.get("items") or []) if isinstance(i, dict)]
    if mode == "none":
        if items:
            warnings.append("text_policy_items_ignored: mode is 'none' but %d text "
                            "item(s) were listed" % len(items))
        parts.append(TEXT_NONE_CLAUSE)
    elif mode == "required":
        if not items:
            errors.append("text_required_empty: text_policy.mode is 'required' with no items")
        strs = []
        for it in items:
            exact = str(it.get("exact_text") or "").strip()
            if not exact:
                errors.append("text_item_missing_exact: a text item has no exact_text")
                continue
            surface = str(it.get("surface") or "").strip()
            leg = "" if it.get("required_legibility", True) is False else " clearly legible"
            strs.append('"%s"%s%s' % (exact, (" on the " + surface) if surface else "", leg))
            if str(it.get("priority") or "").strip().lower() == "story_critical":
                warnings.append("story_critical_text: %r must be routed to review or a "
                                "deliberate typography pass" % exact)
        if strs:
            parts.append(_sentence("Depict the physical text " + "; ".join(strs)
                                   + ". " + TEXT_REQUIRED_CLAUSE))
    else:
        errors.append("text_policy_mode_unknown: %r" % mode)

    # -- aspect ratio -> a declared output size -----------------------------
    ratio = (shot.get("aspect_ratio") or style.get("aspect_ratio") or "").strip()
    size, exact = (caps.map_aspect_to_size(model, ratio) if ratio else (None, False))
    if ratio and size is None:
        errors.append("output_size_undeclared: no output size is declared for model %r "
                      "at %r" % (model, ratio))
    elif ratio and not exact:
        warnings.append("aspect_not_exact: %r is not a declared output shape for %s; "
                        "requested %s renders at %s" % (ratio, model, ratio, size))
    if ratio:
        parts.append(_sentence("Scope %s" % ratio if ratio.startswith("2.3") else
                               "Aspect ratio %s" % ratio))

    prompt = re.sub(r"\s+", " ", " ".join(p for p in parts if p)).strip()
    word_count = len(prompt.split())
    if word_count > WORD_JUSTIFY and not (shot.get("word_budget_justification") or "").strip():
        errors.append("word_budget_justification_required: %d words > %d with no recorded "
                      "justification" % (word_count, WORD_JUSTIFY))
    elif word_count > WORD_WARN:
        warnings.append("word_budget_warning: %d words > %d editorial budget"
                        % (word_count, WORD_WARN))
    elif (word_count < WORD_TARGET_SIMPLE[0]
          and len(entities) >= 1 and not (shot.get("critical_requirements") or [])):
        infos.append("prompt_below_target: %d words < %d" % (word_count, WORD_TARGET_SIMPLE[0]))

    # -- references ---------------------------------------------------------
    ref_policy = str(shot.get("reference_policy") or "text_only").strip().lower()
    manifest = []
    for order, b in enumerate(bindings):
        if (b.get("visibility") or "in_frame").strip().lower() == "offscreen":
            continue
        r = b.get("reference")
        if isinstance(r, dict) and (r.get("image_id") or r.get("sha256")):
            manifest.append({
                "order": order,
                "entity_id": b.get("entity_id"),
                "image_id": r.get("image_id"),
                "sha256": r.get("sha256"),
                "role": r.get("role") or "identity",
                "applicability": r.get("applicability"),
            })
    if ref_policy == "reference_conditioned":
        if not manifest:
            errors.append("references_required_but_empty: reference_policy is "
                          "reference_conditioned with no resolved references")
        if model and not caps.supports_references(model):
            errors.append("reference_required_unsupported: %s declares no reference-image "
                          "support; this shot must stop with a capability error" % model)
        op_errors = caps.validate_operation(model, _caps.REFERENCE_CONDITIONED,
                                            len(manifest)) if model else \
            ["model_missing: no model to validate references against"]
        errors.extend(op_errors)
    elif ref_policy == "source_frame_edit":
        if not manifest:
            errors.append("source_frame_missing: source_frame_edit needs exactly one source "
                          "frame and none were supplied")
        elif len(manifest) != 1:
            errors.append("source_frame_count: source_frame_edit takes exactly one source "
                          "frame, %d given" % len(manifest))
    elif ref_policy == "text_only":
        if manifest:
            infos.append("text_only_mode: %d reference(s) resolved but the shot declares "
                         "text_only, so they are not transported" % len(manifest))
            manifest = []
    else:
        errors.append("reference_policy_unknown: %r" % ref_policy)

    if model:
        ses, sws = caps.validate_settings(model, quality=quality, size=size,
                                          reference_count=len(manifest))
        errors.extend(e for e in ses if e not in errors)
        warnings.extend(w for w in sws if w not in warnings)

    # -- suspect facts are flagged for correction, never dropped in silence ---
    for sf in suspect_facts:
        warnings.append("suspect_fact_flagged: %s (entity %s) — held out of the "
                        "prompt; a keyword rule is not a definition of visual "
                        "truth, so a reviewer confirms or corrects it"
                        % (sf["fact"][:70], sf["entity_id"]))

    # -- readiness: compiled / validated / review_required / blocked ---------
    review_reasons = []
    if (shot.get("requirement_extraction_uncertain")
            or any(r.get("status") == "review_required"
                   for r in (shot.get("requirement_inventory") or []))):
        review_reasons.append("frame_requirement_extraction_uncertain")
    if suspect_facts:
        review_reasons.append("suspect_visual_fact")
    if shot.get("sequence_split"):
        review_reasons.append("sequence_split_into_keyframes")
    review_reasons.extend(str(r) for r in (shot.get("import_review_reasons") or []) if str(r))
    for eid in sorted(used_assets):
        a, _v = used_assets[eid]
        req_attrs = [x for x in (a.get("required_attributes") or []) if x]
        if not req_attrs:
            continue
        view_have = " ".join(
            str(v) for f in ("physical", "materials", "geometry",
                             "distinguishing_marks", "wardrobe")
            for v in (visual_view(a).get(f) or [])).lower()
        for ra in req_attrs:
            attr = str((ra or {}).get("attribute") if isinstance(ra, dict) else ra).strip()
            if attr and attr.lower() not in view_have:
                review_reasons.append("required_attribute_missing:%s:%s" % (eid, attr))
    readiness = {
        "compiled": True,
        "validated": not errors,
        "review_reasons": sorted(set(review_reasons)),
        "state": ("blocked" if errors else
                  "review_required" if review_reasons else "ready_to_render"),
        "note": ("compiled = a prompt was produced; validated = no blocking error; "
                 "ready_to_render = validated with no review reason outstanding"),
    }

    # -- dependency hashes / fingerprint ------------------------------------
    asset_hashes, variant_ids = {}, {}
    for eid in sorted(used_assets):
        asset, variant_id = used_assets[eid]
        asset_hashes[eid] = obj_hash({"asset_id": asset.get("asset_id"),
                                      "kind": asset.get("kind"),
                                      "visual": visual_view(asset, variant_id)})
        variant_ids[eid] = variant_id
    dependency_hashes = {
        "shot_revision": obj_hash({k: v for k, v in shot.items()
                                   if k not in ("prompt",) and k != "written_at"}),
        "assets": asset_hashes,
        "asset_variants": variant_ids,
        "project_style": obj_hash({k: style.get(k) for k in
                                   ("look", "aspect_ratio", "model", "quality")}),
        "compiler_version": COMPILER_VERSION,
        "references": [r.get("sha256") or r.get("image_id") for r in manifest],
        "provider": {"model": model, "quality": quality},
        "output_size": size,
    }
    request_fingerprint = obj_hash({"deps": dependency_hashes, "prompt": prompt})

    request_spec = {
        "shot_uid": shot.get("shot_uid"),
        "shot_revision": shot.get("revision"),
        "scene_id": shot.get("scene_id"),
        "screenplay_revision": shot.get("screenplay_revision"),
        "timeline_id": shot.get("timeline_id"),
        "source_record_id": shot.get("source_record_id"),
        "layout": layout,
        "framing": framing or None,
        "lens_mm": lens_mm,
        "setting": shot.get("setting") or {},
        "missing_assets": [str(m) for m in (shot.get("missing_assets") or [])],
        "camera": cam,
        "visible_entities": [{k: e.get(k) for k in
                              ("entity_id", "presence", "apparent_age", "depiction")}
                             for e in entities],
        "asset_bindings": [{"entity_id": b.get("entity_id"),
                            "variant_id": b.get("variant_id"),
                            "visibility": b.get("visibility")} for b in bindings],
        "text_policy": {"mode": mode, "items": items},
        "aspect_ratio": ratio or None,
        "output_size": size,
        "reference_policy": ref_policy,
        "critical_requirements": list(shot.get("critical_requirements") or []),
        "word_count": word_count,
        "provider": {"model": model, "quality": quality},
    }

    # -- two records: immutable provenance, and render-content fingerprint ----
    # Narrative-only edits change the snapshot's source hashes but not the
    # render fingerprint, so provenance is never lost and previews are not
    # invalidated for nothing (review, 11 Oct, answer 3).
    provenance_snapshot = {
        "shot_uid": shot.get("shot_uid"),
        "shot_revision": shot.get("revision"),
        "setup_id": shot.get("setup_id"),
        "keyframe_index": shot.get("keyframe_index"),
        "source_record_id": shot.get("source_record_id"),
        "scene_id": shot.get("scene_id"),
        "screenplay_revision": shot.get("screenplay_revision"),
        "timeline_id": shot.get("timeline_id"),
        "legacy_prompt_sha256": shot.get("legacy_prompt_sha256"),
        "asset_source_revisions": {
            eid: {"asset_id": a.get("asset_id"),
                  "source": (a.get("provenance") or {}).get("source"),
                  "legacy_id": (a.get("provenance") or {}).get("legacy_id"),
                  "legacy_description_sha256":
                      (a.get("provenance") or {}).get("legacy_description_sha256"),
                  "approval": (a.get("approval") or {}).get("state")}
            for eid, (a, _v) in sorted(used_assets.items())},
        "missing_assets": [str(m) for m in (shot.get("missing_assets") or [])],
        "compiler_version": COMPILER_VERSION,
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "compiler_version": COMPILER_VERSION,
        "prompt": prompt,
        "prompt_hash": text_hash(prompt),
        "word_count": word_count,
        "dependency_hashes": dependency_hashes,
        "request_fingerprint": request_fingerprint,
        "provenance_snapshot": provenance_snapshot,
        "provenance_hash": obj_hash(provenance_snapshot),
        "readiness": readiness,
        "lighting_source": lighting_source,
        "suspect_facts": suspect_facts,
        "request_spec": request_spec,
        "reference_manifest": manifest,
        "validation": {
            "errors": errors,
            "warnings": warnings,
            "infos": infos,
            "blocking": bool(errors),
        },
        "operation": (_caps.REFERENCE_CONDITIONED if ref_policy == "reference_conditioned"
                      else _caps.SOURCE_FRAME_EDIT if ref_policy == "source_frame_edit"
                      else _caps.TEXT_ONLY),
    }


def _binding_errors(asset, expected, shot):
    from .asset_resolver import check_binding

    return check_binding(asset, expected, timeline_id=shot.get("timeline_id"),
                         scene_order=shot.get("scene_order"))


def is_stale(compiled, current_dependency_hashes):
    """True when a preview/request is superseded by a dependency change (spec 8)."""
    return compiled.get("dependency_hashes") != current_dependency_hashes


def unified_prompt_diff(old_prompt, new_prompt, context=2):
    """Line-wrapped unified diff between two compiled prompts."""
    import difflib

    def wrap(text, width=76):
        out, line = [], ""
        for w in str(text or "").split():
            if len(line) + len(w) + 1 > width:
                out.append(line)
                line = w
            else:
                line = (line + " " + w).strip()
        if line:
            out.append(line)
        return out

    return "\n".join(difflib.unified_diff(
        wrap(old_prompt), wrap(new_prompt), fromfile="legacy", tofile="v2",
        lineterm="", n=context))
