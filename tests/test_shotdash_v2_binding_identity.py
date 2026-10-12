"""Finding 1: complete shot identity and an explicit binding, not overlap."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from shotdash_v2 import asset_resolver as R
from shotdash_v2 import assets as A
from shotdash_v2 import historical_import as H
from shotdash_v2 import prompt_compiler as C

FIXTURE = json.loads((REPO / "tests/fixtures/v2_inventory_cases.json").read_text())
BOOT = next(r for r in FIXTURE["records"] if r["record_id"] == "SD-20261008-0038")
LIB = {h["id"]: A.asset_revision_from_legacy_hero(h, source="inventory_fixture")[0]
       for h in FIXTURE["heroes"]}
STYLE = {"model": "gpt-image-2", "quality": "medium", "aspect_ratio": "2.39:1"}
CAR = {"hero_id": "hero_49", "name": "The Toy Car", "type": "prop",
       "description_injected_into_prompt": "A small toy car on the floor."}


def compile_record(rec, library):
    shot, findings = H.import_record(rec, library)
    bound = {b["entity_id"]: library[b["entity_id"].removeprefix("legacy_")]
             for b in shot["asset_bindings"]}
    return C.compile_render_request(shot, bound, STYLE), shot, findings, bound


def boot_with(*sources):
    rec = copy.deepcopy(BOOT)
    rec["canon_text_sources"] = list(sources)
    return rec


def dinosaur(shot):
    return next(r for r in shot["requirement_inventory"] if r["requirement"] == "small dinosaur toy")


def genuine_control():
    # Synthetic positive asset only; never write to the production library.
    hero = {"id": "test_dinosaur", "name": "Small Dinosaur Toy", "type": "prop",
            "description": "Small plastic dinosaur toy."}
    asset = A.asset_revision_from_legacy_hero(hero, source="positive_control")[0]
    lib = dict(LIB, test_dinosaur=asset)
    rec = boot_with({"hero_id": hero["id"], "name": hero["name"], "type": "prop"})
    return rec, lib


def test_archived_0038_rejects_shared_toy_and_preserves_dinosaur_requirement():
    rec = boot_with(copy.deepcopy(CAR))
    assert rec["source_input"]["setup_instructions_verbatim"] == BOOT["source_input"]["setup_instructions_verbatim"]
    result, shot, findings, _ = compile_record(rec, LIB)
    assert findings["binding_findings"][0]["status"] == "rejected"
    assert [b["hero_id"] for b in shot["unwarranted_bindings"]] == ["hero_49"]
    assert not shot["asset_bindings"]
    assert dinosaur(shot)["status"] == "missing"
    assert dinosaur(shot)["disposition"] == "missing_identity"
    assert shot["missing_assets"] == ["small dinosaur toy"]
    assert result["readiness"]["state"] == "blocked"
    assert "toy car" not in result["prompt"].lower()


def test_genuine_dinosaur_binding_has_complete_link_and_no_unresolved_requirement():
    rec, lib = genuine_control()
    result, shot, findings, _ = compile_record(rec, lib)
    req = dinosaur(shot)
    binding, = shot["asset_bindings"]
    entity, = shot["visible_entities"]
    assert findings["binding_findings"][0]["status"] == "accepted"
    assert req["status"] == "bound" and req["disposition"] == "bound_identity"
    assert req["entity_id"] == entity["entity_id"] == binding["entity_id"]
    assert req["asset_id"] == entity["asset_id"] == binding["asset_id"] == "legacy_test_dinosaur"
    assert req["requirement_id"] in entity["requirement_ids"] == binding["requirement_ids"]
    assert entity["expected"]["name_terms"] == ["dinosaur", "toy"]
    start, end = entity["expected"]["source_span"]
    assert rec["source_input"]["setup_instructions_verbatim"][start:end] == entity["expected"]["evidence"]
    assert shot["missing_assets"] == shot["unbound_requirements"] == []
    assert result["validation"]["errors"] == []
    assert result["readiness"]["state"] == "ready_to_render"


def test_available_genuine_candidate_cannot_rescue_wrong_binding():
    _, lib = genuine_control()
    result, shot, findings, _ = compile_record(boot_with(CAR), lib)
    assert findings["binding_findings"][0]["status"] == "rejected"
    assert dinosaur(shot)["status"] == "unbound"
    assert dinosaur(shot)["available_asset_ids"] == ["legacy_test_dinosaur"]
    assert shot["unbound_requirements"] == ["small dinosaur toy"]
    assert result["readiness"]["state"] == "blocked"


def test_correctly_bound_car_does_not_discharge_separate_dinosaur():
    rec = boot_with(CAR)
    rec["source_input"]["setup_instructions_verbatim"] += " Ben holds the toy car."
    result, shot, findings, _ = compile_record(rec, LIB)
    assert findings["binding_findings"][0]["status"] == "accepted"
    assert dinosaur(shot)["status"] == "missing"
    assert next(r for r in shot["requirement_inventory"] if r["requirement"] == "toy car")["status"] == "bound"
    assert result["readiness"]["state"] == "blocked"


def test_legacy_label_and_injected_description_cannot_impersonate_selected_asset():
    spoofed = dict(CAR, name="Small Dinosaur Toy", description_injected_into_prompt="A small dinosaur toy.")
    result, shot, findings, _ = compile_record(boot_with(spoofed), LIB)
    assert findings["binding_findings"][0]["status"] == "rejected"
    assert dinosaur(shot)["status"] == "missing"
    assert result["readiness"]["state"] == "blocked"


@pytest.mark.parametrize("kind", ["character", "location"])
def test_exact_name_with_incompatible_kind_cannot_bind(kind):
    rec, lib = genuine_control()
    lib["test_dinosaur"]["kind"] = kind
    result, shot, findings, _ = compile_record(rec, lib)
    assert findings["binding_findings"][0]["status"] == "rejected"
    assert dinosaur(shot)["status"] == "missing"
    assert result["readiness"]["state"] == "blocked"


def test_check_binding_requires_all_terms_in_one_name_or_alias():
    expected = {"kind": "prop", "name_terms": ["dinosaur", "toy"]}
    asset = A.make_asset_revision("test", "prop", "The Toy Car")
    assert R.check_binding(asset, expected)[0].startswith("asset_identity_mismatch:")
    asset["aliases"] = ["Dinosaur Sculpture"]
    assert R.check_binding(asset, expected)[0].startswith("asset_identity_mismatch:")
    asset["aliases"].append("Small Dinosaur Toy")
    assert R.check_binding(asset, expected) == []


@pytest.mark.parametrize("break_link", ["entity", "asset", "binding", "evidence", "offscreen", "substitute"])
def test_compiler_rechecks_bound_requirement_relationship(break_link):
    rec, lib = genuine_control()
    _, shot, _, bound = compile_record(rec, lib)
    req = dinosaur(shot)
    if break_link == "entity":
        req.pop("entity_id")
    elif break_link == "asset":
        shot["asset_bindings"][0]["asset_id"] = "legacy_hero_49"
    elif break_link == "binding":
        shot["asset_bindings"][0]["requirement_ids"] = []
    elif break_link == "evidence":
        req["expected"]["name_terms"] = ["toy"]
    elif break_link == "offscreen":
        shot["asset_bindings"][0]["visibility"] = "offscreen"
    else:
        # Even a coherent ID chain cannot make a car a dinosaur.
        eid = req["entity_id"]
        bound[eid] = LIB["hero_49"]
        for obj in [req, shot["asset_bindings"][0], shot["visible_entities"][0]]:
            obj["asset_id"] = LIB["hero_49"]["asset_id"]
    result = C.compile_render_request(shot, bound, STYLE)
    assert result["readiness"]["state"] == "blocked"
    assert any(e.startswith(("requirement_binding_invalid:", "asset_identity_mismatch:"))
               for e in result["validation"]["errors"])


def test_title_identity_cannot_be_discharged_by_generic_book_overlap():
    asset = A.make_asset_revision("legacy_book", "prop", "The Wrong Book")
    rec = boot_with({"hero_id": "book", "name": "The Wrong Book", "type": "prop"})
    rec["source_input"]["setup_instructions_verbatim"] = 'Ben holds a book titled "Quantum Immortality".'
    result, shot, findings, _ = compile_record(rec, {"book": asset})
    assert findings["binding_findings"][0]["status"] == "rejected"
    assert shot["requirement_inventory"][0]["status"] != "bound"
    assert result["readiness"]["state"] == "blocked"


@pytest.mark.parametrize("owner,accepted", [("lieutenant", False), ("captain", True)])
def test_requirement_owner_is_not_discarded_as_a_generic_notebook_match(owner, accepted):
    asset = A.make_asset_revision("legacy_notebook", "prop", f"The {owner}'s Notebook",
                                  visual_core={"physical": ["Leather notebook."]})
    rec = boot_with({"hero_id": "notebook", "name": asset["name"], "type": "prop"})
    rec["source_input"]["setup_instructions_verbatim"] = "Ben holds the same captain's notebook."
    result, shot, findings, _ = compile_record(rec, {"notebook": asset})
    req, = shot["requirement_inventory"]
    assert req["terms"] == ["captain", "notebook"]
    assert (findings["binding_findings"][0]["status"] == "accepted") is accepted
    assert req["status"] == ("bound" if accepted else "missing")
    assert result["readiness"]["state"] == ("ready_to_render" if accepted else "blocked")


def test_character_warrant_needs_a_complete_name_not_a_shared_role_word():
    guard = A.make_asset_revision("legacy_guard", "character", "Door Guard")
    rec = boot_with({"hero_id": "guard", "name": "Door Guard", "type": "character"})
    rec["source_input"]["setup_instructions_verbatim"] = "Ben talks to the Institution Guard."
    rec["source_input"]["characters"] = ["Ben", "Institution Guard"]
    _, shot, findings, _ = compile_record(rec, {"guard": guard})
    assert findings["binding_findings"][0]["status"] == "rejected"
    assert not shot["asset_bindings"]
