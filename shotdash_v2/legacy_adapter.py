"""Adapter from Shotdash's legacy board rows to prompt-system v2.

This module is deliberately library-only.  A board row is converted into the
archived-record shape accepted by :func:`historical_import.import_record`, and
then compiled through the same deterministic compiler used by the historical
dry run.  Stored board prompts and curated descriptions are not compile input:
the verbatim instructions are the sole shot text authority.

Public API
----------
``load_library(heroes_json_path)``
    Read legacy hero JSON and return ``{legacy_id: asset_revision}``.

``board_row_to_record(row, library=None)``
    Convert one CSV/dict board row to an importer record.  When a library is
    supplied, ``hero_tags`` are resolved by display name to legacy IDs.

``compile_board_row(row, library, scene_text="", style=None, model=None,
quality=None)``
    Import and compile one board row, returning the compiler result augmented
    with adapter-level readiness, blocked/review reasons, and binding findings.

No work is performed at import time and this module never imports the live
application.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import assets as A
from . import historical_import as H
from . import prompt_compiler as C
from .asset_resolver import normalize


# These are the open migration issues reported by the dry-run driver.  They
# affect readiness only when the affected asset is actually bound in this shot.
READINESS_ISSUES = frozenset({
    "no_visual_facts_extracted",
    "variant_has_no_visual_facts",
    "variant_no_scene_applicability",
    "unclassified_clauses",
})
NON_BLOCKING_ISSUES = frozenset({"verbose_prose_trimmed"})

_WS = re.compile(r"\s+")


def load_library(heroes_json_path):
    """Load legacy heroes as proposed v2 revisions.

    The conversion is exactly the same asset conversion used by
    ``prompt_v2_dryrun.load_library``.  Review items are intentionally not
    returned by this API; they are derivable from each revision and are joined
    to a shot only after a binding has been accepted.
    """
    source = str(heroes_json_path)
    heroes = json.loads(Path(heroes_json_path).read_text(encoding="utf-8"))
    library = {}
    for hero in heroes:
        revision, _review = A.asset_revision_from_legacy_hero(hero, source=source)
        # The dry-run uses the legacy JSON id as its lookup key.  Keep that
        # convention because historical_import resolves canon_text_sources by
        # legacy hero id, while the revision itself carries asset_id=legacy_*.
        library[hero["id"]] = revision
    return library


def _row_value(row, key, default=""):
    value = row.get(key, default) if hasattr(row, "get") else default
    return default if value is None else value


def _text(value):
    return str(value or "").strip()


def _characters(value):
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if value is None:
        return []
    return [str(part).strip() for part in value if str(part).strip()]


def _record_id(row):
    explicit = _text(_row_value(row, "record_id"))
    if explicit:
        return explicit
    fields = (
        _text(_row_value(row, "scene_number")),
        _text(_row_value(row, "shot_number")),
        _text(_row_value(row, "generation_number")),
    )
    token = ":".join(part or "_" for part in fields)
    return "board:%s" % token


def _library_entries(library):
    """Return ``(lookup_key, revision)`` pairs in deterministic order."""
    if not library:
        return []
    return sorted(
        ((str(key), value) for key, value in library.items()
         if isinstance(value, dict)),
        key=lambda item: item[0],
    )


def _legacy_id(key, revision):
    provenance = revision.get("provenance") or {}
    return str(provenance.get("legacy_id") or key)


def _tag_asset(tag, library):
    """Resolve one display-name tag without fuzzy or semantic substitution."""
    wanted = normalize(tag)
    if not wanted:
        return None
    matches = []
    for key, revision in _library_entries(library):
        names = [revision.get("name")] + list(revision.get("aliases") or [])
        if any(normalize(name) == wanted for name in names if name):
            matches.append((key, revision))
    if len(matches) != 1:
        return None
    return matches[0]


def board_row_to_record(row, library=None):
    """Convert a legacy board row to an ``import_record`` input mapping.

    ``verbatim_instructions`` is copied to ``source_input`` and characters
    are converted from the board's comma-separated representation to a list.
    Hero tags are display names, so they are matched against asset names and
    aliases only; unresolved or ambiguous tags are not guessed into another
    asset.  In particular, the row's ``prompt`` and ``curated_description``
    are intentionally omitted.
    """
    record_id = _record_id(row)
    location = _text(_row_value(row, "location"))
    instructions = _text(_row_value(row, "verbatim_instructions"))
    fountain_text = _text(_row_value(row, "fountain_text"))
    scene_number = _row_value(row, "scene_number", None)

    source_input = {
        "setup_instructions_verbatim": instructions,
        "characters": _characters(_row_value(row, "characters")),
        "scene_location": location,
        "scene_heading": location or None,
        "lens": _text(_row_value(row, "lens")),
        "scene_fountain_text": fountain_text,
    }

    canon_text_sources = []
    seen_ids = set()
    tags = _characters(_row_value(row, "hero_tags"))
    for tag in tags:
        resolved = _tag_asset(tag, library)
        if resolved is None:
            continue
        key, revision = resolved
        hero_id = _legacy_id(key, revision)
        if hero_id in seen_ids:
            continue
        seen_ids.add(hero_id)
        canon_text_sources.append({
            "hero_id": hero_id,
            "name": str(revision.get("name") or tag),
            "type": revision.get("kind"),
        })

    return {
        "record_id": record_id,
        "scene_id": scene_number,
        "status": _text(_row_value(row, "status")),
        "source_input": source_input,
        "canon_text_sources": canon_text_sources,
    }


def _normalised_import_library(library):
    """Add legacy-id aliases so callers may key a library either way."""
    result = dict(library or {})
    for key, revision in _library_entries(library):
        legacy_id = _legacy_id(key, revision)
        result.setdefault(legacy_id, revision)
        asset_id = revision.get("asset_id")
        if asset_id:
            result.setdefault(str(asset_id), revision)
    return result


def _asset_review_reasons(asset):
    """Reconstruct the review labels emitted by asset conversion."""
    reasons = []
    core = asset.get("visual_core") or {}
    if not any(core.get(field) for field in A.VISUAL_FIELDS):
        reasons.append("no_visual_facts_extracted")
    if asset.get("unreconciled"):
        reasons.append("unclassified_clauses")
    for variant in asset.get("variants") or []:
        vcore = variant.get("visual_core") or {}
        if not any(vcore.get(field) for field in A.VISUAL_FIELDS):
            reasons.append("variant_has_no_visual_facts")
        applies = variant.get("applies") or {}
        if applies.get("scene_start") is None:
            reasons.append("variant_no_scene_applicability")
    if asset.get("kind") in ("prop", "location") \
            and len(str(asset.get("narrative_context") or "")) > 400:
        reasons.append("verbose_prose_trimmed")
    return reasons


def _bound_assets(shot, library):
    by_id = {}
    for _key, asset in _library_entries(library):
        if asset.get("asset_id"):
            by_id[str(asset["asset_id"])] = asset
        if asset.get("entity_id"):
            by_id[str(asset["entity_id"])] = asset
    return {
        binding.get("entity_id"): by_id.get(str(binding.get("asset_id")))
        for binding in (shot.get("asset_bindings") or [])
        if isinstance(binding, dict) and binding.get("entity_id")
    }


def compile_board_row(row, library, scene_text="", style=None,
                      model=None, quality=None):
    """Import and deterministically compile one board row.

    Explicit ``model``/``quality`` arguments take precedence.  When omitted,
    the corresponding board-row values are used if present, followed by values
    already present in ``style``.  The result contains the compiler result and
    adapter-level ``review_reasons``, ``blocked_reasons``, and
    ``binding_findings`` fields.
    """
    import_library = _normalised_import_library(library)
    # Resolve display-name tags against the caller's original key set.  The
    # importer gets a compatibility-expanded view below, but using that view
    # here would make each revision appear twice (legacy id and asset id) and
    # turn an otherwise exact tag into a false ambiguity.
    record = board_row_to_record(row, library)
    source_input = record["source_input"]
    scene_source = _text(scene_text) or source_input.get("scene_fountain_text", "")
    shot, findings = H.import_record(record, import_library, scene_text=scene_source)

    ratio = _text(_row_value(row, "aspect_ratio")) or _text(_row_value(row, "ratio"))
    if ratio:
        shot["aspect_ratio"] = ratio

    resolved = {}
    for binding in shot.get("asset_bindings") or []:
        if not isinstance(binding, dict):
            continue
        asset_id = str(binding.get("asset_id") or "")
        asset = next((a for _key, a in _library_entries(import_library)
                      if str(a.get("asset_id") or "") == asset_id), None)
        if asset is not None:
            resolved[binding["entity_id"]] = asset

    project_style = dict(style or {})
    selected_model = model
    if selected_model is None:
        selected_model = (_text(_row_value(row, "model"))
                          or project_style.get("model") or None)
    if selected_model is not None:
        project_style["model"] = selected_model
    selected_quality = quality
    if selected_quality is None:
        selected_quality = (_text(_row_value(row, "quality"))
                            or project_style.get("quality") or None)

    compiled = C.compile_render_request(
        shot,
        resolved,
        project_style=project_style,
        model=selected_model,
        quality=selected_quality,
    )

    review_reasons = list(compiled["readiness"].get("review_reasons") or [])
    bound = _bound_assets(shot, import_library)
    for entity_id in sorted(bound):
        asset = bound[entity_id]
        if asset is None:
            continue
        for reason in _asset_review_reasons(asset):
            if reason in READINESS_ISSUES:
                review_reasons.append("asset_issue:%s:%s" %
                                      (asset.get("asset_id") or entity_id, reason))
            elif reason not in NON_BLOCKING_ISSUES:
                # Keep this branch explicit if the asset taxonomy grows: an
                # unknown open issue must never silently make a shot ready.
                review_reasons.append("asset_issue:%s:%s" %
                                      (asset.get("asset_id") or entity_id, reason))

    review_reasons = sorted(set(str(reason) for reason in review_reasons if str(reason)))
    blocked_reasons = sorted(set(
        str(error) for error in (compiled["validation"].get("errors") or [])
        if str(error)
    ))
    if blocked_reasons:
        state = "blocked"
    elif review_reasons:
        state = "review_required"
    else:
        state = "ready_to_render"

    compiled["readiness"] = dict(compiled["readiness"])
    compiled["readiness"]["review_reasons"] = review_reasons
    compiled["readiness"]["state"] = state
    compiled["review_reasons"] = review_reasons
    compiled["blocked_reasons"] = blocked_reasons
    compiled["binding_findings"] = findings["binding_findings"]
    compiled["import_findings"] = findings
    return compiled


__all__ = ["load_library", "board_row_to_record", "compile_board_row"]
