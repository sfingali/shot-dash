"""Prop condition variants — the vehicle-state resolution (spec 5).

Scene ranges restrict ELIGIBILITY; the shot selects the condition. Two applicable
conditions is an ambiguity that must block, never a first-match win. These tests
pin that behaviour for props, which until now could not carry condition at all.
"""

from __future__ import annotations

from shotdash_v2.assets import asset_revision_from_legacy_hero, parse_variants
from shotdash_v2.asset_resolver import check_binding, resolve_variant

COROLLA = """COMMON BASE (invariant, shared by all variants):
Physical: Toyota Corolla family car.
Physical: Jack's child seat installed in the rear seating area.
Palette: Silver-gray body paint.

VARIANT — OPENING INTACT (Sc. 1-5):
Geometry: Intact roof and undamaged body panels.

VARIANT — OPENING ROOF IMPACT (Sc. 5):
Geometry: Roof caved inward into the passenger compartment.
Physical: Deployed driver's airbag.

VARIANT — RESET INTACT (Sc. 186-250):
Geometry: Intact roof and undamaged body panels.
"""


def revision(desc=COROLLA, name="Toyota Corolla", legacy_type="prop", asset_id="hero_test"):
    hero = {
        "id": asset_id,
        "name": name,
        "type": legacy_type,
        "category": "hero_props",
        "description": desc,
        "breakdown": "",
        "colors": "",
        "notes": "",
        "ref_image": "",
        "archived": False,
        "updated": "2026-10-13",
    }
    rev, review = asset_revision_from_legacy_hero(hero, asset_id=asset_id)
    return rev, review


def facts(rev, variant=None):
    """Every render fact for this asset: common base + one selected condition."""
    core = dict(rev.get("visual_core") or {})
    if variant is not None:
        for field, values in (variant.get("visual_core") or {}).items():
            core.setdefault(field, [])
            core[field] = list(core[field]) + list(values)
    return " ".join(str(v) for values in core.values() for v in values)


# --- a) a prop's variants parse, with their scene ranges ---------------------

def test_prop_variants_parse_with_scene_ranges():
    rev, _ = revision()
    variants = rev.get("variants") or []
    assert [v["name"] for v in variants] == [
        "OPENING INTACT", "OPENING ROOF IMPACT", "RESET INTACT"]
    assert [(v["applies"]["scene_start"], v["applies"]["scene_end"]) for v in variants] == [
        ("1", "5"), ("5", "5"), ("186", "250")]


def test_common_base_holds_only_the_shared_facts():
    rev, _ = revision()
    base = facts(rev)
    assert "Toyota Corolla family car" in base
    assert "child seat" in base
    # the damage and the airbag belong to conditions, never to the base
    assert "airbag" not in base
    assert "caved inward" not in base


# --- b) exactly one eligible condition resolves to it, and only it ----------

def test_single_eligible_variant_resolves_and_excludes_the_others():
    rev, _ = revision()
    variant, ambiguous = resolve_variant(rev, scene_order="200")
    assert ambiguous == []
    assert variant and variant["name"] == "RESET INTACT"
    selected = facts(rev, variant)
    assert "Intact roof" in selected
    assert "airbag" not in selected          # the opening wreck must not bleed in
    assert "caved inward" not in selected


# --- c) two eligible conditions is an ambiguity, not a guess -----------------

def test_two_eligible_variants_is_an_ambiguity_that_blocks():
    rev, _ = revision()
    variant, ambiguous = resolve_variant(rev, scene_order="5")
    assert variant is None
    assert sorted(ambiguous) == ["OPENING INTACT", "OPENING ROOF IMPACT"]
    errors = check_binding(rev, {"kind": "prop"}, scene_order="5")
    assert any(e.startswith("variant_ambiguous:") for e in errors), errors
    # and the reason names both candidates, so a human can rule
    joined = " ".join(errors)
    assert "OPENING INTACT" in joined and "OPENING ROOF IMPACT" in joined


# --- d) outside every window: common base only, no block ---------------------

def test_scene_outside_every_window_uses_the_base_without_blocking():
    rev, _ = revision()
    variant, ambiguous = resolve_variant(rev, scene_order="100")
    assert variant is None and ambiguous == []
    assert check_binding(rev, {"kind": "prop"}, scene_order="100") == []
    assert "Toyota Corolla family car" in facts(rev)


# --- e) the labelled-line rule is deterministic, base and variant -----------

def test_labelled_lines_become_typed_facts_with_provenance():
    rev, review = revision()
    base_core = rev["visual_core"]
    assert "Toyota Corolla family car" in base_core["physical"]
    assert "Jack's child seat installed in the rear seating area" in base_core["physical"]
    assert "Silver-gray body paint" in base_core["palette"]
    impact = [v for v in rev["variants"] if v["name"] == "OPENING ROOF IMPACT"][0]
    assert "Roof caved inward into the passenger compartment" in impact["visual_core"]["geometry"]
    assert "Deployed driver's airbag" in impact["visual_core"]["physical"]
    # nothing labelled is left for a human to reconcile
    unreconciled = " ".join(str(u) for u in (rev.get("unreconciled") or []))
    assert "Toyota Corolla family car" not in unreconciled
    assert not any(r.get("reason") == "unclassified_clauses" for r in review), review


# --- f) characters are unaffected -------------------------------------------

def test_character_variants_still_behave_as_before():
    desc = ("COMMON BASE: A lean, weathered man in his forties.\n\n"
            "VARIANT — MOTEL (Sc. 120-160):\nPhysical: Wearing a dress shirt.\n")
    rev, _ = revision(desc=desc, name="Ben", legacy_type="character", asset_id="hero_ben")
    assert [v["name"] for v in rev.get("variants") or []] == ["MOTEL"]
    variant, ambiguous = resolve_variant(rev, scene_order="130")
    assert variant and variant["name"] == "MOTEL" and ambiguous == []


def test_parse_variants_requires_a_kind_and_uses_it_for_extraction():
    # the old single-argument call is gone on purpose: extraction rules are per kind
    import inspect

    params = list(inspect.signature(parse_variants).parameters)
    assert params[:2] == ["text", "kind"]
