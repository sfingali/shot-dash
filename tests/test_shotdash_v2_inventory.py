"""Precision and evidence regressions for finding 2, with portable archives."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from shotdash_v2 import assets as A
from shotdash_v2 import historical_import as H
from shotdash_v2 import prompt_compiler as C
from shotdash_v2.frame_requirements import inventory_from_text

FIXTURE = json.loads((REPO / "tests/fixtures/v2_inventory_cases.json").read_text())
RECORDS = {r["record_id"][-4:]: r for r in FIXTURE["records"]}
LIB = {h["id"]: A.asset_revision_from_legacy_hero(h, source="inventory_fixture")[0]
       for h in FIXTURE["heroes"]}
STYLE = {"model": "gpt-image-2", "quality": "medium", "aspect_ratio": "2.39:1"}


def compile_record(record, library=None):
    library = LIB if library is None else library
    shot, findings = H.import_record(record, library)
    bound = {b["entity_id"]: library[b["entity_id"].removeprefix("legacy_")]
             for b in shot["asset_bindings"]}
    return C.compile_render_request(shot, bound, STYLE), shot, findings


def simple(text, sources=()):
    return {"record_id": "test", "source_input": {
        "setup_instructions_verbatim": text, "characters": ["Ben"]},
        "canon_text_sources": list(sources)}


def identities(shot):
    return [(r["requirement"], r["kind"], r["disposition"])
            for r in shot["requirement_inventory"]]


LOCAL = "shot_local_description"
BOUND = "bound_identity"
MISSING = "missing_identity"
EXPECTED = {
    "0004": [("door", "prop", LOCAL), ("bed", "prop", LOCAL), ("flashlight", "prop", BOUND)],
    "0019": [("Ford F-250", "prop", BOUND), ("Toyota Corolla", "prop", MISSING)],
    "0038": [("boot", "prop", LOCAL), ("small dinosaur toy", "prop", MISSING)],
    "0064": [("cans", "prop", LOCAL), ("revolver", "prop", BOUND)],
    "0095": [("bed", "prop", LOCAL), ("box", "prop", LOCAL),
             ("cassette recorder", "prop", BOUND), ("tapes", "prop", LOCAL),
             ("Story tape", "prop", BOUND)],
    "0239": [("bed", "prop", LOCAL), ("blanket", "prop", LOCAL),
             ("ouroboros tattoo", "character_detail", LOCAL), ("window", "prop", LOCAL)],
    "0302": [("small dinosaur toy", "prop", MISSING), ("floor", "prop", LOCAL)],
    "0330": [("slender brown volume", "prop", MISSING), ("bookcase", "prop", LOCAL),
             ("cover", "prop", LOCAL)],
    "0479": [("Other", "character", "unbound_identity")],
    "0542": [("toy car's tail fin", "prop_detail", "unbound_parent_detail"),
             ("drop of blood", "material_detail", LOCAL)],
}


def missing_errors(name):
    return [f"required_entity_unmatched: {name} has no canon asset; the shot stops for a missing asset rather than being substituted with a different entity (spec 5, 11.5)",
            f"required_entity_unresolved: {name}"]


def unbound_error(name):
    return f"required_entity_unbound: {name} is critical but has no resolved binding; a library candidate is not a binding"


ERRORS = {
    "0019": missing_errors("Toyota Corolla"),
    "0038": missing_errors("small dinosaur toy"),
    "0302": missing_errors("small dinosaur toy"),
    "0330": missing_errors("slender brown volume"),
    "0479": [unbound_error("Other"), "required_entity_unresolved: Other"],
    "0542": [unbound_error("toy car"), "required_entity_unresolved: toy car's tail fin"],
}
REVIEWS = {
    "0004": ["variant_applicability_unknown:legacy_hero_4(1 variant(s), no applicable scene range)"],
    "0302": ["sequence_split_into_keyframes"],
    "0479": ["variant_applicability_unknown:legacy_hero_131(1 variant(s), no applicable scene range)"],
}


@pytest.mark.parametrize("rid", sorted(EXPECTED))
def test_archived_exact_inventory_and_error_reasons(rid):
    result, shot, _ = compile_record(RECORDS[rid])
    assert identities(shot) == EXPECTED[rid]
    assert result["validation"]["errors"] == ERRORS.get(rid, [])
    assert result["readiness"]["review_reasons"] == REVIEWS.get(rid, [])
    state = "blocked" if rid in ERRORS else "review_required" if rid in REVIEWS else "ready_to_render"
    assert result["readiness"]["state"] == state
    assert shot["requirement_extraction_uncertain"] == []
    text = RECORDS[rid]["source_input"]["setup_instructions_verbatim"]
    for r in shot["requirement_inventory"]:
        start, end = r["source_span"]
        assert text[start:end] == r["description"]
        if r["critical"]:
            assert all(e["reason"] and e["evidence"] and e["source"] for e in r["identity_evidence"])


@pytest.mark.parametrize("text,names", [
    ("Ben opens the door.", ["door"]),
    ("Ben sits on the bed.", ["bed"]),
    ("Ben lifts a table.", ["table"]),
    ("Ben stands beside a chair. A box rests nearby.", ["chair", "box"]),
    ("The camera focuses on a red chair in the foreground.", ["red chair"]),
    ("A close-up of Ben beside a lamp in the background.", ["lamp"]),
    ("Ben uses a soldering iron.", ["soldering iron"]),
    ("Ben holds a soldering iron.", ["soldering iron"]),
    ("Ben takes the powdered bag she offers.", ["powdered bag"]),
    ("Ben pulls the divorce papers out.", ["divorce papers"]),
])
def test_ordinary_physical_objects_keep_explicit_local_depiction(text, names):
    result, shot, _ = compile_record(simple(text), {})
    assert identities(shot) == [(n, "prop", LOCAL) for n in names]
    assert all(r["critical"] is False and r["identity_evidence"] == []
               for r in shot["requirement_inventory"])
    assert shot["missing_assets"] == shot["unbound_requirements"] == []
    assert result["readiness"]["state"] == "ready_to_render"
    for n in names:
        assert n in result["prompt"]


@pytest.mark.parametrize("text", [
    "Ben smiles.", "Ben and Jack smile.",
    "The medium shot focuses on Ben's determined expression.",
    "His face shows a mix of determination and nostalgia.",
    "A close-up of Ben's face, with a soft glow on his features.",
])
def test_non_object_and_character_only_prose_can_have_empty_prop_inventory(text):
    result, shot, _ = compile_record(simple(text), {})
    assert shot["requirement_inventory"] == []
    assert shot["requirement_extraction_uncertain"] == []
    assert result["readiness"]["state"] == "ready_to_render"


def test_background_does_not_override_identity_evidence():
    result, shot, _ = compile_record(simple("Ben stands beside the same damaged door in the background."), {})
    req, = shot["requirement_inventory"]
    assert req["critical"] is True
    assert req["identity_evidence"][0]["reason"] == "explicit_continuity"
    assert result["readiness"]["state"] == "blocked"


def test_bare_plural_defining_object_keeps_its_identity():
    result, shot, _ = compile_record(simple("Ben crushes dinosaur toys."), {})
    req, = shot["requirement_inventory"]
    assert req["requirement"] == "dinosaur toys" and req["critical"]
    assert result["readiness"]["state"] == "blocked"


def test_unknown_is_a_mention_specific_review_not_a_missing_asset():
    result, shot, _ = compile_record(simple("Ben examines a mysterious flarn."), {})
    req, = shot["requirement_inventory"]
    assert req["kind"] == "unknown" and req["critical"] is None
    assert req["disposition"] == "classification_review"
    issue, = shot["requirement_extraction_uncertain"]
    assert issue["requirement_id"] == req["requirement_id"]
    assert issue["mention"] == issue["evidence"] == "mysterious flarn"
    assert issue["reason"] == "unclassified_entity_or_coverage"
    assert issue["impact"]
    assert not shot["missing_assets"]
    assert result["readiness"]["state"] == "review_required"


def test_resolving_one_mention_cannot_clear_an_unrelated_question():
    asset = A.make_asset_revision("legacy_test", "prop", "Astrolabe")
    library = {"test": asset}
    rec = simple("Ben examines the astrolabe beside a mysterious flarn.")
    _, before, _ = compile_record(rec, library)
    assert [i["mention"] for i in before["requirement_extraction_uncertain"]] == ["astrolabe", "mysterious flarn"]
    rec["canon_text_sources"] = [{"hero_id": "test", "name": "Astrolabe", "type": "prop"}]
    result, after, _ = compile_record(rec, library)
    assert [i["mention"] for i in after["requirement_extraction_uncertain"]] == ["mysterious flarn"]
    assert after["requirement_inventory"][0]["status"] == "bound"
    assert result["readiness"]["state"] == "review_required"
    rec["source_input"]["setup_instructions_verbatim"] = "Ben examines the astrolabe."
    assert compile_record(rec, library)[0]["readiness"]["state"] == "ready_to_render"


def test_ordinary_objects_do_not_search_candidates(monkeypatch):
    def forbidden(*args):
        raise AssertionError("shot-local objects must not search for assets")
    monkeypatch.setattr(H, "_asset_covers", forbidden)
    library = {"guard": A.make_asset_revision("legacy_guard", "character", "Door Guard")}
    result, shot, _ = compile_record(simple("Ben opens a door."), library)
    assert shot["requirement_inventory"][0]["disposition"] == LOCAL
    assert result["readiness"]["state"] == "ready_to_render"


def test_candidate_kind_must_match_requirement():
    library = {"wrong": A.make_asset_revision("legacy_wrong", "character", "Small Dinosaur Toy")}
    result, shot, _ = compile_record(simple("Ben holds a small dinosaur toy."), library)
    assert shot["missing_assets"] == ["small dinosaur toy"]
    assert shot["unbound_requirements"] == []
    assert result["readiness"]["state"] == "blocked"


def test_other_routes_only_to_collective_character_not_transformed_waif():
    _, shot, _ = compile_record(RECORDS["0479"])
    req, = shot["requirement_inventory"]
    assert req["available_asset_ids"] == ["legacy_hero_7"]
    rec = copy.deepcopy(RECORDS["0479"])
    rec["canon_text_sources"].append({"hero_id": "hero_7", "name": "The Others", "type": "character"})
    result, shot, _ = compile_record(rec)
    assert identities(shot) == [("Other", "character", BOUND)]
    assert result["validation"]["errors"] == []


def test_parent_part_and_material_quantity_survive_and_need_no_fin_asset():
    _, shot, _ = compile_record(RECORDS["0542"])
    part, blood = shot["requirement_inventory"]
    assert (part["parent"], part["parent_kind"], part["part"]) == ("toy car", "prop", "tail fin")
    assert part["available_asset_ids"] == ["legacy_hero_49"]
    assert (blood["quantity"], blood["material"]) == ("drop", "blood")
    assert shot["missing_assets"] == []
    rec = copy.deepcopy(RECORDS["0542"])
    rec["canon_text_sources"].append({"hero_id": "hero_49", "name": "The Toy Car", "type": "prop"})
    result, shot, _ = compile_record(rec)
    assert shot["requirement_inventory"][0]["disposition"] == "bound_parent_detail"
    assert shot["requirement_extraction_uncertain"][0]["reason"] == "parent_detail_appearance_unverified"
    assert result["readiness"]["state"] == "review_required"
    assert "tail fin" in result["prompt"] and "drop of blood" in result["prompt"]


def test_tattoo_is_a_body_surface_detail_not_a_prop():
    _, shot, _ = compile_record(RECORDS["0239"])
    tattoo = next(r for r in shot["requirement_inventory"] if "tattoo" in r["requirement"])
    assert tattoo["parent_mention"] == "bare back"
    assert tattoo["relationship"] == "mark_on_body_surface"


def test_unknown_capitalization_cannot_bypass_classification():
    result, shot, _ = compile_record(simple("Ben approaches the Silver Enigma."), {})
    assert not shot["missing_assets"]
    assert shot["requirement_inventory"][0]["critical"] is None
    assert result["readiness"]["state"] == "review_required"


def test_diagnostics_alone_do_not_require_review():
    result, shot, _ = compile_record(simple("The medium shot focuses on Ben."), {})
    assert shot["requirement_parser_diagnostics"]
    assert not shot["requirement_extraction_uncertain"]
    assert result["readiness"]["state"] == "ready_to_render"


@pytest.mark.parametrize("text", ["Ben holds the same document.", "Ben wears a garment."])
def test_word_suffix_is_not_evidence_that_a_noun_is_nonphysical(text):
    result, shot, _ = compile_record(simple(text), {})
    assert shot["requirement_inventory"]
    assert shot["requirement_extraction_uncertain"]
    assert result["readiness"]["state"] == "review_required"


@pytest.mark.parametrize("detail", ["tail fin", "sharp tail fin"])
def test_modified_parts_retain_parent_identity(detail):
    result, shot, _ = compile_record(simple(f"Ben touches the toy car's {detail}."), {})
    req, = shot["requirement_inventory"]
    assert req["parent"] == "toy car"
    assert req["part"] == "tail fin"
    assert req["part_description"] == detail
    assert req["critical"] is True
    assert shot["missing_assets"] == ["toy car"]
    assert result["readiness"]["state"] == "blocked"


def test_compound_part_keeps_parent_not_a_standalone_handle_asset():
    _, shot, _ = compile_record(simple("Ben turns the same door handle."), {})
    req, = shot["requirement_inventory"]
    assert (req["parent"], req["part"]) == ("same door", "handle")
    assert shot["missing_assets"] == ["same door"]


def test_title_evidence_does_not_spread_to_an_unrelated_book():
    text = 'Ben holds a book. A second book has the title "Quantum Immortality".'
    _, shot, _ = compile_record(simple(text), {})
    first, second = shot["requirement_inventory"]
    assert first["requirement"] == "book" and first["critical"] is False
    assert second["requirement"] == "second book" and second["critical"] is True
    assert [e["reason"] for e in second["identity_evidence"]] == ["explicit_title"]


def test_bare_predicate_is_not_an_object_despite_lexical_homonym():
    result, shot, _ = compile_record(simple("Ben chisels at the wall."), {})
    assert identities(shot) == [("wall", "prop", LOCAL)]
    assert result["readiness"]["state"] == "ready_to_render"


def test_generic_collection_does_not_inherit_one_members_identity():
    library = {"book": A.make_asset_revision("legacy_book", "prop", "The Named Book")}
    rec = simple("Ben packs books beside a table.",
                 [{"hero_id": "book", "name": "The Named Book", "type": "prop"}])
    result, shot, _ = compile_record(rec, library)
    assert identities(shot) == [("books", "prop", LOCAL), ("table", "prop", LOCAL)]
    assert not result["validation"]["errors"]


def test_typed_mirror_keeps_identity_terms_not_old_nonobject_filter():
    library = {"mirror": A.make_asset_revision("legacy_mirror", "prop", "Wardrobe Mirror")}
    rec = simple("Ben looks into the mirror.",
                 [{"hero_id": "mirror", "name": "Wardrobe Mirror", "type": "prop"}])
    result, shot, _ = compile_record(rec, library)
    assert identities(shot) == [("mirror", "prop", BOUND)]
    assert not result["validation"]["errors"]
