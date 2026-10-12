"""Board-row migration tests for the inert v2 legacy adapter."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

from shotdash_v2.legacy_adapter import (
    board_row_to_record,
    compile_board_row,
    load_library,
)


REPO = Path(__file__).resolve().parents[1]
HEROES = REPO / "tests" / "fixtures" / "v2_legacy_heroes.json"
LIB = load_library(HEROES)


def row(**overrides):
    base = {
        "scene_number": "6",
        "shot_number": "1",
        "generation_number": "1",
        "verbatim_instructions": "A quiet frame in the driveway.",
        "lens": "35mm",
        "ratio": "2.39:1",
        "aspect_ratio": "2.39:1",
        "quality": "medium",
        "characters": "",
        "location": "EXT. DRIVEWAY - DAY",
        "hero_tags": "",
        "model": "gpt-image-2",
        "prompt": "legacy prompt that must not be used",
        "curated_description": "legacy curation that must not be used",
    }
    base.update(overrides)
    return base


def test_same_board_row_compiles_to_an_identical_prompt_hash():
    board = row(verbatim_instructions="A quiet frame in the driveway.")
    first = compile_board_row(board, LIB)
    second = compile_board_row(board, LIB)
    assert first["prompt_hash"] == second["prompt_hash"]
    assert first["request_fingerprint"] == second["request_fingerprint"]


def test_corolla_does_not_bind_the_only_forester_asset():
    board = row(
        verbatim_instructions="A gray Toyota Corolla waits in the driveway.",
        hero_tags="Subaru Forester",
    )
    record = board_row_to_record(board, LIB)
    assert [source["name"] for source in record["canon_text_sources"]] == [
        "Subaru Forester"
    ]

    result = compile_board_row(board, LIB)
    assert result["readiness"]["state"] == "blocked"
    assert not any(
        finding["status"] == "accepted"
        and finding["name"] == "Subaru Forester"
        for finding in result["binding_findings"]
    )
    assert any("required_entity_unmatched: Toyota Corolla" in reason
               for reason in result["blocked_reasons"])
    assert "Forester" not in result["prompt"]


def test_row_without_hero_tags_or_asset_mentions_compiles_as_a_plain_frame():
    result = compile_board_row(
        row(verbatim_instructions="A quiet empty room with soft morning light."),
        LIB,
    )
    assert result["prompt"]
    assert result["readiness"]["state"] == "ready_to_render"
    assert result["binding_findings"] == []


def test_then_chain_is_split_into_keyframes_before_compile():
    result = compile_board_row(
        row(verbatim_instructions="Ben rewinds the tape, then presses play."),
        LIB,
    )
    assert result["readiness"]["state"] == "review_required"
    assert "sequence_split_into_keyframes" in result["review_reasons"]
    assert not result["blocked_reasons"]
    assert " then " not in result["prompt"].lower()


def test_bound_asset_migration_issue_requires_review_but_is_not_a_compile_block():
    board = row(
        verbatim_instructions="The Subaru Forester is parked in the driveway.",
        hero_tags="Subaru Forester",
    )
    result = compile_board_row(board, LIB)
    assert result["blocked_reasons"] == []
    assert result["readiness"]["state"] == "review_required"
    assert any(reason.endswith(":unclassified_clauses")
               or reason.endswith(":no_visual_facts_extracted")
               for reason in result["review_reasons"])


def test_legacy_adapter_and_the_v2_package_do_not_import_the_live_app():
    code = (
        "import sys; import shotdash_v2.legacy_adapter; "
        "assert 'shot_dash' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], cwd=REPO, check=True)

    for path in (REPO / "shotdash_v2").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        assert all(not name == "shot_dash" and not name.startswith("shot_dash.")
                   for name in imported), path
