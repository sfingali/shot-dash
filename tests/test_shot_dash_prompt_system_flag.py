"""Flagged integration tests for the live v2 prompt dispatch."""

import builtins
import json
import subprocess
import sys
from pathlib import Path

import pytest

import shot_dash


REPO = Path(__file__).resolve().parents[1]
HERO_FIXTURE = REPO / "tests" / "fixtures" / "v2_legacy_heroes.json"


@pytest.fixture
def prompt_project(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    project_root.mkdir()
    (project_root / "hero_assets.json").write_text(
        HERO_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8"
    )
    project = {
        "name": "prompt-flag-fixture",
        "look": shot_dash.LEGACY_LOOK,
        "aspect_ratio": "2.39:1",
        "model": "gpt-image-2",
        "quality": "medium",
    }
    monkeypatch.setattr(shot_dash, "active_project", lambda: project)
    monkeypatch.setattr(shot_dash, "project_dir", lambda name: str(project_root))
    monkeypatch.setattr(shot_dash, "canon_scene_text", lambda scene: "")
    monkeypatch.delenv("SHOTDASH_PROMPT_SYSTEM", raising=False)
    return project_root


def _row(**overrides):
    row = {
        "scene_number": "6",
        "shot_number": "1",
        "generation_number": "1",
        "verbatim_instructions": "A quiet frame in the driveway.",
        "lens": "35mm",
        "location": "EXT. DRIVEWAY - DAY",
        "hero_tags": "Subaru Forester",
        "aspect_ratio": "2.39:1",
        "ratio": "2.39:1",
        "model": "gpt-image-2",
        "quality": "medium",
        "output_file": "shot_sc_06_v1.png",
        "prompt": "",
        "curated_description": "A quiet frame in the driveway.",
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("flag", [None, "v1"])
def test_v1_flag_or_absent_preserves_literal_prompt_assembly(
    prompt_project, monkeypatch, flag
):
    fixture_hero = {
        "id": "hero_fixture",
        "name": "Fixture Hero",
        "type": "character",
        "description": "A precise fixture hero",
    }
    monkeypatch.setattr(shot_dash, "load_heroes", lambda: [fixture_hero])
    if flag is None:
        monkeypatch.delenv("SHOTDASH_PROMPT_SYSTEM", raising=False)
    else:
        monkeypatch.setenv("SHOTDASH_PROMPT_SYSTEM", flag)

    hero_row = _row(
        hero_tags="hero_fixture",
        curated_description="A quiet frame in the driveway",
    )
    assert shot_dash.build_generation_prompt(hero_row) == (
        "A quiet frame in the driveway. Shot with 35mm lens. "
        "EXT. DRIVEWAY - DAY. Keep this element exactly consistent — "
        "Fixture Hero (character): A precise fixture hero. Desaturated palette, "
        "cool shadows. Photorealistic cinematic still from an indie horror film. "
        "Scope 2.39:1. No text, no watermark, no logos."
    )

    short_circuit = {"curated_description": "No text, no watermark, no logos"}
    assert shot_dash.build_generation_prompt(short_circuit) == (
        "No text, no watermark, no logos"
    )


def test_v2_flag_compiles_instead_of_using_stored_prompt_or_curated_backstory(
    prompt_project, monkeypatch
):
    row = _row(
        prompt="STORED V1 PROMPT MUST NOT BE USED",
        curated_description="LEGACY BACKSTORY MUST NOT BE USED",
    )
    monkeypatch.delenv("SHOTDASH_PROMPT_SYSTEM", raising=False)
    v1_prompt = shot_dash.build_generation_prompt(row)

    monkeypatch.setenv("SHOTDASH_PROMPT_SYSTEM", "v2")
    v2_prompt = shot_dash.build_generation_prompt(row)

    assert v2_prompt != v1_prompt
    assert "STORED V1 PROMPT" not in v2_prompt
    assert "LEGACY BACKSTORY" not in v2_prompt
    assert "A quiet frame in the driveway" in v2_prompt


def test_v2_unmatched_corolla_is_blocked_without_v1_fallback(
    prompt_project, monkeypatch
):
    monkeypatch.setenv("SHOTDASH_PROMPT_SYSTEM", "v2")
    row = _row(
        hero_tags="",
        verbatim_instructions="A gray Toyota Corolla waits in the driveway.",
        curated_description="A gray Toyota Corolla waits in the driveway.",
    )

    with pytest.raises(shot_dash.ApiError, match="required_entity_unmatched"):
        shot_dash.build_generation_prompt(row)


def test_v2_review_required_prompt_is_returned_and_journalled(
    prompt_project, monkeypatch
):
    monkeypatch.setenv("SHOTDASH_PROMPT_SYSTEM", "v2")
    row = _row(
        hero_tags="",
        output_file="review_sc_06_v1.png",
        verbatim_instructions="Ben rewinds the tape, then presses play.",
        curated_description="LEGACY REVIEW BACKSTORY",
    )

    prompt = shot_dash.build_generation_prompt(row)

    assert prompt
    journal = prompt_project / "prompt_journal.jsonl"
    lines = journal.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["output_file"] == "review_sc_06_v1.png"
    assert event["scene_number"] == "6"
    assert event["compiler_version"] == "2.0.0"
    assert event["readiness_state"] == "review_required"
    assert "sequence_split_into_keyframes" in event["review_reasons"]
    assert event["prompt_hash"]
    assert event["request_fingerprint"]
    assert event["timestamp"]


def test_import_isolation_and_missing_v2_failure_surface(prompt_project, monkeypatch):
    code = (
        "import sys; import shot_dash; "
        "assert not any(n == 'shotdash_v2' or n.startswith('shotdash_v2.') "
        "for n in sys.modules)"
    )
    subprocess.run([sys.executable, "-c", code], cwd=REPO, check=True)

    monkeypatch.setenv("SHOTDASH_PROMPT_SYSTEM", "v2")
    real_import = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name == "shotdash_v2" or name.startswith("shotdash_v2."):
            raise ModuleNotFoundError("simulated missing shotdash_v2")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    with pytest.raises(ModuleNotFoundError, match="simulated missing"):
        shot_dash.build_generation_prompt(_row())
