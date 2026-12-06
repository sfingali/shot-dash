"""Deterministic regression tests for the Shotdash v2 prompt pipeline.

These are the spec 14 "required before rollout" gates that are reachable
without touching the running application: every one of them exercises the pure
core (schemas, resolver, compiler) against the real hero-asset library (via a
checked-in fixture) and against synthetic edge cases.

The tests do not assert the incidental wording of model-generated prose. They
assert structural facts: which facts may reach a prompt, which may not, and
what happens when the data is wrong.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from shotdash_v2 import asset_resolver as R  # noqa: E402
from shotdash_v2 import assets as A  # noqa: E402
from shotdash_v2 import prompt_compiler as C  # noqa: E402
from shotdash_v2 import provider_capabilities as CAP  # noqa: E402
from shotdash_v2.schema import (  # noqa: E402
    COMPILER_VERSION,
    RequestJournal,
    RevisionStore,
    obj_hash,
    redact_secrets,
    safe_id,
)

FIXTURE_PATH = REPO / "tests" / "fixtures" / "v2_legacy_heroes.json"
LIVE_HEROES = REPO / "projects" / "the-waif" / "hero_assets.json"
LEGACY = {h["id"]: h for h in json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))}

STYLE = {
    "look": ("Desaturated palette, cool shadows. Photorealistic cinematic still "
             "from an indie horror film."),
    "aspect_ratio": "2.39:1",
    "model": "gpt-image-2",
    "quality": "medium",
}

# Narrative contamination observed in the 2026-10-08 audit prompts. A marker is
# only asserted when it really is present in that asset's narrative_context, so
# the test proves the source carried it AND the compiled prompt does not.
CONTAMINATION_MARKERS = {
    "hero_131": ["quickdraws", "tomato cans", "gets high"],
    "hero_65": ["Lady in White", "entombing", "solenoids"],
    "hero_50": ["Schr\u00f6dinger", "can of poison", "cat to chase"],
    "hero_41": ["psychiatrist", "padded room"],
    "hero_85": ["split-screen", "chisel", "suicide"],
    "hero_47": ["parable", "hurls his glass"],
    "hero_83": ["wrench out", "radioactive-chamber"],
    "hero_1": ["motel room", "I shaved"],
    "hero_4": [],
    "hero_62": [],
    "hero_81": [],
    "hero_20": ["Geiger", "chisels that chamber"],
}


def v2_asset(hid):
    rev, _ = A.asset_revision_from_legacy_hero(LEGACY[hid], source="fixture")
    return rev


def shot(**kw):
    base = {
        "schema_version": 2,
        "shot_uid": "shot_test",
        "revision": 1,
        "scene_id": "1",
        "scene_order": "1",
        "timeline_id": "T1",
        "layout": C.LAYOUT_SINGLE_FRAME,
        "aspect_ratio": "2.39:1",
        "reference_policy": "text_only",
        "approval_state": "proposed",
        "visible_entities": [],
        "asset_bindings": [],
    }
    base.update(kw)
    return base


def compile_shot(s, lib, **kw):
    return C.compile_render_request(s, lib, STYLE, **kw)


def one_entity_shot(eid="e", **kw):
    base = shot(
        visible_entities=[{"entity_id": eid, "presence": "in_frame", "depiction": "is seen in frame"}],
        asset_bindings=[{"entity_id": eid, "visibility": "in_frame"}],
        framing="wide", lens_mm=35, instant="The subject is seen in frame",
    )
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# 1. narrative stays out of the render prompt
# ---------------------------------------------------------------------------
def test_narrative_context_change_leaves_the_prompt_unchanged():
    a = v2_asset("hero_131")
    s = one_entity_shot("ben")
    before = compile_shot(s, {"ben": a})

    b = json.loads(json.dumps(a))
    b["narrative_context"] = ("TOTALLY DIFFERENT HISTORY: he fires six rounds into "
                              "tomato cans and gets high on the porch.")
    after = compile_shot(s, {"ben": b})

    assert after["prompt"] == before["prompt"]
    assert "tomato cans" not in after["prompt"]
    # a narrative-only edit is not a render change, so the fingerprint is stable
    assert after["request_fingerprint"] == before["request_fingerprint"]


def test_an_applicable_visual_revision_change_invalidates_the_fingerprint():
    a = v2_asset("hero_131")
    s = one_entity_shot("ben")
    before = compile_shot(s, {"ben": a})

    b = json.loads(json.dumps(a))
    b["visual_core"]["wardrobe"].append("a red parka")
    after = compile_shot(s, {"ben": b})

    assert after["prompt"] != before["prompt"]
    assert "a red parka" in after["prompt"]
    assert after["request_fingerprint"] != before["request_fingerprint"]


def test_library_order_and_unrelated_assets_do_not_change_the_prompt():
    s = one_entity_shot("ben")
    a, truck, ball = v2_asset("hero_131"), v2_asset("hero_65"), v2_asset("hero_50")
    p1 = compile_shot(s, {"ben": a, "truck": truck})["prompt"]
    p2 = compile_shot(s, {"truck": truck, "ben": a})["prompt"]          # other order
    p3 = compile_shot(s, {"truck": truck, "ben": a, "ball": ball})["prompt"]  # extra asset
    assert p1 == p2 == p3


@pytest.mark.parametrize("hid", sorted(CONTAMINATION_MARKERS))
def test_observed_narrative_contamination_never_reaches_a_prompt(hid):
    asset = v2_asset(hid)
    narrative = asset["narrative_context"]
    markers = [m for m in CONTAMINATION_MARKERS[hid]
               if m.lower() in narrative.lower()]
    if CONTAMINATION_MARKERS[hid]:
        assert markers, "%s: no marker found in the source narrative" % hid

    r = compile_shot(one_entity_shot("e"), {"e": asset})
    for m in markers:
        assert m.lower() not in r["prompt"].lower(), (hid, m)


# ---------------------------------------------------------------------------
# 2. scene state, identity and timeline
# ---------------------------------------------------------------------------
def test_scene_6_compiles_present_state_without_later_siege_actions():
    truck = v2_asset("hero_65")
    assert "Lady in White" in truck["narrative_context"]

    s = shot(
        scene_id="6", scene_order="6",
        visible_entities=[
            {"entity_id": "truck", "presence": "in_frame",
             "expected": {"kind": "prop", "name_terms": ["f-250"]}},
            {"entity_id": "corolla", "presence": "in_frame",
             "expected": {"kind": "prop", "name_terms": ["corolla"]}},
        ],
        asset_bindings=[{"entity_id": "truck", "visibility": "in_frame"}],
        framing="wide", lens_mm=24,
        instant="The driveway and the parked vehicles are seen in ordinary daylight",
        lighting={"motivated": "soft daylight"},
    )
    r = compile_shot(s, {"truck": truck})
    p = r["prompt"]
    assert "Utilitarian dark paint" in p
    assert "Lady in White" not in p
    assert "entombing" not in p.lower()
    # the unresolved Corolla is surfaced, never substituted with the Forester
    assert any("no_matching_asset" in e and "corolla" in e
               for e in r["validation"]["errors"])


def test_scene_31_unloading_excludes_the_keys_unless_explicitly_visible():
    lib = {"ben": v2_asset("hero_131"), "keys": v2_asset("hero_81")}
    base = dict(scene_id="31", scene_order="31", framing="medium", lens_mm=35,
                instant="Ben lifts a flat-packed box down from the truck bed",
                visible_entities=[{"entity_id": "ben", "presence": "in_frame",
                                   "depiction": "lifts a flat-packed box down from the truck bed"}],
                asset_bindings=[{"entity_id": "ben", "visibility": "in_frame",
                                 "variant_id": "cabin_mechanic"}])

    r = compile_shot(shot(**base), lib)
    assert "keys" not in r["dependency_hashes"]["assets"]

    explicit = json.loads(json.dumps(base))
    explicit["visible_entities"].append({"entity_id": "keys", "presence": "in_frame"})
    explicit["asset_bindings"].append({"entity_id": "keys", "visibility": "in_frame"})
    r2 = compile_shot(shot(**explicit), lib)
    assert "keys" in r2["dependency_hashes"]["assets"]


def test_a_dinosaur_request_is_not_satisfied_by_the_ball():
    ball = v2_asset("hero_50")
    s = one_entity_shot("toy", visible_entities=[{
        "entity_id": "toy", "presence": "in_frame",
        "expected": {"kind": "prop", "name_terms": ["dinosaur"]}}],
        asset_bindings=[{"entity_id": "toy", "visibility": "in_frame"}])
    r = compile_shot(s, {"toy": ball})
    assert r["validation"]["blocking"]
    assert any("asset_identity_mismatch" in e for e in r["validation"]["errors"])


def test_maries_thesis_cannot_bind_to_prestons_book():
    book = v2_asset("hero_41")
    s = one_entity_shot("book", visible_entities=[{
        "entity_id": "book", "presence": "in_frame",
        "expected": {"kind": "prop", "name_terms": ["thesis"]}}],
        asset_bindings=[{"entity_id": "book", "visibility": "in_frame"}])
    r = compile_shot(s, {"book": book})
    assert any("asset_identity_mismatch" in e for e in r["validation"]["errors"])


def test_scene_53_separates_child_reflection_from_adult_presence():
    s = shot(
        scene_id="53", scene_order="53",
        framing="close-up", lens_mm=85,
        camera={"view_direction": "toward the wardrobe mirror"},
        instant="Jack's reflected hand is raised in a wave",
        visible_entities=[
            {"entity_id": "ben", "presence": "in_frame", "apparent_age": "man in his mid-40s",
             "depiction": "stands before the wardrobe mirror"},
            {"entity_id": "jack", "presence": "reflection", "apparent_age": "young boy",
             "reflection_surface": "wardrobe mirror",
             "depiction": "appears beside Ben, one hand raised in a wave",
             "physical_presence_note": "no physical child is in the room"},
        ],
        asset_bindings=[
            {"entity_id": "ben", "visibility": "in_frame", "variant_id": "cabin_mechanic"},
            {"entity_id": "jack", "visibility": "reflection"},
        ],
    )
    r = compile_shot(s, {"ben": v2_asset("hero_131"), "jack": v2_asset("hero_4")})
    p = r["prompt"]
    assert "man in his mid-40s" in p
    assert "young boy" in p
    assert "reflection in the wardrobe mirror" in p
    assert "no physical child is in the room" in p
    assert not r["validation"]["blocking"]


def test_recorder_insert_chooses_one_instant_and_no_recorder_biography():
    rec = v2_asset("hero_47")
    assert "parable" in rec["narrative_context"]
    s = one_entity_shot("rec", framing="insert", lens_mm=50,
                        instant="Ben's finger presses the recorder's play button",
                        visible_entities=[{"entity_id": "rec", "presence": "in_frame"}],
                        asset_bindings=[{"entity_id": "rec", "visibility": "in_frame"}])
    p = compile_shot(s, {"rec": rec})["prompt"]
    assert "play button" in p
    assert "parable" not in p and "hurls his glass" not in p
    assert "One continuous cinematic image" in p


def test_room_establishment_excludes_narrative_stagings():
    lodge = v2_asset("hero_85")
    assert "suicide" in lodge["narrative_context"]
    s = one_entity_shot("lodge", framing="wide", lens_mm=24,
                        instant="The empty lodge room is seen as the houselights come on")
    p = compile_shot(s, {"lodge": lodge})["prompt"]
    assert "suicide" not in p
    assert "chisel" not in p
    assert "demonstration" not in p


def test_scene_suffixes_retain_screenplay_order():
    assert R.scene_key("5A") > R.scene_key("5")
    assert R.scene_key("6") > R.scene_key("5B")
    assert R.scene_key("10") > R.scene_key("9")     # lexicographic would fail
    assert R.scene_key("229K") > R.scene_key("229")
    assert R.scene_key("not-a-scene") is None


def test_two_applicable_variants_report_ambiguity_instead_of_first_match():
    a = v2_asset("hero_131")
    b = json.loads(json.dumps(a))
    b["variants"] = b["variants"] + [dict(b["variants"][0], variant_id="dup",
                                          name="CABIN / SECOND")]
    variant, ambiguous = R.resolve_variant(b, "T1", "60")
    assert variant is None and len(ambiguous) == 2
    errs = R.check_binding(b, {"kind": "character"}, timeline_id="T1", scene_order="60")
    assert any(e.startswith("variant_ambiguous") for e in errs)


# ---------------------------------------------------------------------------
# 3. text policy
# ---------------------------------------------------------------------------
def test_required_text_never_gets_a_contradictory_blanket_no_text_suffix():
    book = v2_asset("hero_41")
    s = one_entity_shot("book", framing="close-up", lens_mm=85,
                        instant="A hand lifts the slender brown volume from the shelf",
                        text_policy={"mode": "required", "items": [{
                            "exact_text": "THE RULES OF QUANTUM IMMORTALITY",
                            "surface": "title page", "priority": "story_critical",
                            "required_legibility": True}]})
    r = compile_shot(s, {"book": book})
    p = r["prompt"]
    assert "THE RULES OF QUANTUM IMMORTALITY" in p
    assert C.TEXT_NONE_CLAUSE not in p
    assert "No text, no watermark, no logos" not in p
    assert any("story_critical_text" in w for w in r["validation"]["warnings"])


def test_text_mode_none_does_not_forbid_incidental_markings_globally():
    r = compile_shot(one_entity_shot("e"), {"e": v2_asset("hero_62")})
    p = r["prompt"]
    assert "Do not add captions" in p
    assert "already part of the depicted objects stay as they are" in p


# ---------------------------------------------------------------------------
# 4. compiler refusals and request discipline
# ---------------------------------------------------------------------------
def test_compiler_refuses_an_unrestricted_legacy_asset_record():
    legacy = LEGACY["hero_131"]        # raw hero: "description", no schema_version
    r = compile_shot(one_entity_shot("ben"), {"ben": legacy})
    assert r["validation"]["blocking"]
    assert any("legacy_asset_rejected" in e for e in r["validation"]["errors"])
    assert "quickdraws" not in r["prompt"]


def test_a_stored_prompt_is_never_an_implicit_authority():
    a = v2_asset("hero_131")
    s = one_entity_shot("ben",
                        prompt="OLD STORED PROMPT WITH QUICKDRAWS AND TOMATO CANS")
    r = compile_shot(s, {"ben": a})
    assert any("stale_prompt_present" in e for e in r["validation"]["errors"])
    assert "OLD STORED PROMPT" not in r["prompt"]


def test_reference_required_request_cannot_silently_become_text_only():
    ref = {"image_id": "ref_1", "sha256": "abc123", "role": "identity"}
    s = one_entity_shot("ben", reference_policy="reference_conditioned",
                        asset_bindings=[{"entity_id": "ben", "visibility": "in_frame",
                                         "reference": ref}])
    r = compile_shot(s, {"ben": v2_asset("hero_131")})
    assert r["validation"]["blocking"]
    assert any("reference_required_unsupported" in e for e in r["validation"]["errors"])
    assert len(r["reference_manifest"]) == 1     # never silently dropped


def test_text_only_mode_drops_references_and_labels_them_as_dropped():
    ref = {"image_id": "ref_1", "sha256": "abc123", "role": "identity"}
    s = one_entity_shot("ben", reference_policy="text_only",
                        asset_bindings=[{"entity_id": "ben", "visibility": "in_frame",
                                         "reference": ref}])
    r = compile_shot(s, {"ben": v2_asset("hero_131")})
    assert r["reference_manifest"] == []
    assert any("text_only_mode" in i for i in r["validation"]["infos"])


def test_multi_panel_layout_is_refused_without_an_explicit_mode():
    r = compile_shot(one_entity_shot("e", layout="multi_panel"),
                     {"e": v2_asset("hero_62")})
    assert r["validation"]["blocking"]
    assert any("layout_multi_panel" in e for e in r["validation"]["errors"])


def test_long_prompt_requires_a_recorded_justification():
    long_instant = " ".join("word%d" % i for i in range(620))
    lib = {"e": v2_asset("hero_62")}
    r = compile_shot(one_entity_shot("e", instant=long_instant), lib)
    assert any("word_budget_justification_required" in e
               for e in r["validation"]["errors"])
    r2 = compile_shot(one_entity_shot(
        "e", instant=long_instant,
        word_budget_justification="complex multi-character composition"), lib)
    assert not any("word_budget_justification_required" in e
                   for e in r2["validation"]["errors"])


def test_compiler_re_validates_visual_facts_so_a_leak_cannot_reach_a_prompt():
    """Even a leaky extraction cannot contaminate: the compiler re-validates."""
    leaky = A.make_asset_revision(
        "asset_leaky", "prop", "The Revolver",
        visual_core={"materials": ["Ben quickdraws six rounds into tomato cans"],
                     "geometry": ["heptagonal cylinder with six voids and a sealed "
                                  "seventh chamber"]},
        narrative_context="Ben quickdraws six rounds into tomato cans (Sc. 49).")
    r = compile_shot(one_entity_shot("e"), {"e": leaky})
    assert "quickdraws" not in r["prompt"]
    assert "tomato cans" not in r["prompt"]
    assert "heptagonal cylinder with six voids" in r["prompt"]
    # Held out of the prompt, never dropped in silence: the fact is flagged and
    # the shot is not "ready" until a reviewer resolves it.
    assert any("suspect_fact_flagged" in w for w in r["validation"]["warnings"])
    assert r["suspect_facts"], "the suspect fact must be reported, not discarded"
    assert r["readiness"]["state"] == "review_required"
    assert "suspect_visual_fact" in r["readiness"]["review_reasons"]


def test_compiler_is_deterministic_and_hashable():
    lib = {"e": v2_asset("hero_131")}
    a = compile_shot(one_entity_shot("e"), lib)
    b = compile_shot(one_entity_shot("e"), lib)
    assert a["prompt"] == b["prompt"]
    assert a["prompt_hash"] == b["prompt_hash"]
    assert a["request_fingerprint"] == b["request_fingerprint"]
    assert a["compiler_version"] == COMPILER_VERSION


# ---------------------------------------------------------------------------
# 5. resolver behaviour
# ---------------------------------------------------------------------------
def test_alias_matching_is_whole_name_not_substring():
    lib = [v2_asset("hero_131")]
    assert R.resolve_term("Benevolent", lib, kind="character")["matched"] is False
    assert R.resolve_term("ballroom", [v2_asset("hero_50")], kind="prop")["matched"] is False
    hit = R.resolve_term("Ben", lib, kind="character")
    assert hit["matched"] and hit["stage"] == "exact_alias"


def test_missing_asset_is_reported_as_unmatched_with_candidates():
    lib = [v2_asset("hero_50"), v2_asset("hero_65")]
    res, unmatched = R.resolve_all(
        [{"term": "dinosaur toy", "kind": "prop"},
         {"term": "Toyota Corolla", "kind": "prop"},
         {"term": "Ford F-250", "kind": "prop"}], lib)
    assert len(res) == 1 and res[0]["asset"]["asset_id"] == "legacy_hero_65"
    reasons = {u["requirement"]["term"]: u["reason"] for u in unmatched}
    assert reasons["dinosaur toy"] == "unmatched_entity"
    assert reasons["Toyota Corolla"] == "unmatched_entity"


def test_entity_class_constraint_blocks_a_cross_class_match():
    lib = [v2_asset("hero_131")]
    assert R.resolve_term("Ben", lib, kind="prop")["matched"] is False


def test_candidate_budget_reports_omissions():
    cands = list(range(20))
    kept, omitted = R.apply_budget(required=[1, 2], candidates=cands, limit=5)
    assert kept == [0, 1, 2, 3, 4] and omitted == list(range(5, 20))


# ---------------------------------------------------------------------------
# 6. capability declarations
# ---------------------------------------------------------------------------
def test_declared_sizes_satisfy_the_documented_openai_rules():
    for mid, decl in CAP.DECLARED.items():
        for ratio, size in decl["sizes"].items():
            ok, why = CAP._valid_openai_size(size)
            assert ok, (mid, ratio, why)


def test_declared_capabilities_match_the_live_registry():
    src = (REPO / "shot_dash.py").read_text(encoding="utf-8")
    models = {}
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "IMAGE_MODELS"
                for t in node.targets):
            models = ast.literal_eval(node.value)
    assert models, "IMAGE_MODELS not found in shot_dash.py"

    wider = {m: ("low", "medium", "high", "xhigh", "max")
             for m in ("gpt-image-2.5-sunburst", "gpt-image-2.5-flare")}
    live = CAP.from_shot_dash_registry(models, wider, ("low", "medium", "high"))
    for mid, decl in CAP.DECLARED.items():
        assert mid in live, "%s is declared but absent from IMAGE_MODELS" % mid
        assert decl["default_size"] == live[mid]["default_size"]
        assert tuple(decl["qualities"]) == tuple(live[mid]["qualities"])
    for mid in live:
        assert mid in CAP.DECLARED, "%s is registered but not declared" % mid


def test_unsupported_settings_fail_before_dispatch():
    errs, _ = CAP.validate_settings("gpt-image-2", quality="xhigh")
    assert any("quality_unsupported" in e for e in errs)
    errs, _ = CAP.validate_settings("gpt-image-2", size="1000x999")
    assert any("size_invalid" in e for e in errs)
    errs, _ = CAP.validate_settings("gpt-image-2", reference_count=1)
    assert any("references_unsupported" in e for e in errs)
    errs, _ = CAP.validate_settings("gpt-image-99")
    assert any("capability_unverified" in e for e in errs)
    errs = CAP.validate_operation("gpt-image-2", CAP.REFERENCE_CONDITIONED, 1)
    assert errs


def test_aspect_ratio_maps_to_a_declared_size_and_reports_mismatch():
    size, exact = CAP.map_aspect_to_size("gpt-image-2", "2.39:1")
    assert (size, exact) == ("2560x1072", True)
    size2, exact2 = CAP.map_aspect_to_size("gpt-image-2", "1.85:1")
    assert exact2 is False and size2 == "2560x1072"     # reported, not silently changed


# ---------------------------------------------------------------------------
# 7. schema, evidence and idempotence
# ---------------------------------------------------------------------------
def test_request_evidence_exists_for_failure_and_secrets_are_redacted(tmp_path):
    j = RequestJournal(tmp_path)
    snapshot = {
        "shot_uid": "shot_x",
        "prompt": "A continuous cinematic frame of Ben in the cabin doorway",
        "headers": {"Authorization": "Bearer sk-live-do-not-leak"},
        "callback": "https://example.com/hook?X-Amz-Signature=deadbeef&Expires=1",
        "provider": {"model": "gpt-image-2", "quality": "medium"},
    }
    j.write_snapshot("req_1", snapshot)
    j.append_event("req_1", {"state": "queued"})
    j.append_event("req_1", {"state": "running"})
    j.append_event("req_1", {"state": "blocked", "error": "moderation_block"})
    j.write_result("req_1", {"state": "blocked", "attempts": 1})

    got = j.read_snapshot("req_1")
    assert got["prompt"] == snapshot["prompt"]            # substantive content kept
    assert got["headers"]["Authorization"] == "[REDACTED]"
    assert "X-Amz-Signature" not in got["callback"]
    assert j.read_result("req_1")["state"] == "blocked"
    assert [e["state"] for e in j.read_events("req_1")] == ["queued", "running", "blocked"]
    with pytest.raises(FileExistsError):
        j.write_snapshot("req_1", snapshot)               # snapshots are immutable


def test_redact_secrets_keeps_prompt_text():
    obj = {"prompt": "Ben holds the revolver", "api_key": "sk-1", "nested": {"token": "t"}}
    out = redact_secrets(obj)
    assert out["prompt"] == "Ben holds the revolver"
    assert out["api_key"] == "[REDACTED]" and out["nested"]["token"] == "[REDACTED]"


def test_revision_store_is_immutable_and_reruns_are_idempotent(tmp_path):
    st = RevisionStore(tmp_path)
    obj = {"asset_id": "hero_131", "kind": "character", "name": "Ben"}
    rev, created = st.write_if_changed("assets", "hero_131", obj)
    assert (rev, created) == (1, True)

    rev2, created2 = st.write_if_changed("assets", "hero_131", obj)
    assert (rev2, created2) == (1, False)           # re-running makes no duplicate
    assert st.revisions("assets", "hero_131") == [1]

    rev3, _ = st.write_revision("assets", "hero_131",
                                {"asset_id": "hero_131", "kind": "character",
                                 "name": "Ben", "changed": True})
    assert rev3 == 2
    assert st.read_revision("assets", "hero_131", 1)["name"] == "Ben"
    assert "changed" not in st.read_revision("assets", "hero_131", 1)
    assert st.latest("assets", "hero_131")["changed"] is True


def test_safe_ids_are_path_safe():
    assert safe_id("Ben — Cabin / Mechanic") == "ben_cabin_mechanic"
    assert safe_id("../../etc/passwd") == "etc_passwd"
    assert safe_id("") == "x"
    assert "/" not in safe_id("hero/../../x") and ".." not in safe_id("hero/../x")


# ---------------------------------------------------------------------------
# 8. migration inventory
# ---------------------------------------------------------------------------
def test_fixture_library_covers_the_defect_assets():
    assert {"hero_1", "hero_131", "hero_65", "hero_64", "hero_81", "hero_50",
            "hero_41", "hero_47", "hero_85", "hero_62", "hero_83", "hero_20"
            } <= set(LEGACY)


def test_every_legacy_hero_converts_to_a_proposed_v2_revision():
    if not LIVE_HEROES.exists():
        pytest.skip("live hero library not present")
    heroes = json.loads(LIVE_HEROES.read_text(encoding="utf-8"))
    assert len(heroes) >= 134
    assert any(h["id"] == "hero_141" for h in heroes)

    leaked = []
    for hero in heroes:
        rev, review = A.asset_revision_from_legacy_hero(hero)
        assert rev["kind"] in A.KINDS
        assert rev["narrative_context"] == (hero.get("description") or "")
        assert rev["approval"]["state"] == "proposed"
        assert rev["provenance"]["legacy_description_sha256"]
        for field, values in rev["visual_core"].items():
            for v in values:
                if re.search(r"\(Sc\b", v, re.I):
                    leaked.append((hero["id"], field, v))
    assert leaked == [], "scene references leaked into a visual field: %s" % (leaked[:5],)
