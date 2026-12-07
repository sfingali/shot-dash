"""Full-path regression tests: historical record -> conversion -> compile.

The review's finding 1 was that the resolver had been tested on its own while
the COMPLETE historical-record conversion had not, which is how a blue rubber
ball still compiled into a dinosaur shot. Every test here therefore starts from
a real archived record and runs the whole path; none of them call the resolver
directly.

Fixtures are trimmed copies of the archived audit records and the assets they
bind, so the tests are portable and assert no incidental model prose.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from shotdash_v2 import assets as A  # noqa: E402
from shotdash_v2 import historical_import as H  # noqa: E402
from shotdash_v2 import prompt_compiler as C  # noqa: E402

HEROES = json.loads((REPO / "tests" / "fixtures" / "v2_legacy_heroes.json")
                    .read_text(encoding="utf-8"))
RECORDS = {r["record_id"]: r for r in
           json.loads((REPO / "tests" / "fixtures" / "v2_historical_records.json")
                      .read_text(encoding="utf-8"))}
LIB = {h["id"]: A.asset_revision_from_legacy_hero(h, source="fixture.json")[0]
       for h in HEROES}

STYLE = {
    "look": ("Desaturated palette, cool shadows. Photorealistic cinematic still "
             "from an indie horror film."),
    "aspect_ratio": "2.39:1",
    "model": "gpt-image-2",
    "quality": "medium",
}

DINOSAUR = "SD-20261008-0302"
THESIS = "SD-20261008-0330"
UNLOADING = "SD-20261008-0033"
DRIVEWAY = "SD-20261008-0019"
RECORDER = "SD-20261008-0117"
MIRROR = "SD-20261008-0083"
LODGE = "SD-20261008-0455"


def _import(rid):
    shot, findings = H.import_record(RECORDS[rid], LIB)
    lib = {b["entity_id"]: LIB[b["entity_id"].replace("legacy_", "")]
           for b in shot["asset_bindings"]}
    return shot, findings, lib


def _compile(rid):
    shot, findings, lib = _import(rid)
    return C.compile_render_request(shot, lib, STYLE), shot, findings


def _names(findings, status):
    return [b["name"] for b in findings["binding_findings"] if b["status"] == status]


# --------------------------------------------------------------------------
# 1. wrong assets must not pass validation
# --------------------------------------------------------------------------

def test_dinosaur_shot_rejects_ball_binding_and_records_the_missing_asset():
    res, shot, f = _compile(DINOSAUR)
    assert "Small Blue Rubber Ball" in _names(f, "rejected")
    assert "ball" not in res["prompt"].lower()
    assert "rubber" not in res["prompt"].lower()
    assert [m["requirement"] for m in f["missing_assets"]] == ["small dinosaur toy"]
    assert res["validation"]["blocking"] is True
    assert any(e.startswith("required_entity_unmatched") for e in res["validation"]["errors"])
    assert res["readiness"]["state"] == "blocked"


def _boot_record(instructions=None):
    # Trimmed verbatim source fields from archived SD-20261008-0038.
    return {
        "record_id": "SD-20261008-0038", "scene_id": "32",
        "source_input": {
            "setup_instructions_verbatim": instructions or (
                "A close-up of Ben's boot as he steps on a small dinosaur toy, "
                "the toy's bright colors contrasting with the room's muted tones."),
            "characters": "Ben", "lens": "85mm",
            "scene_heading": "INT. LODGE ROOM - CABIN - DAY",
            "scene_location": "INT. LODGE ROOM - CABIN - DAY",
        },
        "canon_text_sources": [
            {"hero_id": "hero_131", "name": "Ben — Cabin / Mechanic",
             "type": "character_variant"},
            {"hero_id": "hero_50", "name": "Small Blue Rubber Ball", "type": "prop"},
        ],
    }


def _compile_record(rec, library):
    shot, findings = H.import_record(rec, library)
    bound = {b["entity_id"]: library[b["entity_id"].replace("legacy_", "")]
             for b in shot["asset_bindings"]}
    return C.compile_render_request(shot, bound, STYLE), shot, findings


def test_boot_dinosaur_reproducer_is_critical_and_blocked():
    res, shot, findings = _compile_record(_boot_record(), LIB)
    assert shot["missing_assets"] == ["small dinosaur toy"]
    assert "small dinosaur toy" in shot["critical_requirements"]
    assert next(r for r in shot["requirement_inventory"]
                if r["requirement"] == "small dinosaur toy")["critical"] is True
    assert "Small Blue Rubber Ball" in _names(findings, "rejected")
    assert res["readiness"]["state"] == "blocked"


@pytest.mark.parametrize("action", ["steps on", "crushes", "kicks", "photographs",
                                    "holds", "bends down to pick up"])
@pytest.mark.parametrize("prefix", ["", "A close-up of "])
def test_frame_object_is_critical_independent_of_action_verb_and_focus(action, prefix):
    rec = _boot_record(f"{prefix}Ben as he {action} a small dinosaur toy.")
    res, shot, _ = _compile_record(rec, LIB)
    assert shot["missing_assets"] == ["small dinosaur toy"]
    assert res["readiness"]["state"] == "blocked"


@pytest.mark.parametrize("text", [
    "Ben looks toward the oddly shaped thing that might be a keepsake.",
    "Ben examines an unfamiliar gizmoid beside a mysterious flarn.",
])
def test_uncertain_requirement_extraction_requires_compiler_review(text):
    res, shot, _ = _compile_record(_boot_record(text), LIB)
    assert shot["requirement_extraction_uncertain"]
    assert all(i["mention"] and i["reason"] and i["source_span"] and i["evidence"]
               for i in shot["requirement_extraction_uncertain"])
    assert res["readiness"]["state"] != "ready_to_render"
    assert "frame_requirement_extraction_uncertain" in res["readiness"]["review_reasons"]
    # The compiler consumes uncertainty itself, not just the importer's notes.
    shot["import_review_reasons"] = []
    bound = {b["entity_id"]: LIB[b["entity_id"].replace("legacy_", "")]
             for b in shot["asset_bindings"]}
    reviewed = C.compile_render_request(shot, bound, STYLE)
    assert "frame_requirement_extraction_uncertain" in reviewed["readiness"]["review_reasons"]


def test_explicit_background_object_may_remain_incidental():
    rec = _boot_record("Ben stands beside a lamp in the background.")
    res, shot, _ = _compile_record(rec, LIB)
    assert shot["missing_assets"] == []
    assert [r["requirement"] for r in shot["incidental_objects"]] == ["lamp"]
    assert res["validation"]["blocking"] is False


def test_focus_on_background_object_still_requires_it():
    rec = _boot_record("The camera focuses on a small dinosaur toy in the background.")
    res, shot, _ = _compile_record(rec, LIB)
    assert shot["missing_assets"] == ["small dinosaur toy"]
    assert res["readiness"]["state"] == "blocked"


@pytest.mark.parametrize("named", [False, True])
def test_critical_candidate_requires_a_binding_not_just_library_membership(named):
    hero = {"id": "hero_test_dinosaur", "name": "Small Dinosaur Toy" if named
            else "small dinosaur toy", "type": "prop",
            "description": "Small plastic dinosaur toy."}
    asset, _ = A.asset_revision_from_legacy_hero(hero, source="test")
    library = dict(LIB, hero_test_dinosaur=asset)
    rec = _boot_record("Ben steps on the Small Dinosaur Toy." if named else None)
    res, shot, findings = _compile_record(rec, library)
    assert shot["missing_assets"] == []
    assert shot["unbound_requirements"]
    assert all(r["critical"] for r in findings["unbound_requirements"])
    assert res["readiness"]["state"] == "blocked"
    assert any(e.startswith("required_entity_unbound:") for e in res["validation"]["errors"])
    # An explicit matching binding satisfies this requirement; do not block
    # merely because an inventory entry exists.
    rec["canon_text_sources"].append({"hero_id": hero["id"], "name": hero["name"],
                                     "type": "prop"})
    resolved, shot, _ = _compile_record(rec, library)
    assert shot["unbound_requirements"] == []
    assert resolved["validation"]["blocking"] is False


def test_compiler_blocks_unresolved_critical_inventory_without_summary_lists():
    shot, _, lib = _import(UNLOADING)
    shot["requirement_inventory"] = [{"requirement": "small dinosaur toy",
                                      "critical": True, "status": "unbound"}]
    shot["unbound_requirements"] = []
    shot["missing_assets"] = []
    assert C.compile_render_request(shot, lib, STYLE)["readiness"]["state"] == "blocked"


def test_thesis_shot_rejects_the_quantum_book_and_requires_the_title_text():
    res, shot, f = _compile(THESIS)
    assert "The Rules of Quantum Immortality (book)" in _names(f, "rejected")
    assert "Rules of Quantum Immortality" not in res["prompt"]
    reqs = [m["requirement"] for m in f["missing_assets"]]
    assert "slender brown volume" in reqs
    assert res["validation"]["blocking"] is True
    # the lettering is a diegetic requirement, not a blanket "no text"
    assert shot["text_policy"]["mode"] == "required"
    assert "HOLOGRAPHIC PROJECTION VIA QUASICRYSTAL LATTICES" in res["prompt"]
    assert "Do not add captions" not in res["prompt"]


def test_scene31_unloading_excludes_the_keys_asset():
    res, shot, f = _compile(UNLOADING)
    assert "Ben's House Keys" in _names(f, "rejected")
    assert "keys" not in res["prompt"].lower()
    assert "Ben" in res["prompt"]          # the character survives
    assert res["validation"]["blocking"] is False


def test_scene6_blocks_on_the_missing_corolla_and_never_substitutes():
    res, shot, f = _compile(DRIVEWAY)
    assert [m["requirement"] for m in f["missing_assets"]] == ["Toyota Corolla"]
    assert res["validation"]["blocking"] is True
    # the vehicle that does exist is compiled; the one that does not is named
    assert "Ford F-250" in res["prompt"]
    assert "Forester" not in res["prompt"]
    # no later-siege staging reaches the prompt
    for later in ("siege", "damaged", "wreck", "torn"):
        assert later not in res["prompt"].lower()


# --------------------------------------------------------------------------
# 2. one instant, not a "then" chain
# --------------------------------------------------------------------------

def test_recorder_insert_is_split_into_keyframes_with_no_then_chain():
    res, shot, f = _compile(RECORDER)
    assert f["sequence_split"] is True
    assert f["keyframe_count"] == 2
    assert " then " not in res["prompt"].lower()
    assert "rewinds the tape" in res["prompt"]
    assert "presses play" not in res["prompt"]
    assert "sequence_split_into_keyframes" in res["readiness"]["review_reasons"]
    assert res["readiness"]["state"] == "review_required"


def test_compiler_refuses_an_instant_that_still_chains_actions():
    shot, _f, lib = _import(RECORDER)
    shot["instant"] = "Ben rewinds the tape, then presses play"
    res = C.compile_render_request(shot, lib, STYLE)
    assert any(e.startswith("instant_contains_sequence")
               for e in res["validation"]["errors"])
    assert res["readiness"]["state"] == "blocked"


# --------------------------------------------------------------------------
# 3. lighting resolves from scene state, never concatenated
# --------------------------------------------------------------------------

def test_lodge_lighting_comes_from_the_scene_not_the_location_identity():
    res, shot, f = _compile(LODGE)
    assert res["lighting_source"] == "scene_state"
    # the location's generic identity lighting must not be appended alongside it
    assert "Warm tungsten" not in res["prompt"]
    assert "houselights" in res["prompt"]


def test_location_identity_carries_no_lighting_clause():
    lodge = LIB["hero_85"]
    assert lodge[A.VISUAL_LIGHTING], "the source does state lighting"
    blob = " ".join(v for f in A.VISUAL_FIELDS for v in lodge["visual_core"][f])
    assert "tungsten" not in blob.lower()
    assert "shadow" not in blob.lower()


# --------------------------------------------------------------------------
# 4. setting and wardrobe survive; reflections stay explicit
# --------------------------------------------------------------------------

def test_setting_is_carried_as_structured_input():
    for rid in (DINOSAUR, THESIS, DRIVEWAY, LODGE):
        res, shot, _f = _compile(rid)
        assert shot["setting"]["scene_heading"]
        assert shot["setting"]["time_of_day"]
        assert "Setting " in res["prompt"]


def test_mirror_shot_keeps_both_characters_and_the_reflecting_surface():
    res, shot, f = _compile(MIRROR)
    assert set(_names(f, "accepted")) >= {"Ben — Cabin / Mechanic",
                                          "Jack — Domestic / Home Timeline",
                                          "Wardrobe Mirror"}
    assert "mirror" in res["prompt"].lower()
    assert "Jack" in res["prompt"] and "Ben" in res["prompt"]


def test_unresolved_wardrobe_variant_is_reported_not_guessed():
    _res, shot, _f = _compile(MIRROR)
    ben = [b for b in shot["asset_bindings"] if b["asset_id"] == "legacy_hero_131"]
    assert ben, "Ben's variant asset is bound"
    # hero_131's variants carry no scene range, so the wardrobe cannot be
    # resolved by scene order. It must be reported, never first-matched.
    assert any(r.startswith("variant_applicability_unknown")
               for r in shot["import_review_reasons"])


# --------------------------------------------------------------------------
# 5. readiness tiers, and the two fingerprint records
# --------------------------------------------------------------------------

def test_readiness_distinguishes_blocked_from_compiled_and_ready():
    states = {rid: _compile(rid)[0]["readiness"]["state"]
              for rid in (DINOSAUR, THESIS, DRIVEWAY, RECORDER, UNLOADING)}
    assert states[DINOSAUR] == "blocked"
    assert states[THESIS] == "blocked"
    assert states[DRIVEWAY] == "blocked"
    assert states[RECORDER] == "review_required"
    # a prompt is produced even when blocked: "compiled" is not "validated"
    for rid in states:
        assert _compile(rid)[0]["readiness"]["compiled"] is True


def test_provenance_snapshot_and_render_fingerprint_are_separate_records():
    res, _shot, _f = _compile(UNLOADING)
    snap = res["provenance_snapshot"]
    assert snap["source_record_id"] == UNLOADING
    assert snap["asset_source_revisions"], "every bound asset is recorded"
    for rec in snap["asset_source_revisions"].values():
        assert rec["legacy_id"] and rec["legacy_description_sha256"]
    assert res["provenance_hash"] and res["request_fingerprint"]
    assert res["provenance_hash"] != res["request_fingerprint"]


def test_narrative_only_edit_leaves_the_render_fingerprint_unchanged():
    shot, _f, lib = _import(UNLOADING)
    base = C.compile_render_request(shot, lib, STYLE)
    # a narrative-only edit on a bound asset
    eid = next(b["entity_id"] for b in shot["asset_bindings"]
               if lib[b["entity_id"]].get("kind") == "character")
    edited = dict(lib)
    tweaked = dict(edited[eid])
    tweaked["narrative_context"] = (tweaked.get("narrative_context") or "") + \
        " Ben later repairs the roof and shoots at cans."
    edited[eid] = tweaked
    after = C.compile_render_request(shot, edited, STYLE)
    assert after["prompt"] == base["prompt"]
    assert after["request_fingerprint"] == base["request_fingerprint"]


# --------------------------------------------------------------------------
# 6. no narrative biography may reach a compiled prompt
# --------------------------------------------------------------------------

@pytest.mark.parametrize("rid", [DINOSAUR, THESIS, UNLOADING, DRIVEWAY, RECORDER,
                                 MIRROR, LODGE])
def test_no_bound_asset_biography_reaches_the_prompt(rid):
    res, shot, _f = _compile(rid)
    prompt = res["prompt"].lower()
    for b in shot["asset_bindings"]:
        asset = LIB[b["entity_id"].replace("legacy_", "")]
        bio = (asset.get("narrative_context") or "").lower()
        for marker in ("(sc.", "sc. ", "one timeline later", "shoots",
                       "drug", "siege", "confrontation"):
            if marker in bio:
                assert marker not in prompt, (rid, marker)


# --------------------------------------------------------------------------
# 7. the whole archived batch, when the export is present
# --------------------------------------------------------------------------

LIVE_EXPORT = Path("/opt/data/shotdash_prompt_audit/generations.jsonl")
LIVE_HEROES = REPO / "projects" / "the-waif" / "hero_assets.json"


@pytest.mark.skipif(not LIVE_EXPORT.exists() or not LIVE_HEROES.exists(),
                    reason="archived audit export or live hero library is not present on this machine")
def test_entire_archived_batch_converts_and_compiles_deterministically():
    live = json.loads(LIVE_HEROES.read_text(encoding="utf-8"))
    library = {h["id"]: A.asset_revision_from_legacy_hero(h, source="live")[0]
               for h in live}
    records = [json.loads(l) for l in
               LIVE_EXPORT.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(records) == 544
    prompts, blocked = [], 0
    for rec in records:
        shot, _f = H.import_record(rec, library)
        lib = {b["entity_id"]: library[b["entity_id"].replace("legacy_", "")]
               for b in shot["asset_bindings"]}
        res = C.compile_render_request(shot, lib, STYLE)
        prompts.append(res["prompt"])
        if res["validation"]["blocking"]:
            blocked += 1
    assert len(prompts) == 544
    # determinism: same inputs, same bytes
    again = []
    for rec in records[:40]:
        shot, _f = H.import_record(rec, library)
        lib = {b["entity_id"]: library[b["entity_id"].replace("legacy_", "")]
               for b in shot["asset_bindings"]}
        again.append(C.compile_render_request(shot, lib, STYLE)["prompt"])
    assert again == prompts[:40]
    # the batch is not all "clean": some shots must stop for a real gap
    assert blocked > 0
