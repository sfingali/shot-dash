"""Pytest suite for the Shot Dash backend (shot_dash.py).

These tests import shot_dash as a module only.  The server is only started
from ``if __name__ == "__main__"``, so importing the module never binds a
socket.
"""

import base64
import csv
import io
import os
import json
import threading
import time
import zipfile

import pytest

import shot_dash


def _missing_columns(existing):
    """Columns from CSV_COLUMNS that are missing from *existing*."""
    return [c for c in shot_dash.CSV_COLUMNS if c not in existing]


@pytest.fixture
def isolated_csv(tmp_path, monkeypatch):
    """Point shot_dash's CSV path at a temp file for the duration of a test."""
    csv_file = tmp_path / "shots.csv"

    def _csv_path():
        return str(csv_file)

    monkeypatch.setattr(shot_dash, "csv_path", _csv_path)
    return csv_file


@pytest.fixture
def isolated_frames(tmp_path, monkeypatch):
    """Point shot_dash's frames dir at a temp dir."""
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()

    def _frames_dir():
        return str(frames_dir)

    monkeypatch.setattr(shot_dash, "frames_dir", _frames_dir)
    return frames_dir


def test_csv_auto_migration_adds_missing_columns(tmp_path, monkeypatch):
    # A legacy CSV only has a few columns.  read_csv should return the legacy
    # fieldnames followed by every missing CSV_COLUMNS entry, and each row
    # should be padded with "" for the new columns.
    legacy_csv = tmp_path / "legacy.csv"
    legacy_csv.write_text(
        "scene_number,shot_number,output_file\n"
        "1,1,shot_010_001.png\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(shot_dash, "csv_path", lambda: str(legacy_csv))

    rows, fieldnames = shot_dash.read_csv()

    legacy_columns = ["scene_number", "shot_number", "output_file"]
    missing = _missing_columns(legacy_columns)
    assert fieldnames == legacy_columns + missing
    assert len(fieldnames) == len(shot_dash.CSV_COLUMNS)
    # The model column was added after the original CSV schema; auto-migration
    # must append it in memory and pad every legacy row with "" for it.
    assert "model" in shot_dash.CSV_COLUMNS
    assert "model" in fieldnames
    assert "carry_over" in shot_dash.CSV_COLUMNS
    assert "carry_over" in fieldnames
    assert rows == [{
        "scene_number": "1",
        "shot_number": "1",
        "output_file": "shot_010_001.png",
        **{c: "" for c in missing},
    }]

    # read_csv only migrates in memory; the next write persists the new
    # columns.  Do that write now and verify the file header grows too.
    with shot_dash.CSV_LOCK:
        shot_dash.write_csv(rows, fieldnames)

    with open(legacy_csv, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        assert reader.fieldnames == fieldnames
        assert set(reader.fieldnames) == set(shot_dash.CSV_COLUMNS)
        persisted = next(reader)
    assert persisted["output_file"] == "shot_010_001.png"
    assert persisted["verbatim_instructions"] == ""
    assert persisted["model"] == ""
    assert persisted["carry_over"] == ""

    # And an empty legacy CSV migrates to the full fieldname list as well.
    empty_csv = tmp_path / "empty.csv"
    empty_csv.write_text("scene_number,status\n", encoding="utf-8")
    monkeypatch.setattr(shot_dash, "csv_path", lambda: str(empty_csv))

    rows, fieldnames = shot_dash.read_csv()
    assert rows == []
    assert fieldnames == ["scene_number", "status"] + _missing_columns(
        ["scene_number", "status"]
    )


def test_requested_model_defaults_and_validates():
    # /api/generate and /api/edit read 'model' from the payload. Missing or
    # blank defaults to gpt-image-2; a known alternative passes through; an
    # unknown model is rejected with the same ApiError style as quality.
    assert shot_dash.requested_model({}) == "gpt-image-2"
    assert shot_dash.requested_model({"model": ""}) == "gpt-image-2"
    assert shot_dash.requested_model({"model": "gpt-image-2"}) == "gpt-image-2"
    assert shot_dash.requested_model({"model": "gpt-image-1"}) == "gpt-image-1"
    with pytest.raises(shot_dash.ApiError):
        shot_dash.requested_model({"model": "dall-e-3"})


def test_next_version_name_bumps_and_avoids_collisions(
    isolated_frames, monkeypatch
):
    frames = isolated_frames
    monkeypatch.setattr(shot_dash, "file_prefix", lambda: "shot")

    # Blank old_file: the first version name for a scene is _v1.
    name, ver = shot_dash.next_version_name("", "01", rows=[])
    assert (name, ver) == ("shot_sc_01_v1.png", 1)

    # If that name is already in the CSV, v1 is uniquified.
    name, ver = shot_dash.next_version_name(
        "", "01", rows=[{"output_file": "shot_sc_01_v1.png"}]
    )
    assert name == "shot_sc_01_v1_2.png"
    assert ver == 1

    # If both _v1 and _v1_2 are taken (CSV and disk), keep going until free.
    (frames / "shot_sc_01_v1.png").write_text("x", encoding="utf-8")
    name, ver = shot_dash.next_version_name(
        "",
        "01",
        rows=[
            {"output_file": "shot_sc_01_v1.png"},
            {"output_file": "shot_sc_01_v1_2.png"},
        ],
    )
    assert name == "shot_sc_01_v1_3.png"

    # An already-versioned shot bumps _vN by one.
    name, ver = shot_dash.next_version_name("shot_sc_01_v6.png", "01", rows=[])
    assert (name, ver) == ("shot_sc_01_v7.png", 7)

    # Collisions in the CSV skip taken versions.
    name, ver = shot_dash.next_version_name(
        "shot_sc_01_v6.png",
        "01",
        rows=[{"output_file": "shot_sc_01_v7.png"}],
    )
    assert (name, ver) == ("shot_sc_01_v8.png", 8)

    # Collisions on disk skip taken versions too.
    (frames / "shot_sc_01_v8.png").write_text("x", encoding="utf-8")
    name, ver = shot_dash.next_version_name(
        "shot_sc_01_v6.png",
        "01",
        rows=[{"output_file": "shot_sc_01_v7.png"}],
    )
    assert (name, ver) == ("shot_sc_01_v9.png", 9)

    # Files without a _vN token start a v2 chain.
    name, ver = shot_dash.next_version_name("custom.png", "01", rows=[])
    assert (name, ver) == ("custom_v2.png", 2)

    # A copy-chain duplicate keeps its suffix on the next version.
    name, ver = shot_dash.next_version_name(
        "shot_sc_01_v6_copy.png", "01", rows=[]
    )
    assert (name, ver) == ("shot_sc_01_v7_copy.png", 7)


def test_next_version_name_semantic_base_names(
    isolated_frames, monkeypatch
):
    monkeypatch.setattr(shot_dash, "file_prefix", lambda: "waif")

    # Scene + location produce a short semantic base: waif_s042_lodge_v1.png.
    name, ver = shot_dash.next_version_name(
        "", "42", rows=[], location="INT. LODGE ROOM - CABIN - DAY"
    )
    assert (name, ver) == ("waif_s042_lodge_v1.png", 1)

    # Numeric scene ids are zero-padded to three digits so they sort
    # textually as well as numerically.
    name, ver = shot_dash.next_version_name(
        "", "7", rows=[], location="Motel Room"
    )
    assert (name, ver) == ("waif_s007_motel_v1.png", 1)

    # The same collision-free v1 uniquification applies to semantic names.
    (isolated_frames / "waif_s042_lodge_v1.png").write_text(
        "x", encoding="utf-8"
    )
    name, ver = shot_dash.next_version_name(
        "", "42", rows=[], location="INT. LODGE ROOM - CABIN - DAY"
    )
    assert name == "waif_s042_lodge_v1_2.png"
    assert ver == 1


def test_next_version_name_semantic_falls_back_to_legacy_scheme(
    isolated_frames, monkeypatch
):
    monkeypatch.setattr(shot_dash, "file_prefix", lambda: "waif")

    # Missing location falls back to the legacy scene-only scheme.
    name, ver = shot_dash.next_version_name("", "42", rows=[])
    assert (name, ver) == ("waif_sc_42_v1.png", 1)

    # Missing scene falls back to the legacy XX placeholder too.
    name, ver = shot_dash.next_version_name(
        "", "", rows=[], location="Lodge"
    )
    assert (name, ver) == ("waif_sc_XX_v1.png", 1)


def test_next_version_name_bump_preserves_legacy_base_with_location(
    isolated_frames, monkeypatch
):
    monkeypatch.setattr(shot_dash, "file_prefix", lambda: "waif")

    # Backward compatibility: when a legacy output_file already exists,
    # bumping must preserve its base (and _vN position) even when a
    # semantic location is available; otherwise existing version_history
    # entries and _frame_url lookups would point at the wrong chain.
    name, ver = shot_dash.next_version_name(
        "waif_sc_47_v2.png", "47", rows=[],
        location="INT. PICKUP (MOVING) - DAY",
    )
    assert (name, ver) == ("waif_sc_47_v3.png", 3)


class _JsonStub:
    """Minimal stand-in for Handler._json during api_duplicate tests."""

    def __init__(self):
        self.payload = None

    def _json(self, payload):
        self.payload = payload


def test_duplicate_copy_chain_gets_non_stacked_name(
    isolated_csv, isolated_frames
):
    original = "shot_sc_01_v6.png"
    rows = [{c: "" for c in shot_dash.CSV_COLUMNS}]
    rows[0].update(
        scene_number="01",
        shot_number="1",
        output_file=original,
        status="generated",
    )
    with shot_dash.CSV_LOCK:
        shot_dash.write_csv(rows, list(shot_dash.CSV_COLUMNS))

    first = _JsonStub()
    shot_dash.Handler.api_duplicate(first, {"output_file": original})
    assert first.payload["row"]["output_file"] == "shot_sc_01_v6_copy.png"

    second = _JsonStub()
    shot_dash.Handler.api_duplicate(second, {"output_file": original})
    assert second.payload["row"]["output_file"] == "shot_sc_01_v6_copy2.png"
    assert not second.payload["row"]["output_file"].endswith("_copy_copy.png")


def test_duplicate_of_copy_never_stacks_copy_suffix(
    isolated_csv, isolated_frames
):
    original = "shot_sc_01_v6.png"
    rows = [{c: "" for c in shot_dash.CSV_COLUMNS}]
    rows[0].update(
        scene_number="01",
        shot_number="1",
        output_file=original,
        status="generated",
    )
    with shot_dash.CSV_LOCK:
        shot_dash.write_csv(rows, list(shot_dash.CSV_COLUMNS))

    first = _JsonStub()
    shot_dash.Handler.api_duplicate(first, {"output_file": original})
    first_copy = first.payload["row"]["output_file"]
    assert first_copy == "shot_sc_01_v6_copy.png"

    # Duplicating the copy must join the same numbered copy chain instead
    # of stacking another _copy suffix.
    second = _JsonStub()
    shot_dash.Handler.api_duplicate(second, {"output_file": first_copy})
    assert second.payload["row"]["output_file"] == "shot_sc_01_v6_copy2.png"
    assert "_copy_copy" not in second.payload["row"]["output_file"]

    # And the chain keeps numbering cleanly from there.
    third = _JsonStub()
    shot_dash.Handler.api_duplicate(
        third, {"output_file": second.payload["row"]["output_file"]}
    )
    assert third.payload["row"]["output_file"] == "shot_sc_01_v6_copy3.png"
    assert "_copy_copy" not in third.payload["row"]["output_file"]


def test_swap_version_keeps_consuming_version_history_filenames(
    isolated_csv, isolated_frames
):
    # Backward compatibility: swap_version compares against version_history
    # and moves the current output_file into that same JSON list. Filenames
    # produced by the new naming logic must still work with this flow.
    rows = [{c: "" for c in shot_dash.CSV_COLUMNS}]
    rows[0].update(
        scene_number="01",
        shot_number="1",
        output_file="shot_sc_01_v7.png",
        status="generated",
        version_history='["shot_sc_01_v6.png"]',
    )
    with shot_dash.CSV_LOCK:
        shot_dash.write_csv(rows, list(shot_dash.CSV_COLUMNS))

    (isolated_frames / "shot_sc_01_v6.png").write_text("v6", encoding="utf-8")
    (isolated_frames / "shot_sc_01_v7.png").write_text("v7", encoding="utf-8")

    stub = _JsonStub()
    shot_dash.Handler.api_swap_version(
        stub, {"output_file": "shot_sc_01_v7.png",
               "swap_file": "shot_sc_01_v6.png"}
    )

    assert stub.payload["current"] == "shot_sc_01_v6.png"
    assert stub.payload["history"] == ["shot_sc_01_v7.png"]

    # The CSV row itself is updated too.
    with shot_dash.CSV_LOCK:
        rows, _ = shot_dash.read_csv()
    assert rows[0]["output_file"] == "shot_sc_01_v6.png"
    assert rows[0]["version_history"] == '["shot_sc_01_v7.png"]'


def test_csv_roundtrip_preserves_multiline_fields(isolated_csv):
    rows = [
        {c: "" for c in shot_dash.CSV_COLUMNS}
        for _ in range(2)
    ]
    rows[0].update(
        scene_number="10",
        shot_number="1",
        generation_number="1",
        verbatim_instructions="First line\nSecond line, with a comma",
        fountain_text='He said, "No text, no watermark"\n\nThen he left.',
        curated_description="A quiet room.\nDim light.",
    )
    rows[1].update(
        scene_number="10",
        shot_number="2",
        generation_number="1",
        output_file="shot_010_002_v2.png",
        status="generated",
    )

    with shot_dash.CSV_LOCK:
        shot_dash.write_csv(rows, list(shot_dash.CSV_COLUMNS))
        read_rows, fieldnames = shot_dash.read_csv()

    assert fieldnames == shot_dash.CSV_COLUMNS
    assert len(read_rows) == 2
    assert read_rows[0]["verbatim_instructions"] == (
        "First line\nSecond line, with a comma"
    )
    assert read_rows[0]["fountain_text"] == (
        'He said, "No text, no watermark"\n\nThen he left.'
    )
    assert read_rows[0]["curated_description"] == "A quiet room.\nDim light."
    assert read_rows[1]["output_file"] == "shot_010_002_v2.png"

    # Re-read the raw file with the stdlib csv module to prove the CSV text
    # itself is valid and the newlines are properly quoted.
    with open(isolated_csv, newline="", encoding="utf-8") as f:
        raw_rows = list(csv.DictReader(f))
    assert raw_rows[0]["verbatim_instructions"] == (
        "First line\nSecond line, with a comma"
    )
    assert raw_rows[0]["fountain_text"] == (
        'He said, "No text, no watermark"\n\nThen he left.'
    )


def test_carry_over_instruction_builder_checked_and_unchecked():
    keys = [r["key"] for r in shot_dash.CARRY_OVER_RULES]
    assert keys == [
        "composition", "characters", "lighting",
        "color_palette", "lens_look", "background_setting",
    ]

    all_checked = {k: True for k in keys}
    instructions = shot_dash.build_carry_over_instructions(all_checked)
    assert instructions[0] == (
        "Keep the composition and framing IDENTICAL to the source image"
    )
    assert all("IDENTICAL to the source image" in i for i in instructions)

    all_unchecked = {k: False for k in keys}
    instructions = shot_dash.build_carry_over_instructions(all_unchecked)
    assert instructions[0] == "Composition may change freely"
    assert instructions[3] == "Color palette may change freely"
    assert all("may change freely" in i for i in instructions)

    # A JSON string is accepted too (the CSV stores this column as JSON).
    mixed = json.dumps({"composition": False, "characters": True})
    instructions = shot_dash.build_carry_over_instructions(mixed)
    assert instructions[0] == "Composition may change freely"
    assert instructions[1] == (
        "Keep the characters IDENTICAL to the source image"
    )
    # Unmentioned options keep the legacy default (preserve).
    assert instructions[2] == "Keep the lighting IDENTICAL to the source image"

    # A blank/missing value defaults every box to checked, preserving the
    # original "keep everything else the same" edit behaviour.
    assert shot_dash.build_carry_over_instructions({}) == \
        shot_dash.build_carry_over_instructions(all_checked)
    assert shot_dash.build_carry_over_instructions(None) == \
        shot_dash.build_carry_over_instructions(all_checked)


def test_carry_over_column_migrates_and_persists(isolated_csv, isolated_frames):
    # A legacy CSV without the carry_over column must read as "" and gain the
    # column on the next write.
    isolated_csv.write_text(
        "scene_number,shot_number,output_file\n"
        "1,1,shot_sc_01_v1.png\n",
        encoding="utf-8",
    )
    with shot_dash.CSV_LOCK:
        rows, fieldnames = shot_dash.read_csv()
        assert "carry_over" in fieldnames
        assert rows[0]["carry_over"] == ""
        shot_dash.write_csv(rows, fieldnames)

    with open(isolated_csv, newline="", encoding="utf-8") as f:
        migrated = next(csv.DictReader(f))
    assert migrated["carry_over"] == ""

    # A successful edit persists the normalized JSON checkbox set on the new
    # shot row, so re-edits default to the last used set.
    carry_over_json = json.dumps({
        "composition": False,
        "characters": True,
        "lighting": True,
        "color_palette": True,
        "lens_look": False,
        "background_setting": True,
    })
    output_file, new_v, history = shot_dash._commit_edit(
        "shot_sc_01_v1.png", b"edited-frame-bytes", "make it darker",
        "medium", "gpt-image-2", carry_over_json,
    )
    assert output_file == "shot_sc_01_v2.png"
    assert new_v == 2
    # clean_version_history drops files that do not exist on disk; the
    # source frame was only a CSV row in this test.
    assert history == []

    with shot_dash.CSV_LOCK:
        rows, _ = shot_dash.read_csv()
    assert rows[0]["carry_over"] == carry_over_json
    assert json.loads(rows[0]["carry_over"])["composition"] is False
    assert json.loads(rows[0]["carry_over"])["characters"] is True


def test_concurrent_edits_same_shot_all_succeed_and_versions_unique(
    isolated_csv, isolated_frames
):
    """Reproduce the check-then-act version race: N threads bump the same
    shot at once. Before the fix, only the first commit succeeds and the
    rest fail because they look the shot up by the stale source filename
    after it has already advanced to _v2.
    """
    source = "shot_sc_01_v1.png"
    (isolated_frames / source).write_text("source-v1", encoding="utf-8")
    rows = [{c: "" for c in shot_dash.CSV_COLUMNS}]
    rows[0].update(
        scene_number="01",
        shot_number="1",
        output_file=source,
        status="generated",
    )
    with shot_dash.CSV_LOCK:
        shot_dash.write_csv(rows, list(shot_dash.CSV_COLUMNS))

    n_threads = 8
    barrier = threading.Barrier(n_threads)
    results = []

    def worker(i):
        barrier.wait(timeout=10)
        try:
            out_file, new_v, _history = shot_dash._commit_edit(
                source,
                ("edited-bytes-%d" % i).encode(),
                "make it darker",
                "medium",
                "gpt-image-2",
            )
            results.append(("ok", out_file, new_v))
        except Exception as exc:  # noqa: BLE001 - record any failure
            results.append(("err", type(exc).__name__, str(exc)))

    threads = [
        threading.Thread(target=worker, args=(i,)) for i in range(n_threads)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not any(t.is_alive() for t in threads), \
        "a concurrent edit thread is still running"
    failures = [r for r in results if r[0] != "ok"]
    assert not failures, "concurrent same-shot edits failed: %r" % failures
    outputs = [r[1] for r in results]
    assert len(outputs) == n_threads
    assert len(set(outputs)) == n_threads, \
        "duplicate output files were allocated: %r" % outputs
    versions = sorted(r[2] for r in results)
    assert versions == list(range(2, 2 + n_threads)), versions


def test_concurrent_generates_same_shot_all_succeed_and_versions_unique(
    isolated_csv, isolated_frames, monkeypatch
):
    """The same race through Handler.api_generate with a mock OpenAI call.

    The fake OpenAI call holds every thread at a barrier until all of them
    have resolved the shot and captured their identity. Then they all race
    into the post-generation commit; every one must succeed with a distinct
    version.
    """
    source = "shot_sc_01_v1.png"
    (isolated_frames / source).write_text("source-v1", encoding="utf-8")
    rows = [{c: "" for c in shot_dash.CSV_COLUMNS}]
    rows[0].update(
        scene_number="01",
        shot_number="1",
        output_file=source,
        status="generated",
        prompt="test prompt",
    )
    with shot_dash.CSV_LOCK:
        shot_dash.write_csv(rows, list(shot_dash.CSV_COLUMNS))

    n_threads = 8
    barrier = threading.Barrier(n_threads)
    counter = {"n": 0}

    def fake_require_openai_key():
        return "test-key"

    def fake_openai_generate_image(prompt, key, quality, model):
        barrier.wait(timeout=10)
        counter["n"] += 1
        return ("generated-bytes-%d" % counter["n"]).encode()

    monkeypatch.setattr(shot_dash, "require_openai_key",
                        fake_require_openai_key)
    monkeypatch.setattr(shot_dash, "openai_generate_image",
                        fake_openai_generate_image)
    # autofill_shot consults active_project(); keep it off the WAIF canon
    # tables during this threaded unit test.
    monkeypatch.setattr(
        shot_dash, "active_project",
        lambda: {"name": "test-project", "quality": "medium",
                 "model": "gpt-image-2", "file_prefix": "shot"},
    )

    results = []

    def worker(i):
        try:
            stub = _JsonStub()
            shot_dash.Handler.api_generate(
                stub,
                {"output_file": source, "quality": "medium",
                 "model": "gpt-image-2"},
            )
            results.append(("ok", stub.payload["output_file"],
                            stub.payload["version"]))
        except Exception as exc:  # noqa: BLE001 - record any failure
            results.append(("err", type(exc).__name__, str(exc)))

    threads = [
        threading.Thread(target=worker, args=(i,)) for i in range(n_threads)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not any(t.is_alive() for t in threads), \
        "a concurrent generate thread is still running"
    failures = [r for r in results if r[0] != "ok"]
    assert not failures, "concurrent same-shot generates failed: %r" % failures
    outputs = [r[1] for r in results]
    assert len(outputs) == n_threads
    assert len(set(outputs)) == n_threads, \
        "duplicate output files were allocated: %r" % outputs
    versions = sorted(r[2] for r in results)
    assert versions == list(range(2, 2 + n_threads)), versions

    with shot_dash.CSV_LOCK:
        rows, _ = shot_dash.read_csv()
    history = json.loads(rows[0]["version_history"])
    assert len(history) == n_threads
    assert len(set(history)) == n_threads


def test_different_shots_generate_concurrently(
    isolated_csv, isolated_frames, monkeypatch
):
    """Version allocation must not serialize different shots' OpenAI calls.

    The fake OpenAI call tracks how many generations are in flight and uses
    a barrier so the test would deadlock/fail if api_generate held CSV_LOCK
    across the whole generation path. Both shots should generate at the
    same time and each get their own v2 file.
    """
    sources = ["shot_sc_01_v1.png", "shot_sc_02_v1.png"]
    rows = []
    for i, source in enumerate(sources, 1):
        (isolated_frames / source).write_text("source", encoding="utf-8")
        row = {c: "" for c in shot_dash.CSV_COLUMNS}
        row.update(
            scene_number="0%d" % i,
            shot_number=str(i),
            output_file=source,
            status="generated",
            prompt="test prompt",
        )
        rows.append(row)
    with shot_dash.CSV_LOCK:
        shot_dash.write_csv(rows, list(shot_dash.CSV_COLUMNS))

    barrier = threading.Barrier(len(sources))
    state_lock = threading.Lock()
    state = {"in_flight": 0, "max_in_flight": 0}

    def fake_require_openai_key():
        return "test-key"

    def fake_openai_generate_image(prompt, key, quality, model):
        with state_lock:
            state["in_flight"] += 1
            state["max_in_flight"] = max(
                state["max_in_flight"], state["in_flight"]
            )
        barrier.wait(timeout=10)
        time.sleep(0.05)  # keep both calls overlapping for a moment
        with state_lock:
            state["in_flight"] -= 1
        return b"generated-bytes"

    monkeypatch.setattr(shot_dash, "require_openai_key",
                        fake_require_openai_key)
    monkeypatch.setattr(shot_dash, "openai_generate_image",
                        fake_openai_generate_image)
    monkeypatch.setattr(
        shot_dash, "active_project",
        lambda: {"name": "test-project", "quality": "medium",
                 "model": "gpt-image-2", "file_prefix": "shot"},
    )

    results = []

    def worker(i):
        try:
            stub = _JsonStub()
            shot_dash.Handler.api_generate(
                stub,
                {"output_file": sources[i], "quality": "medium",
                 "model": "gpt-image-2"},
            )
            results.append(("ok", stub.payload["output_file"]))
        except Exception as exc:  # noqa: BLE001 - record any failure
            results.append(("err", type(exc).__name__, str(exc)))

    threads = [
        threading.Thread(target=worker, args=(i,))
        for i in range(len(sources))
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not any(t.is_alive() for t in threads), \
        "a different-shot generate thread is still running"
    failures = [r for r in results if r[0] != "ok"]
    assert not failures, "different-shot generates failed: %r" % failures
    assert state["max_in_flight"] >= 2, \
        "different shots did not overlap in the OpenAI call: %r" % state
    assert sorted(r[1] for r in results) == [
        "shot_sc_01_v2.png", "shot_sc_02_v2.png"
    ]


@pytest.fixture
def isolated_jobs_dir(tmp_path, monkeypatch):
    """Point shot_dash's durable-job directory at a temp dir."""
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()

    def _jobs_dir():
        return str(jobs_dir)

    monkeypatch.setattr(shot_dash, "jobs_dir", _jobs_dir)
    return jobs_dir


def test_durable_job_record_round_trip(isolated_jobs_dir):
    # A durable job record persists the queued output files, their per-file
    # statuses, and the running totals. Updating one file at a time survives
    # a reload and auto-completes once every file has settled.
    job = shot_dash._job_record(
        "generate_all_test_1", "generate_all", ["a.png", "b.png"],
        meta={"title": "Generate two"},
    )
    shot_dash.save_durable_job(job)

    loaded = shot_dash.load_durable_job("generate_all_test_1")
    assert loaded["id"] == "generate_all_test_1"
    assert loaded["kind"] == "generate_all"
    assert loaded["title"] == "Generate two"
    assert [f["file"] for f in loaded["files"]] == ["a.png", "b.png"]
    assert all(f["status"] == "pending" for f in loaded["files"])
    assert loaded["total"] == 2
    assert loaded["done"] == 0
    assert loaded["fail"] == 0

    shot_dash.update_durable_job_file(
        "generate_all_test_1", "a.png", "done", result="a_v2.png")
    shot_dash.update_durable_job_file(
        "generate_all_test_1", "b.png", "failed", error="boom")

    loaded = shot_dash.load_durable_job("generate_all_test_1")
    assert loaded["done"] == 1
    assert loaded["fail"] == 1
    assert loaded["status"] == "completed"
    by_file = {f["file"]: f for f in loaded["files"]}
    assert by_file["a.png"]["result"] == "a_v2.png"
    assert by_file["b.png"]["error"] == "boom"


def test_durable_job_atomic_write_no_partial_file_on_crash(
    isolated_jobs_dir, monkeypatch
):
    # save_durable_job writes a .tmp then os.replace. If the process crashes
    # (simulated here by making os.replace fail), the final .json path must
    # not exist or must keep its previous complete contents.
    job = shot_dash._job_record("job_crash", "mass_regen", ["a.png"])
    real_replace = shot_dash.os.replace

    def crash_before_rename(src, dst):
        raise OSError("crash before rename")

    monkeypatch.setattr(shot_dash.os, "replace", crash_before_rename)
    with pytest.raises(OSError):
        shot_dash.save_durable_job(job)
    monkeypatch.setattr(shot_dash.os, "replace", real_replace)

    assert not (isolated_jobs_dir / "job_crash.json").exists()

    # A failed update must not corrupt an existing record either.
    shot_dash.save_durable_job(job)
    shot_dash.update_durable_job_file(
        "job_crash", "a.png", "done", result="a_v2.png")
    assert shot_dash.load_durable_job("job_crash")["status"] == "completed"

    monkeypatch.setattr(shot_dash.os, "replace", crash_before_rename)
    stale_write = dict(shot_dash.load_durable_job("job_crash"))
    stale_write["status"] = "running"
    with pytest.raises(OSError):
        shot_dash.save_durable_job(stale_write)
    monkeypatch.setattr(shot_dash.os, "replace", real_replace)

    assert shot_dash.load_durable_job("job_crash")["status"] == "completed"


def test_interrupted_job_detected_after_fake_restart(isolated_jobs_dir):
    job = shot_dash._job_record("job_stale", "mass_regen", ["a.png"])
    shot_dash.save_durable_job(job)

    # Without a server-start reference, nothing is reported as interrupted.
    assert shot_dash.is_interrupted_job(job) is False

    # The server "restarts" 10 seconds after the job was last updated: the
    # running job is stale and must be flagged.
    restart_at = time.time() + 10
    assert shot_dash.is_interrupted_job(
        shot_dash.load_durable_job("job_stale"), started_at=restart_at) is True
    stale_ids = [j["id"] for j in shot_dash.find_interrupted_jobs(restart_at)]
    assert stale_ids == ["job_stale"]

    # A completed job is never considered interrupted, regardless of age.
    shot_dash.finish_durable_job("job_stale")
    assert shot_dash.is_interrupted_job(
        shot_dash.load_durable_job("job_stale"), started_at=restart_at) is False
    assert shot_dash.find_interrupted_jobs(restart_at) == []


def test_resume_requeues_only_pending_and_failed_files(
    isolated_jobs_dir, monkeypatch
):
    job = shot_dash._job_record(
        "job_resume", "generate_all", ["a.png", "b.png", "c.png", "d.png"],
        meta={"quality": "medium", "model": "gpt-image-2"},
    )
    shot_dash.save_durable_job(job)
    shot_dash.update_durable_job_file(
        "job_resume", "a.png", "done", result="a_v2.png")
    shot_dash.update_durable_job_file(
        "job_resume", "b.png", "failed", error="boom")

    calls = []

    def fake_generate_shot(data):
        key = data.get("output_file")
        calls.append(key)
        return {
            "ok": True,
            "output_file": key.replace(".png", "_v2.png"),
            "size_kb": 1,
            "version": 2,
            "history": [],
        }

    monkeypatch.setattr(shot_dash, "generate_shot", fake_generate_shot)

    shot_dash.run_durable_job("job_resume")

    # a.png was already done and must not be re-queued.
    assert sorted(calls) == ["b.png", "c.png", "d.png"]
    loaded = shot_dash.load_durable_job("job_resume")
    assert loaded["status"] == "completed"
    assert all(f["status"] == "done" for f in loaded["files"])
    assert loaded["done"] == 4
    assert loaded["fail"] == 0


def test_resume_endpoint_resets_only_pending_and_failed(
    isolated_jobs_dir, monkeypatch
):
    job = shot_dash._job_record(
        "job_resume_endpoint", "generate_all",
        ["a.png", "b.png", "c.png"], meta={"quality": "medium", "model": "gpt-image-2"})
    shot_dash.save_durable_job(job)
    shot_dash.update_durable_job_file(
        "job_resume_endpoint", "a.png", "done", result="a_v2.png")
    shot_dash.update_durable_job_file(
        "job_resume_endpoint", "b.png", "failed", error="boom")

    started = {}

    def fake_start_worker(job_id, req_ctx):
        started["job_id"] = job_id

    monkeypatch.setattr(shot_dash, "start_job_worker", fake_start_worker)

    stub = _JsonStub()
    shot_dash.Handler.api_jobs_resume(
        stub, {"job_id": "job_resume_endpoint"})

    assert started["job_id"] == "job_resume_endpoint"
    loaded = shot_dash.load_durable_job("job_resume_endpoint")
    assert loaded["status"] == "running"
    by_file = {f["file"]: f for f in loaded["files"]}
    assert by_file["a.png"]["status"] == "done"
    assert by_file["b.png"]["status"] == "pending"
    assert by_file["b.png"]["error"] == ""
    assert by_file["c.png"]["status"] == "pending"


def _cost_row(**kw):
    """Build a full CSV_COLUMNS row with defaults, for cost aggregation."""
    row = {c: "" for c in shot_dash.CSV_COLUMNS}
    row.update(kw)
    return row


def test_cost_aggregation_over_fixture_rows():
    """Aggregate estimated_cost over non-archived shots only, grouped by
    scene, hero tag, model, and created_at date."""
    rows = [
        _cost_row(scene_number="1", shot_number="1",
                  hero_tags="Ben, hero_3", model="gpt-image-2",
                  estimated_cost="$0.07", created_at="2026-08-16T09:00:00",
                  status="generated"),
        _cost_row(scene_number="1", shot_number="2",
                  hero_tags="Ben", model="gpt-image-1",
                  estimated_cost="0.02", created_at="2026-08-16",
                  status="edited"),
        _cost_row(scene_number="2", shot_number="3",
                  hero_tags="", model="gpt-image-2",
                  estimated_cost="$0.19", created_at="2026-08-15",
                  status="approved"),
        _cost_row(scene_number="3", shot_number="4",
                  hero_tags="hero_3", model="gpt-image-2",
                  estimated_cost="$5.00", created_at="2026-08-16",
                  status="archived"),
    ]

    agg = shot_dash.aggregate_costs(rows)

    assert agg["shot_count"] == 3
    assert agg["total_cost"] == 0.28

    by_scene = {r["scene_number"]: r for r in agg["by_scene"]}
    assert by_scene["1"]["shots"] == 2
    assert by_scene["1"]["cost"] == 0.09
    assert by_scene["2"]["shots"] == 1
    assert by_scene["2"]["cost"] == 0.19
    assert "3" not in by_scene

    by_character = {r["character"]: r for r in agg["by_character"]}
    assert by_character["Ben"]["shots"] == 2
    assert by_character["Ben"]["cost"] == 0.09
    assert by_character["hero_3"]["shots"] == 1
    assert by_character["hero_3"]["cost"] == 0.07

    by_model = {r["model"]: r for r in agg["by_model"]}
    assert by_model["gpt-image-2"]["shots"] == 2
    assert by_model["gpt-image-2"]["cost"] == 0.26
    assert by_model["gpt-image-1"]["shots"] == 1
    assert by_model["gpt-image-1"]["cost"] == 0.02

    by_day = {r["date"]: r for r in agg["by_day"]}
    assert by_day["2026-08-16"]["shots"] == 2
    assert by_day["2026-08-16"]["cost"] == 0.09
    assert by_day["2026-08-15"]["shots"] == 1
    assert by_day["2026-08-15"]["cost"] == 0.19

    # Each rollup is sorted by cost descending.
    assert [r["cost"] for r in agg["by_scene"]] == [0.19, 0.09]
    assert [r["cost"] for r in agg["by_character"]] == [0.09, 0.07]
    assert [r["cost"] for r in agg["by_model"]] == [0.26, 0.02]
    assert [r["cost"] for r in agg["by_day"]] == [0.19, 0.09]


def _shot_row(**kw):
    """Build a full CSV_COLUMNS row with defaults, for consistency tests."""
    row = {c: "" for c in shot_dash.CSV_COLUMNS}
    row.update(kw)
    return row


def test_shots_tagged_with_hero_filters_and_sorts():
    hero = {
        "id": "hero_1",
        "name": "Ben — Motel / Divorce",
        "type": "character",
        "description": "VARIANT — MOTEL / DIVORCE (Sc. 11–21): The lowest.",
    }
    rows = [
        _shot_row(scene_number="1", shot_number="10", hero_tags="hero_1",
                  status="generated"),
        _shot_row(scene_number="1", shot_number="2", hero_tags="Ben — Motel / Divorce",
                  status="approved"),
        _shot_row(scene_number="2", shot_number="3", hero_tags="Other",
                  status="generated"),
        _shot_row(scene_number="3", shot_number="4", hero_tags="hero_1",
                  status="archived"),
        _shot_row(scene_number="4", shot_number="1", hero_tags="ben",  # wrong case
                  status="generated"),
    ]

    tagged = shot_dash.shots_tagged_with_hero(rows, hero)

    assert [r["shot_number"] for r in tagged] == ["2", "10"]
    assert all(r["status"] != "archived" for r in tagged)
    assert all(
        hero["id"] in shot_dash.shot_hero_tags(r)
        or hero["name"] in shot_dash.shot_hero_tags(r)
        for r in tagged
    )


def test_hero_description_keywords_skips_stop_words_and_short_words():
    hero = {
        "id": "hero_1",
        "name": "Ben — Motel / Divorce",
        "description": (
            "VARIANT — MOTEL / DIVORCE (Sc. 11–21): The lowest, most "
            "civilian register. COMMON BASE (invariant, shared by all "
            "variants): Jonathan Rhys Meyers — cast."
        ),
    }
    assert shot_dash.hero_description_keywords(hero) == [
        "motel", "divorce"
    ]

    # Short words and function words are skipped.
    short = {
        "id": "hero_x",
        "name": "X",
        "description": "An old red car of the night.",
    }
    assert shot_dash.hero_description_keywords(short) == ["old", "red"]


def test_shot_mentions_hero_keywords():
    hero = {
        "id": "hero_1",
        "name": "Ben — Motel / Divorce",
        "description": "VARIANT — MOTEL / DIVORCE (Sc. 11–21): The lowest.",
    }
    mentions = _shot_row(
        curated_description="Ben in a cheap motel room at night.",
    )
    misses = _shot_row(
        curated_description="A man sits alone in a cheap room at night.",
    )
    blank = _shot_row(curated_description="")

    assert shot_dash.shot_mentions_hero_keywords(mentions, hero) is True
    assert shot_dash.shot_mentions_hero_keywords(misses, hero) is False
    assert shot_dash.shot_mentions_hero_keywords(blank, hero) is False

    # A hero with no description keywords cannot be checked, so it passes.
    no_keywords = {"id": "hero_none", "name": "N", "description": "An"}
    assert shot_dash.hero_description_keywords(no_keywords) == []
    assert shot_dash.shot_mentions_hero_keywords(misses, no_keywords) is True


# ---------------------------------------------------------------------------
# Generic pass-through tab
#
# The load-bearing property under test is that the user's prompt reaches the
# provider payload BYTE-IDENTICALLY. Every builder is pure, so these assert
# it without touching the network.
# ---------------------------------------------------------------------------

# Prompts chosen to break naive normalization: non-ASCII, emoji, embedded and
# trailing newlines, and significant leading/trailing spaces.
GENERIC_PROMPT_SAMPLES = [
    "a cat",
    "  leading and trailing spaces  ",
    "line one\nline two\n",
    "\n\nleading newlines",
    "trailing tab\t",
    "unicode: café naïve — em dash · ümlaut Ω 中文 العربية",
    "emoji: 🎬🔥👁️‍🗨️ zwj family 👨‍👩‍👧‍👦",
    "quotes \"double\" 'single' `back` \\backslash\\",
    "   ",  # whitespace-only is still forwarded verbatim by the builders
]

# Every (provider, model, aspect) -> expected size args, spelled out rather
# than computed so a change to the mapping has to be made deliberately here.
GENERIC_SIZE_EXPECTED = {
    ("openai", "gpt-image-2"): ({"size": "1536x1024"}, {"size": "1024x1024"},
                                {"size": "1024x1536"}),
    ("openai", "gpt-image-2.5-sunburst"): ({"size": "1536x1024"},
                                          {"size": "1024x1024"},
                                          {"size": "1024x1536"}),
    ("openai", "gpt-image-2.5-flare"): ({"size": "1536x1024"},
                                       {"size": "1024x1024"},
                                       {"size": "1024x1536"}),
    ("openai", "gpt-image-1"): ({"size": "1536x1024"}, {"size": "1024x1024"},
                                {"size": "1024x1536"}),
    ("bfl", "flux-2-klein-4b"): ({"width": 1536, "height": 1024},
                                 {"width": 1024, "height": 1024},
                                 {"width": 1024, "height": 1536}),
    ("bfl", "flux-2-klein-9b"): ({"width": 1536, "height": 1024},
                                 {"width": 1024, "height": 1024},
                                 {"width": 1024, "height": 1536}),
    ("bfl", "flux-2-pro"): ({"width": 1536, "height": 1024},
                            {"width": 1024, "height": 1024},
                            {"width": 1024, "height": 1536}),
    ("bfl", "flux-2-max"): ({"width": 1536, "height": 1024},
                            {"width": 1024, "height": 1024},
                            {"width": 1024, "height": 1536}),
    ("bfl", "flux-2-flex"): ({"width": 1536, "height": 1024},
                             {"width": 1024, "height": 1024},
                             {"width": 1024, "height": 1536}),
    ("bfl", "flux-pro-1.1"): ({"width": 1536, "height": 1024},
                              {"width": 1024, "height": 1024},
                              {"width": 1024, "height": 1536}),
    ("bfl", "flux-kontext-pro"): ({"aspect_ratio": "16:9"},
                                  {"aspect_ratio": "1:1"},
                                  {"aspect_ratio": "9:16"}),
    ("bfl", "flux-kontext-max"): ({"aspect_ratio": "16:9"},
                                  {"aspect_ratio": "1:1"},
                                  {"aspect_ratio": "9:16"}),
    ("bfl", "flux-pro-1.1-ultra"): ({"aspect_ratio": "16:9"},
                                    {"aspect_ratio": "1:1"},
                                    {"aspect_ratio": "9:16"}),
    ("fal", "fal-ai/flux-2/klein/9b"): ({"image_size": "landscape_16_9"},
                                        {"image_size": "square_hd"},
                                        {"image_size": "portrait_16_9"}),
    ("fal", "fal-ai/flux-2-pro"): ({"image_size": "landscape_16_9"},
                                   {"image_size": "square_hd"},
                                   {"image_size": "portrait_16_9"}),
    ("fal", "fal-ai/nano-banana-pro"): ({"aspect_ratio": "16:9"},
                                        {"aspect_ratio": "1:1"},
                                        {"aspect_ratio": "9:16"}),
    ("fal", "fal-ai/gpt-image-2"): ({"image_size": "landscape_4_3"},
                                    {"image_size": "square_hd"},
                                    {"image_size": "portrait_4_3"}),
}


def test_generic_provider_registry_shape():
    # Three providers, each with a label, a key env var and a non-empty model
    # list where every model declares its supported modes.
    assert set(shot_dash.GENERIC_PROVIDERS) == {"openai", "bfl", "fal"}

    for pid, spec in shot_dash.GENERIC_PROVIDERS.items():
        assert spec["label"], pid
        assert spec["key_env"], pid
        assert spec["models"], pid
        seen_ids = set()
        for m in spec["models"]:
            assert m["id"] and m["label"], (pid, m)
            assert m["id"] not in seen_ids, "duplicate model id %r" % m["id"]
            seen_ids.add(m["id"])
            modes = m.get("modes")
            assert modes, "%s/%s has no modes" % (pid, m["id"])
            assert set(modes) <= {"generate", "edit"}, (pid, m["id"], modes)

    # FAL edits run against a SEPARATE endpoint id, so every edit-capable FAL
    # model must carry one; generate-only models must not need it.
    for m in shot_dash.GENERIC_PROVIDERS["fal"]["models"]:
        if "edit" in m["modes"]:
            assert m.get("edit_id"), "fal model %s lacks edit_id" % m["id"]

    # OpenAI and BFL edit through the same id, so they carry no edit_id.
    for pid in ("openai", "bfl"):
        for m in shot_dash.GENERIC_PROVIDERS[pid]["models"]:
            assert "edit_id" not in m, (pid, m["id"])


def test_generic_size_args_every_provider_model_aspect():
    # Exhaustive: every registry model must appear in the expected table, and
    # every aspect must map to exactly the documented arguments.
    registry_pairs = {
        (pid, m["id"])
        for pid, spec in shot_dash.GENERIC_PROVIDERS.items()
        for m in spec["models"]
    }
    assert registry_pairs == set(GENERIC_SIZE_EXPECTED), (
        "size mapping and registry disagree: %r"
        % registry_pairs.symmetric_difference(GENERIC_SIZE_EXPECTED))

    for (provider, model_id), expected in GENERIC_SIZE_EXPECTED.items():
        for aspect, want in zip(("landscape", "square", "portrait"), expected):
            got = shot_dash.generic_size_args(provider, model_id, aspect)
            assert got == want, (provider, model_id, aspect, got, want)

    # An unknown aspect falls back to landscape rather than raising, so a
    # stale client can't wedge a generation.
    assert shot_dash.generic_size_args("openai", "gpt-image-2", "nonsense") == \
        {"size": "1536x1024"}

    with pytest.raises(shot_dash.ApiError):
        shot_dash.generic_size_args("nope", "gpt-image-2", "square")
    with pytest.raises(shot_dash.ApiError):
        shot_dash.generic_size_args("bfl", "not-a-model", "square")


@pytest.mark.parametrize("prompt", GENERIC_PROMPT_SAMPLES)
def test_generic_payload_prompt_is_byte_identical(prompt):
    # The whole point of the Generic tab: no house style, no suffix, no
    # trimming, no case folding, no unicode normalization.
    openai_body = shot_dash.build_openai_generic_payload(
        prompt, "gpt-image-2", "landscape")
    bfl_body = shot_dash.build_bfl_generic_payload(
        prompt, "flux-2-pro", "square")
    fal_body = shot_dash.build_fal_generic_payload(
        prompt, "fal-ai/flux-2-pro", "portrait")

    for body in (openai_body, bfl_body, fal_body):
        assert body["prompt"] == prompt
        assert body["prompt"].encode("utf-8") == prompt.encode("utf-8")

    # Survives the JSON round trip the HTTP layer actually performs.
    for body in (openai_body, bfl_body, fal_body):
        assert json.loads(json.dumps(body))["prompt"] == prompt


@pytest.mark.parametrize("prompt", GENERIC_PROMPT_SAMPLES)
def test_generic_payloads_never_append_anything(prompt):
    # No payload may carry a system prompt, a style suffix, or any other
    # field whose value extends the user's prompt.
    bodies = [
        shot_dash.build_openai_generic_payload(prompt, "gpt-image-1", "square"),
        shot_dash.build_bfl_generic_payload(prompt, "flux-2-flex", "landscape"),
        shot_dash.build_bfl_generic_payload(
            prompt, "flux-kontext-pro", "portrait", source_bytes=b"\x89PNG\r\n"),
        shot_dash.build_fal_generic_payload(
            prompt, "fal-ai/nano-banana-pro", "square"),
        shot_dash.build_fal_generic_payload(
            prompt, "fal-ai/gpt-image-2", "landscape", source_bytes=b"\x89PNG"),
    ]
    banned = {"system_prompt", "system", "suffix", "style", "style_prompt",
              "negative_prompt", "prompt_suffix", "house_style", "template",
              "prompt_prefix", "instructions"}
    for body in bodies:
        assert not (banned & set(body)), (body, banned & set(body))
        # The only field equal to or containing the prompt is "prompt" itself.
        for k, v in body.items():
            if k == "prompt" or not isinstance(v, str):
                continue
            assert prompt not in v or prompt.strip() == "", (k, v)

    # House-style strings from the storyboard path must never leak in here.
    joined = json.dumps(bodies)
    assert shot_dash.HOUSE_STYLE not in joined
    assert shot_dash.EDIT_SUFFIX not in joined
    assert shot_dash.EDIT_STYLE_SUFFIX not in joined


def test_generic_payload_provider_specific_flags():
    prompt = "a lighthouse"

    # flux-2-flex defaults prompt_upsampling to TRUE upstream, which would
    # have the provider REWRITE the prompt — it must be explicitly disabled.
    flex = shot_dash.build_bfl_generic_payload(prompt, "flux-2-flex", "square")
    assert flex["prompt_upsampling"] is False
    assert flex["output_format"] == "png"
    assert flex["safety_tolerance"] == 2

    # Other BFL models don't default it on, so the key stays absent.
    pro = shot_dash.build_bfl_generic_payload(prompt, "flux-2-pro", "square")
    assert "prompt_upsampling" not in pro

    # FAL must not run its safety checker over a pass-through prompt.
    fal = shot_dash.build_fal_generic_payload(
        prompt, "fal-ai/flux-2-pro", "square")
    assert fal["enable_safety_checker"] is False
    assert fal["num_images"] == 1
    assert fal["output_format"] == "png"

    # OpenAI carries quality/n but nothing that reshapes the prompt.
    oa = shot_dash.build_openai_generic_payload(prompt, "gpt-image-2", "square")
    assert oa == {"model": "gpt-image-2", "prompt": prompt,
                  "quality": "medium", "n": 1, "size": "1024x1024"}


def test_generic_edit_payloads_attach_source_as_data_uri():
    png = b"\x89PNG\r\n\x1a\n" + b"payload"

    bfl = shot_dash.build_bfl_generic_payload(
        "edit it", "flux-2-pro", "landscape", source_bytes=png)
    assert bfl["input_image"].startswith("data:image/png;base64,")

    fal = shot_dash.build_fal_generic_payload(
        "edit it", "fal-ai/flux-2-pro", "landscape", source_bytes=png)
    assert isinstance(fal["image_urls"], list) and len(fal["image_urls"]) == 1
    assert fal["image_urls"][0].startswith("data:image/png;base64,")

    # Generate mode attaches nothing.
    assert "input_image" not in shot_dash.build_bfl_generic_payload(
        "x", "flux-2-pro", "square")
    assert "image_urls" not in shot_dash.build_fal_generic_payload(
        "x", "fal-ai/flux-2-pro", "square")


def test_generic_index_round_trip(tmp_path, monkeypatch):
    index_path = tmp_path / "generic" / "generic_index.json"
    monkeypatch.setattr(shot_dash, "GENERIC_DIR", str(tmp_path / "generic"))
    monkeypatch.setattr(shot_dash, "GENERIC_INDEX_PATH", str(index_path))

    # A missing index reads as empty rather than raising.
    assert shot_dash.load_generic_index() == []

    entry = {
        "file": "generic_1_abcd.png",
        "url": "api/generic/file/generic_1_abcd.png",
        "thumb_url": "api/thumb/generic/generic_1_abcd.png",
        "prompt": "  a café at dusk 🎬\nsecond line\n",
        "provider": "bfl",
        "model": "flux-2-flex",
        "mode": "generate",
        "source_file": "",
        "created_at": "2026-09-08T12:00:00",
        "width": 1536,
        "height": 1024,
        "elapsed": 12.5,
    }
    shot_dash.append_generic_index(entry)

    items = shot_dash.load_generic_index()
    assert len(items) == 1
    assert items[0] == entry
    # The prompt survives the disk round trip byte for byte.
    assert items[0]["prompt"] == entry["prompt"]

    # Newest first: a second entry is prepended, not appended.
    second = dict(entry, file="generic_2_efgh.png", prompt="second")
    shot_dash.append_generic_index(second)
    items = shot_dash.load_generic_index()
    assert [i["file"] for i in items] == ["generic_2_efgh.png",
                                          "generic_1_abcd.png"]

    # A corrupt index degrades to empty instead of taking the tab down.
    index_path.write_text("{not json", encoding="utf-8")
    assert shot_dash.load_generic_index() == []


def test_generic_safe_name_rejects_traversal_and_absolute_paths():
    # Legal names are single path components with an image extension.
    assert shot_dash.generic_safe_name("generic_1_ab.png") == "generic_1_ab.png"
    assert shot_dash.generic_safe_name(" spaced.PNG ") == "spaced.PNG"

    bad = [
        "../secret.png",
        "../../etc/passwd.png",
        "sub/dir.png",
        "..\\windows.png",
        "dir\\file.png",
        "/etc/passwd.png",
        "/tmp/abs.png",
        "..",
        ".",
        "",
        "   ",
        None,
        "no_extension",
        "script.sh",
        "shots.csv",
    ]
    for name in bad:
        with pytest.raises(shot_dash.ApiError):
            shot_dash.generic_safe_name(name)


def test_generic_file_path_is_confined_to_the_generic_tree(tmp_path,
                                                           monkeypatch):
    images = tmp_path / "generic" / "images"
    sources = tmp_path / "generic" / "sources"
    images.mkdir(parents=True)
    sources.mkdir(parents=True)
    monkeypatch.setattr(shot_dash, "GENERIC_IMAGES_DIR", str(images))
    monkeypatch.setattr(shot_dash, "GENERIC_SOURCES_DIR", str(sources))

    (images / "out.png").write_bytes(b"\x89PNG\r\n\x1a\nout")
    (sources / "src.png").write_bytes(b"\x89PNG\r\n\x1a\nsrc")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\nnope")

    assert shot_dash.generic_file_path("out.png") == str(images / "out.png")
    assert shot_dash.generic_file_path("src.png") == str(sources / "src.png")
    assert shot_dash.generic_file_path("missing.png") is None

    # A traversal that would otherwise resolve to a real file outside the
    # tree is rejected outright, not normalized.
    for attempt in ("../outside.png", str(outside), "images/../../outside.png"):
        with pytest.raises(shot_dash.ApiError):
            shot_dash.generic_file_path(attempt)


def test_sniff_image_ext_accepts_real_images_only():
    assert shot_dash.sniff_image_ext(b"\x89PNG\r\n\x1a\nrest") == "png"
    assert shot_dash.sniff_image_ext(b"\xff\xd8\xff\xe0rest") == "jpg"
    assert shot_dash.sniff_image_ext(b"GIF89a rest") == "gif"
    assert shot_dash.sniff_image_ext(b"GIF87a rest") == "gif"
    assert shot_dash.sniff_image_ext(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "webp"

    # Not images: a script, HTML, a PDF, a truncated RIFF, and empty input.
    assert shot_dash.sniff_image_ext(b"#!/bin/sh\nrm -rf /") is None
    assert shot_dash.sniff_image_ext(b"<html><body>") is None
    assert shot_dash.sniff_image_ext(b"%PDF-1.4") is None
    assert shot_dash.sniff_image_ext(b"RIFF\x00\x00\x00\x00AVI ") is None
    assert shot_dash.sniff_image_ext(b"") is None
    assert shot_dash.sniff_image_ext(None) is None


def test_generic_routes_are_registered_and_throttled():
    for route in ("/api/generic/upload", "/api/generic/generate",
                  "/api/generic/delete"):
        assert route in shot_dash.Handler.POST_ROUTES, route

    # Generation holds a worker thread for minutes, so it must share the
    # existing per-IP generation semaphore.
    assert "/api/generic/generate" in shot_dash.THROTTLED_ROUTES
    # Uploads and deletes are cheap and must NOT consume a generate slot.
    assert "/api/generic/upload" not in shot_dash.THROTTLED_ROUTES
    assert "/api/generic/delete" not in shot_dash.THROTTLED_ROUTES


def test_generic_model_spec_lookup_and_edit_mode_rejection():
    spec = shot_dash.generic_model_spec("fal", "fal-ai/nano-banana-pro")
    assert spec["edit_id"] == "fal-ai/nano-banana-pro/edit"

    with pytest.raises(shot_dash.ApiError):
        shot_dash.generic_model_spec("fal", "fal-ai/does-not-exist")
    with pytest.raises(shot_dash.ApiError):
        shot_dash.generic_model_spec("nope", "gpt-image-2")

    # A generate-only model must refuse a source image rather than silently
    # dropping it and returning an unrelated fresh generation.
    generate_only = shot_dash.generic_model_spec("bfl", "flux-pro-1.1")
    assert generate_only["modes"] == ["generate"]
    with pytest.raises(shot_dash.ApiError) as excinfo:
        shot_dash.generic_call_provider(
            "bfl", "flux-pro-1.1", "x", "square", source_bytes=b"\x89PNG")
    assert "edit" in str(excinfo.value).lower()


# ---------------------------------------------------------------------------
# Generic quality + batch count
#
# Both are ordinary request parameters. The invariant under test is that they
# reach the provider as parameters and NEVER as words folded into the prompt,
# and that a model with no such parameter gets no invented substitute.
# ---------------------------------------------------------------------------

# (provider, model) -> quality values the UI may offer. Spelled out per model
# so a change to the capability matrix has to be made deliberately here.
_ALL_QUALITIES = ["auto", "low", "medium", "high"]
# GPT Image 2.5's native enum is wider; GPT Image 2/1 reject the extras.
_ALL_QUALITIES_XHIGH = ["auto", "low", "medium", "high", "xhigh", "max"]
GENERIC_QUALITY_EXPECTED = {
    ("openai", "gpt-image-2"): _ALL_QUALITIES,
    ("openai", "gpt-image-2.5-sunburst"): _ALL_QUALITIES_XHIGH,
    ("openai", "gpt-image-2.5-flare"): _ALL_QUALITIES_XHIGH,
    ("openai", "gpt-image-1"): _ALL_QUALITIES,
    ("bfl", "flux-2-klein-4b"): [],
    ("bfl", "flux-2-klein-9b"): [],
    ("bfl", "flux-2-flex"): _ALL_QUALITIES,
    ("bfl", "flux-2-pro"): [],
    ("bfl", "flux-2-max"): [],
    ("bfl", "flux-kontext-pro"): [],
    ("bfl", "flux-kontext-max"): [],
    ("bfl", "flux-pro-1.1"): [],
    ("bfl", "flux-pro-1.1-ultra"): [],
    ("fal", "fal-ai/flux-2/klein/9b"): _ALL_QUALITIES,
    ("fal", "fal-ai/flux-2-pro"): [],
    ("fal", "fal-ai/nano-banana-pro"): _ALL_QUALITIES,
    ("fal", "fal-ai/gpt-image-2"): _ALL_QUALITIES,
}

# (provider, model) -> native batch parameter name, or None.
GENERIC_COUNT_ARG_EXPECTED = {
    ("openai", "gpt-image-2"): "n",
    ("openai", "gpt-image-2.5-sunburst"): "n",
    ("openai", "gpt-image-2.5-flare"): "n",
    ("openai", "gpt-image-1"): "n",
    ("bfl", "flux-2-klein-4b"): None,
    ("bfl", "flux-2-klein-9b"): None,
    ("bfl", "flux-2-flex"): None,
    ("bfl", "flux-2-pro"): None,
    ("bfl", "flux-2-max"): None,
    ("bfl", "flux-kontext-pro"): None,
    ("bfl", "flux-kontext-max"): None,
    ("bfl", "flux-pro-1.1"): None,
    ("bfl", "flux-pro-1.1-ultra"): None,
    ("fal", "fal-ai/flux-2/klein/9b"): "num_images",
    ("fal", "fal-ai/flux-2-pro"): None,
    ("fal", "fal-ai/nano-banana-pro"): "num_images",
    ("fal", "fal-ai/gpt-image-2"): "num_images",
}


def _png(width=16, height=9, tail=b""):
    """Smallest byte string _png_dimensions() will read as a sized PNG."""
    return (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
            + width.to_bytes(4, "big") + height.to_bytes(4, "big") + tail)


@pytest.fixture
def isolated_generic(tmp_path, monkeypatch):
    """Point the whole Generic tree (images, sources, index) at a temp dir."""
    root = tmp_path / "generic"
    images = root / "images"
    sources = root / "sources"
    images.mkdir(parents=True)
    sources.mkdir(parents=True)
    monkeypatch.setattr(shot_dash, "GENERIC_DIR", str(root))
    monkeypatch.setattr(shot_dash, "GENERIC_IMAGES_DIR", str(images))
    monkeypatch.setattr(shot_dash, "GENERIC_SOURCES_DIR", str(sources))
    monkeypatch.setattr(shot_dash, "GENERIC_INDEX_PATH",
                        str(root / "generic_index.json"))
    return images


def test_generic_quality_options_matrix():
    # Exhaustive: the registry and the quality matrix must not drift apart.
    registry_pairs = {
        (pid, m["id"])
        for pid, spec in shot_dash.GENERIC_PROVIDERS.items()
        for m in spec["models"]
    }
    assert registry_pairs == set(GENERIC_QUALITY_EXPECTED)

    for (provider, model_id), want in GENERIC_QUALITY_EXPECTED.items():
        got = shot_dash.generic_quality_options(provider, model_id)
        assert got == want, (provider, model_id, got, want)

    with pytest.raises(shot_dash.ApiError):
        shot_dash.generic_quality_options("nope", "gpt-image-2")
    with pytest.raises(shot_dash.ApiError):
        shot_dash.generic_quality_options("bfl", "not-a-model")


def test_generic_quality_args_per_model_mapping():
    q = shot_dash.generic_quality_args

    # OpenAI takes a native enum, "auto" included.
    for quality in _ALL_QUALITIES:
        assert q("openai", "gpt-image-2", quality) == {"quality": quality}
        assert q("openai", "gpt-image-1", quality) == {"quality": quality}
    # So does FAL's gpt-image-2 wrapper.
    for quality in _ALL_QUALITIES:
        assert q("fal", "fal-ai/gpt-image-2", quality) == {"quality": quality}

    # flux-2-flex maps quality onto its step count.
    assert q("bfl", "flux-2-flex", "low") == {"steps": 20}
    assert q("bfl", "flux-2-flex", "medium") == {"steps": 35}
    assert q("bfl", "flux-2-flex", "high") == {"steps": 50}

    # FAL klein 9b: inference steps, clamped to the schema's 4..8 window.
    assert q("fal", "fal-ai/flux-2/klein/9b", "low") == \
        {"num_inference_steps": 4}
    assert q("fal", "fal-ai/flux-2/klein/9b", "medium") == \
        {"num_inference_steps": 6}
    assert q("fal", "fal-ai/flux-2/klein/9b", "high") == \
        {"num_inference_steps": 8}

    # Nano Banana Pro: output resolution.
    assert q("fal", "fal-ai/nano-banana-pro", "low") == {"resolution": "1K"}
    assert q("fal", "fal-ai/nano-banana-pro", "medium") == {"resolution": "2K"}
    assert q("fal", "fal-ai/nano-banana-pro", "high") == {"resolution": "4K"}

    # Where the knob is a stand-in with no "auto" value, auto omits it and
    # the provider's own default applies.
    for provider, model_id in (("bfl", "flux-2-flex"),
                               ("fal", "fal-ai/flux-2/klein/9b"),
                               ("fal", "fal-ai/nano-banana-pro")):
        assert q(provider, model_id, "auto") == {}

    # Fixed-quality models get NO substitute parameter at any level.
    for provider, model_id in (("bfl", "flux-2-pro"), ("bfl", "flux-2-max"),
                               ("bfl", "flux-2-klein-4b"),
                               ("bfl", "flux-2-klein-9b"),
                               ("bfl", "flux-kontext-pro"),
                               ("bfl", "flux-kontext-max"),
                               ("bfl", "flux-pro-1.1"),
                               ("bfl", "flux-pro-1.1-ultra"),
                               ("fal", "fal-ai/flux-2-pro")):
        for quality in _ALL_QUALITIES:
            assert q(provider, model_id, quality) == {}, (provider, model_id)

    for bad in ("ultra", "HIGH", "", None, 3):
        with pytest.raises(shot_dash.ApiError):
            q("openai", "gpt-image-2", bad)
    with pytest.raises(shot_dash.ApiError):
        q("fal", "fal-ai/does-not-exist", "high")


def test_quality_levels_are_per_model():
    # GPT Image 2.5 has a wider native enum; GPT Image 2/1 reject the extra
    # tiers, so the extended enum must stay per-model.
    for mid in ("gpt-image-2.5-sunburst", "gpt-image-2.5-flare"):
        assert shot_dash.quality_levels_for(mid) == \
            shot_dash.QUALITY_LEVELS_XHIGH
    for mid in ("gpt-image-2", "gpt-image-1"):
        assert shot_dash.quality_levels_for(mid) == shot_dash.QUALITY_LEVELS
    for mid in shot_dash.IMAGE_MODELS:
        assert ("xhigh" in shot_dash.quality_levels_for(mid)) is \
            (mid in shot_dash.QUALITY_LEVELS_BY_MODEL), mid
    # xhigh/max are deliberately unpriced - no invented cost string.
    assert "xhigh" not in shot_dash.QUALITY_COST
    assert "max" not in shot_dash.QUALITY_COST


def test_generic_quality_gate_allows_extra_tiers_only_for_2_5():
    q = shot_dash.generic_quality_args
    for tier in ("xhigh", "max"):
        for mid in ("gpt-image-2.5-sunburst", "gpt-image-2.5-flare"):
            assert q("openai", mid, tier) == {"quality": tier}
        for mid in ("gpt-image-2", "gpt-image-1"):
            with pytest.raises(shot_dash.ApiError):
                q("openai", mid, tier)
    # The parser accepts them so they can reach the per-model gate.
    assert shot_dash.generic_parse_quality("xhigh") == "xhigh"
    assert shot_dash.generic_parse_quality(" MAX ") == "max"


def test_requested_quality_is_gated_per_model(monkeypatch):
    # requested_quality is the main-tab gate: a tier the chosen model cannot
    # take must raise, never reach the provider.
    monkeypatch.setattr(shot_dash, "ctx", lambda: {
        "project": {"quality": "medium", "model": "gpt-image-2"}})
    rq = shot_dash.requested_quality
    assert rq({"model": "gpt-image-2.5-sunburst", "quality": "xhigh"}) == "xhigh"
    assert rq({"model": "gpt-image-2.5-flare", "quality": "max"}) == "max"
    assert rq({"model": "gpt-image-2", "quality": "high"}) == "high"
    assert rq({}) == "medium"                      # project default
    for bad in ("xhigh", "max"):
        with pytest.raises(shot_dash.ApiError):
            rq({"model": "gpt-image-2", "quality": bad})
    with pytest.raises(shot_dash.ApiError):
        rq({"model": "gpt-image-1", "quality": "max"})
    # A project default the model cannot take falls back instead of 400ing.
    monkeypatch.setattr(shot_dash, "ctx", lambda: {
        "project": {"quality": "xhigh", "model": "gpt-image-2"}})
    assert rq({"model": "gpt-image-2"}) == "medium"
    assert rq({"model": "gpt-image-2.5-sunburst"}) == "xhigh"


def test_generic_count_arg_and_native_batch_matrix():
    registry_pairs = {
        (pid, m["id"])
        for pid, spec in shot_dash.GENERIC_PROVIDERS.items()
        for m in spec["models"]
    }
    assert registry_pairs == set(GENERIC_COUNT_ARG_EXPECTED)

    for (provider, model_id), want in GENERIC_COUNT_ARG_EXPECTED.items():
        assert shot_dash.generic_count_arg(provider, model_id) == want, \
            (provider, model_id)
        assert shot_dash.generic_native_batch(provider, model_id) is \
            (want is not None), (provider, model_id)

    with pytest.raises(shot_dash.ApiError):
        shot_dash.generic_count_arg("nope", "gpt-image-2")


def test_generic_parse_quality_and_count():
    assert shot_dash.generic_parse_quality(None) == \
        shot_dash.GENERIC_DEFAULT_QUALITY
    assert shot_dash.generic_parse_quality("") == \
        shot_dash.GENERIC_DEFAULT_QUALITY
    assert shot_dash.generic_parse_quality("  HIGH ") == "high"
    for bad in ("ultra", "medium-ish", "0"):
        with pytest.raises(shot_dash.ApiError):
            shot_dash.generic_parse_quality(bad)

    assert shot_dash.generic_parse_count(None) == 1
    assert shot_dash.generic_parse_count("") == 1
    assert shot_dash.generic_parse_count("2") == 2
    assert shot_dash.generic_parse_count(4) == 4
    # A bool is an int in Python and a float is not a batch size — both are
    # rejected rather than silently read as 1 or truncated.
    for bad in (0, 5, -1, "x", True, False, 2.5, [2]):
        with pytest.raises(shot_dash.ApiError):
            shot_dash.generic_parse_count(bad)


@pytest.mark.parametrize("prompt", GENERIC_PROMPT_SAMPLES)
def test_generic_quality_and_count_never_touch_the_prompt(prompt):
    # Quality and count are request parameters: with both set to non-default
    # values the prompt must still be the same bytes.
    bodies = [
        shot_dash.build_openai_generic_payload(
            prompt, "gpt-image-2", "square", "high", 4),
        shot_dash.build_bfl_generic_payload(
            prompt, "flux-2-flex", "square", None, "low", 4),
        shot_dash.build_fal_generic_payload(
            prompt, "fal-ai/nano-banana-pro", "square", None, "high", 3),
        shot_dash.build_fal_generic_payload(
            prompt, "fal-ai/flux-2/klein/9b", "portrait", None, "auto", 2),
    ]
    for body in bodies:
        assert body["prompt"] == prompt
        assert body["prompt"].encode("utf-8") == prompt.encode("utf-8")
        assert json.loads(json.dumps(body))["prompt"] == prompt
        for k, v in body.items():
            if k == "prompt" or not isinstance(v, str):
                continue
            assert prompt not in v or prompt.strip() == "", (k, v)


def test_generic_payloads_carry_quality_and_count_parameters():
    prompt = "a lighthouse"

    oa = shot_dash.build_openai_generic_payload(
        prompt, "gpt-image-2", "square", "high", 3)
    assert oa == {"model": "gpt-image-2", "prompt": prompt, "quality": "high",
                  "n": 3, "size": "1024x1024"}

    # FAL klein 9b batches natively and maps quality onto inference steps.
    klein = shot_dash.build_fal_generic_payload(
        prompt, "fal-ai/flux-2/klein/9b", "square", None, "high", 4)
    assert klein["num_images"] == 4
    assert klein["num_inference_steps"] == 8

    # FAL flux-2-pro has neither knob: quality adds nothing and the batch size
    # stays at the single image the caller loop asks for.
    pro = shot_dash.build_fal_generic_payload(
        prompt, "fal-ai/flux-2-pro", "square", None, "high", 4)
    assert "num_inference_steps" not in pro and "resolution" not in pro
    assert "quality" not in pro
    assert pro["num_images"] == 1

    # BFL flex maps quality onto steps; no BFL model gets a count parameter.
    flex = shot_dash.build_bfl_generic_payload(
        prompt, "flux-2-flex", "square", None, "medium", 4)
    assert flex["steps"] == 35
    assert "n" not in flex and "num_images" not in flex

    klein_bfl = shot_dash.build_bfl_generic_payload(
        prompt, "flux-2-klein-9b", "square", None, "high", 4)
    assert "steps" not in klein_bfl and "quality" not in klein_bfl
    assert "n" not in klein_bfl and "num_images" not in klein_bfl


def test_generic_batch_writes_one_entry_per_image(isolated_generic,
                                                  monkeypatch):
    images_dir = isolated_generic
    prompt = "  a café at dusk 🎬\nsecond line\n"
    calls = []

    # flux-2-pro has no batch parameter, so the driver must call the provider
    # once per image rather than asking for three in one request.
    def fake_call(provider, model_id, p, aspect, source_bytes=None,
                  quality="medium", count=1):
        calls.append((provider, model_id, p, aspect, quality, count))
        return [_png(1536, 1024, b"take%d" % len(calls))]

    monkeypatch.setattr(shot_dash, "generic_call_provider", fake_call)

    stub = _JsonStub()
    shot_dash.Handler.api_generic_generate(
        stub, {"prompt": prompt, "provider": "bfl", "model": "flux-2-pro",
               "aspect": "landscape", "quality": "high", "count": "3"})

    assert len(calls) == 3
    # The prompt is forwarded verbatim on every one of them.
    assert all(c[2] == prompt for c in calls)

    payload = stub.payload
    assert payload["ok"] is True
    assert payload["count"] == 3
    assert payload["quality"] == "high"
    assert payload["errors"] == []
    assert len(payload["items"]) == 3
    assert [i["batch_index"] for i in payload["items"]] == [0, 1, 2]
    # Legacy single-image fields still describe the first image.
    assert payload["file"] == payload["items"][0]["file"]
    assert payload["url"] == payload["items"][0]["url"]
    assert payload["thumb_url"] == payload["items"][0]["thumb_url"]
    assert payload["prompt"] == prompt
    assert payload["provider"] == "bfl" and payload["model"] == "flux-2-pro"
    assert payload["mode"] == "generate"
    assert payload["size_kb"] == 0

    # Three distinct files actually on disk.
    written = sorted(p.name for p in images_dir.iterdir())
    assert len(written) == 3
    assert {i["file"] for i in payload["items"]} == set(written)

    entries = shot_dash.load_generic_index()
    assert len(entries) == 3
    assert len({e["batch_id"] for e in entries}) == 1
    assert entries[0]["batch_id"] == payload["batch_id"]
    assert sorted(e["batch_index"] for e in entries) == [0, 1, 2]
    for e in entries:
        assert e["prompt"] == prompt   # byte-identical in every entry
        assert e["quality"] == "high"
        assert e["batch_count"] == 3
        assert (e["width"], e["height"]) == (1536, 1024)
        assert e["mode"] == "generate" and e["source_file"] == ""
        assert e["url"] == "api/generic/file/" + e["file"]
        assert e["thumb_url"] == "api/thumb/generic/" + e["file"]


def test_generic_batch_native_model_issues_one_request(isolated_generic,
                                                       monkeypatch):
    calls = []

    def fake_call(provider, model_id, p, aspect, source_bytes=None,
                  quality="medium", count=1):
        calls.append(count)
        return [_png(), _png(tail=b"b"), _png(tail=b"c")]

    monkeypatch.setattr(shot_dash, "generic_call_provider", fake_call)

    images, errors = shot_dash.generic_call_provider_batch(
        "openai", "gpt-image-2", "x", "square", count=3)
    assert calls == [3]        # one request carrying n=3
    assert len(images) == 3 and errors == []


def test_generic_batch_partial_failure_returns_successes_and_errors(
    isolated_generic, monkeypatch
):
    attempts = []

    def flaky(provider, model_id, p, aspect, source_bytes=None,
              quality="medium", count=1):
        attempts.append(p)
        if len(attempts) == 2:
            raise shot_dash.ApiError("BFL Error: moderation", 502)
        return [_png(1024, 1024)]

    monkeypatch.setattr(shot_dash, "generic_call_provider", flaky)

    stub = _JsonStub()
    shot_dash.Handler.api_generic_generate(
        stub, {"prompt": "x", "provider": "bfl", "model": "flux-2-pro",
               "aspect": "square", "count": 3})

    payload = stub.payload
    assert payload["ok"] is True
    assert payload["count"] == 2
    assert len(payload["items"]) == 2
    assert len(payload["errors"]) == 1
    assert "moderation" in payload["errors"][0]
    assert len(shot_dash.load_generic_index()) == 2

    # Total failure is still an error, not an empty success.
    def always_fails(*a, **kw):
        raise shot_dash.ApiError("BFL Error: broke", 502)

    monkeypatch.setattr(shot_dash, "generic_call_provider", always_fails)
    with pytest.raises(shot_dash.ApiError) as excinfo:
        shot_dash.generic_call_provider_batch(
            "bfl", "flux-2-pro", "x", "square", count=2)
    assert "broke" in str(excinfo.value)


def test_generic_providers_payload_exposes_quality_and_batch():
    stub = _JsonStub()
    shot_dash.Handler.api_generic_providers(stub)
    payload = stub.payload

    assert payload["qualities"] == list(shot_dash.GENERIC_QUALITIES)
    assert payload["max_images"] == shot_dash.GENERIC_MAX_IMAGES

    seen = {}
    for prov in payload["providers"]:
        for m in prov["models"]:
            assert m["max_images"] == shot_dash.GENERIC_MAX_IMAGES
            seen[(prov["id"], m["id"])] = (m["quality_options"],
                                           m["native_batch"])

    assert set(seen) == set(GENERIC_QUALITY_EXPECTED)
    for pair, (options, native) in seen.items():
        assert options == GENERIC_QUALITY_EXPECTED[pair], pair
        assert native is (GENERIC_COUNT_ARG_EXPECTED[pair] is not None), pair


def test_env_file_parsing_is_shared_by_openai_and_generic_keys(tmp_path,
                                                               monkeypatch):
    # One parser serves both the legacy OpenAI loader and the generic
    # providers, so quoting rules can never drift between them.
    env = tmp_path / ".env"
    env.write_text(
        "# a comment\n"
        "\n"
        "OPENAI_KEY='sk-quoted-single'\n"
        'BFL_API_KEY="bfl-quoted-double"\n'
        "FAL_KEY=fal-bare\n"
        "MALFORMED_LINE_NO_EQUALS\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(shot_dash, "ENV_PATH", str(env))
    for var in ("OPENAI_API_KEY", "OPENAI_KEY", "VOICE_TOOLS_OPENAI_KEY",
                "BFL_API_KEY", "FAL_KEY"):
        monkeypatch.delenv(var, raising=False)
    shot_dash._invalidate_key_cache()

    assert shot_dash.get_env_key("BFL_API_KEY") == "bfl-quoted-double"
    assert shot_dash.get_env_key("FAL_KEY") == "fal-bare"
    assert shot_dash.get_openai_key() == "sk-quoted-single"
    assert shot_dash.get_env_key("NOT_PRESENT") is None

    # The app's own .env WINS when it sets a key: it is this app's operator
    # config, whereas the process environment is a boot-time snapshot (in the
    # live deployment the container env comes from another profile's .env and
    # pinned a stale OPENAI_API_KEY, so rotating the key in ENV_PATH did
    # nothing). Env stays a fallback, so keys the file leaves empty still work.
    shot_dash._invalidate_key_cache()
    monkeypatch.setenv("FAL_KEY", "fal-from-env")
    assert shot_dash.get_env_key("FAL_KEY") == "fal-bare"

    env.write_text("BFL_API_KEY=\n", encoding="utf-8")
    monkeypatch.setenv("BFL_API_KEY", "bfl-from-env")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")
    shot_dash._invalidate_key_cache()
    assert shot_dash.get_env_key("BFL_API_KEY") == "bfl-from-env"
    # A rotated key in the file beats the inherited one.
    assert shot_dash.get_env_key("OPENAI_API_KEY") == "sk-from-env"

    env.write_text("OPENAI_API_KEY=sk-from-file\n", encoding="utf-8")
    shot_dash._invalidate_key_cache()
    assert shot_dash.get_openai_key() == "sk-from-file"
    assert shot_dash.get_env_key("OPENAI_API_KEY") == "sk-from-file"

    shot_dash._invalidate_key_cache()


# ---------------------------------------------------------------------------
# Detailed aspect ratios (Sep 2026)
# ---------------------------------------------------------------------------

_FIT_FLUX2 = {
    "21:9": (1568, 672), "2:1": (1440, 720), "16:9": (1280, 720),
    "3:2": (1248, 832), "4:3": (1152, 864), "5:4": (1120, 896),
    "1:1": (1024, 1024), "4:5": (896, 1120), "3:4": (864, 1152),
    "2:3": (832, 1248), "9:16": (720, 1280), "9:21": (672, 1568),
}
_FIT_PRO11 = {
    "21:9": (1344, 576), "2:1": (1408, 704), "16:9": (1024, 576),
    "3:2": (1248, 832), "4:3": (1152, 864), "5:4": (1120, 896),
    "1:1": (1024, 1024), "4:5": (896, 1120), "3:4": (864, 1152),
    "2:3": (832, 1248), "9:16": (576, 1024), "9:21": (576, 1344),
}


def test_fit_ratio_flux2_table():
    rules = dict(shot_dash._GENERIC_SIZE_FAMILIES["flux2"])
    for ratio, size in _FIT_FLUX2.items():
        assert shot_dash._ratio_size("flux2", ratio) == size, ratio


def test_fit_ratio_openai2_matches_flux2_table():
    for ratio, size in _FIT_FLUX2.items():
        assert shot_dash._ratio_size("openai2", ratio) == size, ratio


def test_fit_ratio_pro11_table():
    for ratio, size in _FIT_PRO11.items():
        assert shot_dash._ratio_size("pro11", ratio) == size, ratio


def test_fit_ratio_stays_exact_and_legal_for_every_family():
    for family, rules in shot_dash._GENERIC_SIZE_FAMILIES.items():
        for ratio in shot_dash.GENERIC_RATIOS:
            w, h = shot_dash._ratio_size(family, ratio)
            rw, rh = shot_dash._ratio_ints(*shot_dash._ratio_pair(ratio))
            assert w % rules["step"] == 0 and h % rules["step"] == 0
            assert abs((w / h) - (rw / rh)) < 1e-9, (family, ratio)
            assert rules["min_side"] <= w <= rules["max_side"]
            assert rules["min_side"] <= h <= rules["max_side"]
            if rules["max_px"]:
                assert w * h <= rules["max_px"]


def test_ratio_pair_accepts_decimals_and_rejects_junk():
    assert shot_dash._ratio_pair("2.35:1") == (2.35, 1.0)
    assert shot_dash._ratio_ints(2.35, 1.0) == (47, 20)
    assert shot_dash._ratio_ints(16, 9) == (16, 9)
    for junk in ("16", "abc", "0:9", "16:0", "", None, "16:9:4"):
        with pytest.raises(shot_dash.ApiError):
            shot_dash._ratio_pair(junk)


def test_aspect_options_cover_every_registered_model():
    for pid, spec in shot_dash.GENERIC_PROVIDERS.items():
        for model in spec["models"]:
            options = shot_dash.generic_aspect_options(pid, model["id"])
            assert options, (pid, model["id"])
            for option in options:
                assert set(option) == {"value", "label", "width", "height"}
                args = shot_dash.generic_aspect_args(pid, model["id"],
                                                     option["value"])
                assert isinstance(args, dict)
                # Only "auto" may legitimately resolve to no explicit args.
                if option["value"] != "auto":
                    assert args, (pid, model["id"], option["value"])
            values = [o["value"] for o in options]
            assert len(values) == len(set(values)), (pid, model["id"])


def test_aspect_options_bfl_klein_shows_pixels():
    options = shot_dash.generic_aspect_options("bfl", "flux-2-klein-9b")
    assert [o["value"] for o in options] == list(shot_dash.GENERIC_RATIOS)
    sixteen = [o for o in options if o["value"] == "16:9"][0]
    assert (sixteen["width"], sixteen["height"]) == (1280, 720)
    assert "1280x720" in sixteen["label"]


def test_aspect_options_bfl_kontext_is_ratio_only():
    options = shot_dash.generic_aspect_options("bfl", "flux-kontext-pro")
    assert [o["value"] for o in options] == list(shot_dash.GENERIC_RATIOS)
    assert all(o["width"] == 0 and o["height"] == 0 for o in options)


def test_aspect_options_fal_klein_is_enum_only():
    options = shot_dash.generic_aspect_options("fal", "fal-ai/flux-2/klein/9b")
    assert [o["value"] for o in options] == [
        "square_hd", "landscape_4_3", "landscape_16_9",
        "portrait_4_3", "portrait_16_9", "square"]
    assert shot_dash.generic_aspect_custom("fal",
                                           "fal-ai/flux-2/klein/9b") is None


def test_aspect_options_nano_banana_and_openai_gpt_image_1():
    nano = shot_dash.generic_aspect_options("fal", "fal-ai/nano-banana-pro")
    assert nano[0]["value"] == "auto"
    assert [o["value"] for o in nano[1:]] == list(
        shot_dash._GENERIC_NANO_RATIOS)
    one = shot_dash.generic_aspect_options("openai", "gpt-image-1")
    assert [o["value"] for o in one] == ["auto", "1:1", "3:2", "2:3"]
    assert shot_dash.generic_aspect_custom("openai", "gpt-image-1") is None


def test_aspect_custom_modes():
    assert shot_dash.generic_aspect_custom("bfl", "flux-2-klein-9b") == {
        "mode": "wh", "min": 64, "max": 4096, "step": 16}
    assert shot_dash.generic_aspect_custom("bfl", "flux-pro-1.1") == {
        "mode": "wh", "min": 256, "max": 1440, "step": 32}
    assert shot_dash.generic_aspect_custom("openai", "gpt-image-2")["mode"] == "wh"
    assert shot_dash.generic_aspect_custom("bfl", "flux-kontext-max") == {
        "mode": "ratio", "min": "21:9", "max": "9:21"}
    assert shot_dash.generic_aspect_custom("fal",
                                           "fal-ai/nano-banana-pro") is None


def _api_error(fn, *args, **kwargs):
    with pytest.raises(shot_dash.ApiError) as info:
        fn(*args, **kwargs)
    return info.value


def test_aspect_args_legacy_names_are_byte_identical_to_size_args():
    for pid, spec in shot_dash.GENERIC_PROVIDERS.items():
        for model in spec["models"]:
            for legacy in shot_dash.GENERIC_ASPECTS:
                assert (shot_dash.generic_aspect_args(pid, model["id"], legacy)
                        == shot_dash.generic_size_args(pid, model["id"],
                                                       legacy))


def test_aspect_args_auto_omits_the_size_parameter():
    for pid, spec in shot_dash.GENERIC_PROVIDERS.items():
        for model in spec["models"]:
            assert shot_dash.generic_aspect_args(pid, model["id"],
                                                 "auto") == {}


def test_aspect_args_ratio_resolution_per_family():
    assert shot_dash.generic_aspect_args("openai", "gpt-image-2", "16:9") == {
        "size": "1280x720"}
    assert shot_dash.generic_aspect_args("bfl", "flux-2-klein-4b",
                                         "16:9") == {"width": 1280,
                                                     "height": 720}
    assert shot_dash.generic_aspect_args("bfl", "flux-pro-1.1", "16:9") == {
        "width": 1024, "height": 576}
    assert shot_dash.generic_aspect_args("bfl", "flux-kontext-pro",
                                         "16:9") == {"aspect_ratio": "16:9"}
    assert shot_dash.generic_aspect_args("fal", "fal-ai/flux-2/klein/9b",
                                         "landscape_16_9") == {
        "image_size": "landscape_16_9"}
    assert shot_dash.generic_aspect_args("fal", "fal-ai/nano-banana-pro",
                                         "16:9") == {"aspect_ratio": "16:9"}
    assert shot_dash.generic_aspect_args("fal", "fal-ai/gpt-image-2",
                                         "square_hd") == {
        "image_size": "square_hd"}


def test_aspect_args_custom_wh_ok_and_bad():
    assert shot_dash.generic_aspect_args(
        "bfl", "flux-2-klein-9b", "custom",
        {"width": 768, "height": 768}) == {"width": 768, "height": 768}
    assert shot_dash.generic_aspect_args(
        "openai", "gpt-image-2", "custom",
        {"width": 1280, "height": 720}) == {"size": "1280x720"}
    for bad in ({"width": 1000, "height": 1000},   # not a multiple of 16
                {"width": 32, "height": 32},       # below the minimum
                {"width": 5000, "height": 512},    # above the maximum
                {"width": 4096, "height": 4096},   # over 4MP
                {"width": "abc", "height": 512},   # not a number
                {"width": True, "height": 512},    # bool is not a size
                {"width": 512},                    # missing height
                None):
        assert _api_error(shot_dash.generic_aspect_args, "bfl",
                          "flux-2-klein-9b", "custom", bad).status == 400


def test_aspect_args_openai_gpt_image_2_custom_limits():
    assert shot_dash.generic_aspect_args(
        "openai", "gpt-image-2", "custom",
        {"width": 3840, "height": 2160}) == {"size": "3840x2160"}
    assert _api_error(shot_dash.generic_aspect_args, "openai", "gpt-image-2",
                      "custom", {"width": 3840, "height": 3840}).status == 400
    assert _api_error(shot_dash.generic_aspect_args, "openai", "gpt-image-2",
                      "custom", {"width": 2560, "height": 640}).status == 400


def test_aspect_args_custom_ratio_kontext():
    assert shot_dash.generic_aspect_args(
        "bfl", "flux-kontext-pro", "custom",
        {"ratio": "2.3:1"}) == {"aspect_ratio": "2.3:1"}
    assert shot_dash.generic_aspect_args(
        "bfl", "flux-pro-1.1-ultra", "custom",
        {"ratio": "21:9"}) == {"aspect_ratio": "21:9"}
    # 2.35:1 (CinemaScope) is wider than the provider's documented 21:9 cap.
    for bad in ("2.35:1", "4:1", "1:4", "garbage", "", None):
        assert _api_error(shot_dash.generic_aspect_args, "bfl",
                          "flux-kontext-pro", "custom",
                          {"ratio": bad}).status == 400


def test_aspect_args_custom_rejected_where_enum_only():
    # Every enum-only model must 400 on each custom shape, never silently
    # fall back to a default. (bfl flux-2-klein-4b DOES take custom w/h and
    # is asserted positively below.)
    for pid, model in (("fal", "fal-ai/flux-2/klein/9b"),
                       ("fal", "fal-ai/nano-banana-pro"),
                       ("openai", "gpt-image-1")):
        for custom in ({"width": 1024, "height": 1024},
                       {"ratio": "16:9"},
                       {"ratio": "garbage"},
                       None):
            assert _api_error(shot_dash.generic_aspect_args, pid, model,
                              "custom", custom).status == 400
    assert shot_dash.generic_aspect_args(
        "bfl", "flux-2-klein-4b", "custom",
        {"width": 1024, "height": 768}) == {"width": 1024, "height": 768}


def test_aspect_args_rejects_unsupported_and_unknown_tokens():
    assert _api_error(shot_dash.generic_aspect_args, "openai", "gpt-image-1",
                      "21:9").status == 400
    assert _api_error(shot_dash.generic_aspect_args, "bfl", "flux-2-klein-9b",
                      "5:3").status == 400
    assert _api_error(shot_dash.generic_aspect_args, "fal",
                      "fal-ai/flux-2/klein/9b", "21:9").status == 400
    assert _api_error(shot_dash.generic_aspect_args, "fal",
                      "fal-ai/nano-banana-pro", "landscape_16_9").status == 400
    assert _api_error(shot_dash.generic_aspect_args, "fal", "nope",
                      "16:9").status == 400


def test_providers_payload_exposes_aspects():
    stub = _JsonStub()
    shot_dash.Handler.api_generic_providers(stub)
    payload = stub.payload
    assert payload["ratios"] == list(shot_dash.GENERIC_RATIOS)
    for provider in payload["providers"]:
        for model in provider["models"]:
            assert model["aspect_options"]
            assert "aspect_custom" in model


# ---------------------------------------------------------------------------
# Recurring prompt additions + saved templates (Sep 2026)
# ---------------------------------------------------------------------------

def test_compose_generic_prompt_exact_join_only():
    assert shot_dash.compose_generic_prompt("a", "b") == "a b"
    assert shot_dash.compose_generic_prompt("a", "b", "prepend") == "b a"
    assert shot_dash.compose_generic_prompt("a", "") == "a"
    assert shot_dash.compose_generic_prompt("a", None) == "a"
    assert shot_dash.compose_generic_prompt("a", "b", "append") == "a b"
    # Nothing is trimmed, normalised or rewritten on either side.
    assert (shot_dash.compose_generic_prompt("  a  ", "  b  ")
            == "  a  " + " " + "  b  ")
    weird = "  a caf\xe9 at dusk \U0001f3ac\nsecond\tline\n"
    assert shot_dash.compose_generic_prompt(weird, "") is weird
    assert shot_dash.compose_generic_prompt(weird, "x") == weird + " x"


def _prompts_path(tmp_path, monkeypatch):
    path = tmp_path / "generic" / "generic_prompts.json"
    monkeypatch.setattr(shot_dash, "GENERIC_DIR", str(tmp_path / "generic"))
    monkeypatch.setattr(shot_dash, "GENERIC_PROMPTS_PATH", str(path))
    return path


def test_generic_prompt_state_round_trip(tmp_path, monkeypatch):
    path = _prompts_path(tmp_path, monkeypatch)
    assert shot_dash.load_generic_prompts() == {
        "addition": "", "position": "append", "templates": []}

    stub = _JsonStub()
    shot_dash.Handler.api_generic_prompt_state(
        stub, {"addition": "  1970s Kodak film, heavy grain  ",
               "position": "prepend"})
    assert stub.payload["addition"] == "  1970s Kodak film, heavy grain  "
    assert stub.payload["position"] == "prepend"
    assert path.exists()

    read = _JsonStub()
    shot_dash.Handler.api_generic_prompt_state(read)
    assert read.payload == stub.payload

    # A corrupt file reads as defaults rather than raising.
    path.write_text("{not json", encoding="utf-8")
    assert shot_dash.load_generic_prompts() == {
        "addition": "", "position": "append", "templates": []}


def test_generic_prompt_state_validation(tmp_path, monkeypatch):
    _prompts_path(tmp_path, monkeypatch)
    stub = _JsonStub()
    assert _api_error(shot_dash.Handler.api_generic_prompt_state, stub,
                      {"addition": 5}).status == 400
    assert _api_error(shot_dash.Handler.api_generic_prompt_state, stub,
                      {"position": "sideways"}).status == 400
    assert _api_error(shot_dash.Handler.api_generic_prompt_state, stub,
                      {"addition": "x" * (shot_dash.GENERIC_MAX_ADDITION + 1)}
                      ).status == 400


def test_generic_templates_crud(tmp_path, monkeypatch):
    _prompts_path(tmp_path, monkeypatch)
    stub = _JsonStub()
    shot_dash.Handler.api_generic_templates(
        stub, {"name": "Kodak", "text": "shot on 1970s Kodak film"})
    first = stub.payload["template"]
    assert first["id"] and first["name"] == "Kodak"
    assert first["text"] == "shot on 1970s Kodak film"

    shot_dash.Handler.api_generic_templates(
        stub, {"name": "Grain", "text": "heavy grain, soft contrast"})
    assert len(stub.payload["templates"]) == 2

    shot_dash.Handler.api_generic_template_update(
        stub, {"id": first["id"], "name": "Kodak 1970s",
               "text": "shot on 1970s Kodak film, warm"})
    updated = [t for t in stub.payload["templates"] if t["id"] == first["id"]][0]
    assert updated["name"] == "Kodak 1970s"
    assert updated["text"] == "shot on 1970s Kodak film, warm"

    shot_dash.Handler.api_generic_template_delete(stub, {"id": first["id"]})
    assert [t["name"] for t in stub.payload["templates"]] == ["Grain"]
    assert _api_error(shot_dash.Handler.api_generic_template_delete, stub,
                      {"id": "nope"}).status == 404
    assert _api_error(shot_dash.Handler.api_generic_template_update, stub,
                      {"id": "nope", "name": "x"}).status == 404

    # Validation
    assert _api_error(shot_dash.Handler.api_generic_templates, stub,
                      {"name": "", "text": "x"}).status == 400
    assert _api_error(shot_dash.Handler.api_generic_templates, stub,
                      {"name": "x", "text": ""}).status == 400
    assert _api_error(shot_dash.Handler.api_generic_templates, stub,
                      {"name": "x" * 61, "text": "y"}).status == 400
    assert _api_error(shot_dash.Handler.api_generic_templates, stub,
                      {"name": "x", "text": 7}).status == 400


def test_build_prompt_fill_body_is_pure():
    body = shot_dash.build_prompt_fill_body("  1970s Kodak film  ")
    assert body["model"] == shot_dash.GENERIC_PROMPT_FILL_MODEL
    assert body["messages"][0]["role"] == "system"
    assert "ONLY the fragment" in body["messages"][0]["content"]
    assert body["messages"][1] == {"role": "user",
                                   "content": "  1970s Kodak film  "}


def test_prompt_fill_requires_a_key(monkeypatch):
    monkeypatch.setattr(shot_dash, "get_openai_key", lambda: "")
    assert _api_error(shot_dash.generic_prompt_fill, "x").status == 500


def test_prompt_fill_parses_and_strips(monkeypatch):
    monkeypatch.setattr(shot_dash, "get_openai_key", lambda: "k")
    monkeypatch.setattr(shot_dash, "_generic_http_json",
                        lambda *a, **k: {"choices": [
                            {"message": {"content": "  grain, warm  "}}]})
    assert shot_dash.generic_prompt_fill("x") == "grain, warm"


def test_prompt_fill_surfaces_bad_responses(monkeypatch):
    monkeypatch.setattr(shot_dash, "get_openai_key", lambda: "k")
    monkeypatch.setattr(shot_dash, "_generic_http_json", lambda *a, **k: {})
    assert _api_error(shot_dash.generic_prompt_fill, "x").status == 502


def _fake_provider(calls):
    def fake(provider, model_id, prompt, aspect, source_bytes=None,
             quality="medium", count=1):
        calls.append(prompt)
        return [_png(1536, 1024, b"take%d" % len(calls))]
    return fake


def test_generate_appends_addition_and_records_provenance(isolated_generic,
                                                          monkeypatch):
    calls = []
    monkeypatch.setattr(shot_dash, "generic_call_provider",
                        _fake_provider(calls))
    stub = _JsonStub()
    shot_dash.Handler.api_generic_generate(
        stub, {"prompt": "a lighthouse", "provider": "bfl",
               "model": "flux-2-pro", "aspect": "landscape",
               "addition": "  shot on 1970s Kodak film  ",
               "addition_position": "append"})
    payload = stub.payload
    assert calls == ["a lighthouse   shot on 1970s Kodak film  "]
    assert payload["prompt"] == "a lighthouse   shot on 1970s Kodak film  "
    assert payload["final_prompt"] == payload["prompt"]
    assert payload["base_prompt"] == "a lighthouse"
    assert payload["addition"] == "  shot on 1970s Kodak film  "
    assert payload["addition_position"] == "append"

    entry = shot_dash.load_generic_index()[0]
    assert entry["prompt"] == payload["prompt"]
    assert entry["base_prompt"] == "a lighthouse"
    assert entry["addition"] == "  shot on 1970s Kodak film  "
    assert entry["aspect"] == "landscape"


def test_generate_prepend_position(isolated_generic, monkeypatch):
    calls = []
    monkeypatch.setattr(shot_dash, "generic_call_provider",
                        _fake_provider(calls))
    stub = _JsonStub()
    shot_dash.Handler.api_generic_generate(
        stub, {"prompt": "a lighthouse", "provider": "bfl",
               "model": "flux-2-pro", "aspect": "landscape",
               "addition": "warm", "addition_position": "prepend"})
    assert calls == ["warm a lighthouse"]
    assert stub.payload["prompt"] == "warm a lighthouse"


def test_generate_empty_addition_is_byte_verbatim(isolated_generic,
                                                  monkeypatch):
    calls = []
    monkeypatch.setattr(shot_dash, "generic_call_provider",
                        _fake_provider(calls))
    weird = "  a caf\xe9 at dusk \U0001f3ac\nsecond\tline  "
    stub = _JsonStub()
    shot_dash.Handler.api_generic_generate(
        stub, {"prompt": weird, "provider": "bfl", "model": "flux-2-pro",
               "aspect": "landscape", "addition": ""})
    assert calls == [weird]
    assert stub.payload["prompt"] == weird
    assert stub.payload["addition"] == ""
    assert shot_dash.load_generic_index()[0]["prompt"] == weird


def test_generate_addition_validation(isolated_generic, monkeypatch):
    monkeypatch.setattr(shot_dash, "generic_call_provider",
                        _fake_provider([]))
    stub = _JsonStub()
    base = {"prompt": "x", "provider": "bfl", "model": "flux-2-pro",
            "aspect": "landscape"}
    assert _api_error(shot_dash.Handler.api_generic_generate, stub,
                      dict(base, addition=5)).status == 400
    assert _api_error(
        shot_dash.Handler.api_generic_generate, stub,
        dict(base, addition="x" * (shot_dash.GENERIC_MAX_ADDITION + 1))
    ).status == 400
    assert _api_error(shot_dash.Handler.api_generic_generate, stub,
                      dict(base, addition_position="sideways")).status == 400


# --- dsh minimal-mode review (deepseek-v4.1-flash) regression tests, 2c3cb34


def test_openai_edit_auto_sends_documented_auto_size(monkeypatch):
    """BLOCKER regression: aspect "auto" carries no size key, and the edits
    multipart builder used payload["size"] -> KeyError -> HTTP 500. The fix
    sends the documented "auto" token instead of omitting the field."""
    captured = {}

    def fake_http(url, data=None, headers=None, timeout=None):
        captured["url"] = url
        captured["body"] = data
        return {"data": [{"b64_json": base64.b64encode(_png(16, 9)).decode()}]}

    monkeypatch.setattr(shot_dash, "_generic_http_json", fake_http)
    out = shot_dash.generic_openai_call(
        "a prompt", "gpt-image-2", "auto", "test-key",
        source_bytes=_png(16, 9), quality="low", count=1, size_args={})
    body = captured["body"]
    assert captured["url"].endswith("/images/edits")
    assert b'name="size"' in body
    assert b'\r\n\r\nauto\r\n' in body
    assert b'name="prompt"' in body
    assert out and isinstance(out, list)


def test_openai_edit_with_explicit_size_still_sends_it(monkeypatch):
    captured = {}

    def fake_http(url, data=None, headers=None, timeout=None):
        captured["body"] = data
        return {"data": [{"b64_json": base64.b64encode(_png(16, 9)).decode()}]}

    monkeypatch.setattr(shot_dash, "_generic_http_json", fake_http)
    shot_dash.generic_openai_call(
        "a prompt", "gpt-image-2", "16:9", "test-key",
        source_bytes=_png(16, 9), quality="low", count=1,
        size_args=shot_dash.generic_aspect_args("openai", "gpt-image-2", "16:9"))
    assert b'name="size"' in captured["body"]
    assert b"1280x720" in captured["body"]


def test_custom_size_absurd_numbers_are_400_not_500():
    # int() on a 5000-digit string raises ValueError (CPython digit limit).
    assert _api_error(shot_dash.generic_aspect_args, "bfl", "flux-2-klein-4b",
                      "custom", {"width": "9" * 5000,
                                 "height": 1024}).status == 400
    assert _api_error(shot_dash.generic_aspect_args, "bfl", "flux-2-klein-4b",
                      "custom", {"width": 10 ** 30,
                                 "height": 1024}).status == 400


def test_legacy_aspect_names_are_case_insensitive():
    base = shot_dash.generic_aspect_args("openai", "gpt-image-2", "landscape")
    for token in ("Landscape", "LANDSCAPE", " square ", "Portrait", "AUTO"):
        assert isinstance(
            shot_dash.generic_aspect_args("openai", "gpt-image-2", token), dict)
    assert shot_dash.generic_aspect_args(
        "openai", "gpt-image-2", "Landscape") == base


def test_generic_templates_are_capped(tmp_path, monkeypatch):
    _prompts_path(tmp_path, monkeypatch)
    stub = _JsonStub()
    for i in range(shot_dash.GENERIC_MAX_TEMPLATES):
        shot_dash.Handler.api_generic_templates(
            stub, {"name": "t%d" % i, "text": "x"})
    assert len(stub.payload["templates"]) == shot_dash.GENERIC_MAX_TEMPLATES
    assert _api_error(shot_dash.Handler.api_generic_templates, stub,
                      {"name": "one too many", "text": "x"}).status == 400
    # Deleting one frees a slot again.
    shot_dash.Handler.api_generic_template_delete(
        stub, {"id": stub.payload["templates"][0]["id"]})
    shot_dash.Handler.api_generic_templates(
        stub, {"name": "fits again", "text": "x"})
    assert len(stub.payload["templates"]) == shot_dash.GENERIC_MAX_TEMPLATES


def test_prompt_fill_rejects_empty_instruction(monkeypatch):
    monkeypatch.setattr(shot_dash, "get_openai_key", lambda: "k")
    for bad in ("", "   ", None, 7):
        assert _api_error(shot_dash.generic_prompt_fill, bad).status == 400


def test_prompt_fill_rejects_null_and_overlong_output(monkeypatch):
    monkeypatch.setattr(shot_dash, "get_openai_key", lambda: "k")
    too_long = "x" * (shot_dash.GENERIC_MAX_ADDITION + 1)
    for content in (None, "", "   ", too_long):
        monkeypatch.setattr(
            shot_dash, "_generic_http_json",
            lambda *a, _c=content, **k: {"choices": [{"message":
                                                      {"content": _c}}]})
        assert _api_error(shot_dash.generic_prompt_fill, "grain").status == 502


@pytest.mark.parametrize("scenario", [
    "shots-last", "shots-first", "refs-failure", "shotlist-failure", "refs-pending",
])
def test_refresh_data_updates_edited_images_independently(scenario):
    """Execute the real refresh coordinator with controlled fetch completion.

    After editShot has selected v2, unrelated reads must not leave the viewer
    on v1; the shotlist must render from the refreshed sceneThumbs regardless
    of request order. Node runs the inline JS without a browser dependency.
    """
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to execute the inline-JS regression")
    html = open(os.path.join(os.path.dirname(shot_dash.__file__),
                             "index.html")).read()
    start = "function refreshData(){"
    end = "function refreshAll(){"
    assert html.count(start) == html.count(end) == 1
    refresh_js = html.split(start, 1)[1].split(end, 1)[0]
    harness = r"""
const scenario = process.argv[1];
const S = {selectedKey: 'v2.png', current: 'v1.png', sceneThumbs: {'7': 'v1.png'}};
const displayed = {viewer: 'v1.png', shotlist: 'v1.png'};
const errors = [];
const toast = message => errors.push(message);
function deferred(){
  let resolve, reject;
  const promise = new Promise((a,b) => { resolve=a; reject=b; });
  return {promise, resolve, reject};
}
const shots = deferred(), refs = deferred(), shotlist = deferred();
async function fetchShots(){
  await shots.promise;
  S.current = 'v2.png'; S.sceneThumbs['7'] = 'v2.png';
}
function fetchRefs(){ return refs.promise; }
async function fetchShotlist(){ await shotlist.promise; renderShotlist(); }
function renderShotlist(){ displayed.shotlist = S.sceneThumbs['7']; }
function fetchCosts(){}
async function fetchPresentations(){}
function shotByKey(key){ return key === S.current; }
function selectShot(key){ displayed.viewer = key; }
function clearViewer(){ displayed.viewer = null; }
const tick = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  const done = refreshData();
  if (scenario === 'shots-first'){
    shots.resolve(); await tick(); shotlist.resolve(); refs.resolve();
  } else if (scenario === 'refs-pending'){
    shots.resolve(); shotlist.resolve(); await tick();
    displayed.beforeRefs = displayed.viewer;
    refs.resolve();
  } else {
    if (scenario === 'shotlist-failure') shotlist.reject(new Error('shotlist failed'));
    else shotlist.resolve();
    if (scenario === 'refs-failure') refs.reject(new Error('refs failed'));
    else refs.resolve();
    await tick(); shots.resolve();
  }
  await done; await tick();
  console.log(JSON.stringify({displayed, errors}));
})().catch(e => {console.error(e); process.exitCode=1;});
"""
    result = subprocess.run([node, "-e", start + refresh_js + harness, scenario],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    state = json.loads(result.stdout)
    assert state["displayed"]["viewer"] == "v2.png", state
    assert state["displayed"]["shotlist"] == "v2.png", state
    if scenario == "refs-pending":
        assert state["displayed"]["beforeRefs"] == "v2.png", state
    expected_errors = {"refs-failure": ["refs failed"],
                       "shotlist-failure": ["shotlist failed"]}
    assert state["errors"] == expected_errors.get(scenario, []), state


# --- concurrent generic generations (2026-09-08) ---------------------------
# Requirement: a new generation can start while another is still running.
# Backend precondition — the route is throttled (semaphore), not serialised.
def test_generic_generate_can_run_concurrently():
    assert "/api/generic/generate" in shot_dash.THROTTLED_ROUTES
    assert shot_dash.GEN_CONCURRENCY >= 2


# Frontend regression — the Generic tab used to gate on a single G.busy flag,
# so a second Generate click was swallowed until the first finished.
def test_generic_ui_allows_a_second_run_while_one_is_in_flight():
    html = open(os.path.join(os.path.dirname(shot_dash.__file__),
                             "index.html")).read()
    assert "G.busy" not in html
    assert "btn.disabled = !$('genericModel').value;" in html
    assert "G.running++" in html
    assert "Date.now() - G.lastRunAt < 600" in html   # double-click debounce


@pytest.fixture
def presentations_project(tmp_path, monkeypatch):
    sd = shot_dash
    monkeypatch.setattr(sd, "PROJECTS_DIR", str(tmp_path))
    monkeypatch.setattr(sd, "ACTIVE_PATH", str(tmp_path / "active.json"))
    for key in ("PROJECT", "CSV_PATH", "FRAMES_DIR", "REFS_DIR",
                "SHOTLIST_PATH", "CANON_DIR"):
        monkeypatch.setattr(sd, key, getattr(sd, key))
    monkeypatch.setattr(sd._TLS, "ctx", None, raising=False)
    for name in ("first", "second"):
        sd.save_settings(sd.default_settings(name))
    sd.load_project("first")
    handler = object.__new__(sd.Handler)
    handler._json = lambda payload: setattr(handler, "payload", payload)
    return handler, tmp_path / "first" / "presentations.json"


def presentation_post(handler, action="", **data):
    path = "/api/presentations" + ("/" + action if action else "")
    result = shot_dash.Handler.POST_ROUTES[path](handler, data)
    assert result == handler.payload
    return result


def test_presentations_lifecycle_and_persistence(presentations_project):
    from datetime import datetime
    handler, path = presentations_project
    handler.path = "/api/presentations"
    handler.do_GET()
    assert handler.payload == {"presentations": []}
    assert not path.exists()

    def post(action="", **data):
        result = presentation_post(handler, action, **data)
        store = json.loads(path.read_text())
        assert path.read_text() == json.dumps(store, indent=2)
        if "presentation" in result:
            assert result["presentation"] in store["presentations"]
        return result

    pres = post(name=" Name ")["presentation"]
    assert pres["id"] == "pres_1"
    assert pres["name"] == "Name"
    assert pres["items"] == []
    datetime.fromisoformat(pres["created"].replace("Z", "+00:00"))
    pid = pres["id"]
    files = ["waif_sc_1_v2.png", "b.png", "c.png"]
    pres = post("add", id=pid, files=files)["presentation"]
    assert [i["file"] for i in pres["items"]] == files
    assert all(i["kind"] == "frame" and i["caption"] == "" for i in pres["items"])
    for item in pres["items"]:
        datetime.fromisoformat(item["added"].replace("Z", "+00:00"))
    assert post("add", id=pid, files=files)["presentation"]["items"] == pres["items"]
    pres = post("remove", id=pid, file="b.png")["presentation"]
    assert [i["file"] for i in pres["items"]] == [files[0], "c.png"]
    pres = post("reorder", id=pid, order=["c.png"])["presentation"]
    assert [i["file"] for i in pres["items"]] == ["c.png", files[0]]
    pres = post("caption", id=pid, file="c.png", caption="Caption")["presentation"]
    assert pres["items"][0]["caption"] == "Caption"
    pres = post("rename", id=pid, name="Renamed")["presentation"]
    assert pres["name"] == "Renamed"
    assert pres["updated"] >= pres["created"]
    handler.do_GET()
    assert handler.payload == {"presentations": [pres]}
    assert post("delete", id=pid) == {"ok": True}
    assert json.loads(path.read_text()) == {"presentations": []}


@pytest.mark.parametrize("action", ["rename", "delete", "add", "remove", "reorder", "caption"])
def test_presentations_unknown_id(presentations_project, action):
    handler, _ = presentations_project
    with pytest.raises(shot_dash.ApiError, match="^Presentation not found$") as exc:
        presentation_post(handler, action, id="missing")
    assert exc.value.status == 404


@pytest.mark.parametrize("action,data", [
    ("", {}), ("", {"name": "  "}),
    ("rename", {}), ("rename", {"name": " "}),
    ("add", {}), ("add", {"files": []}), ("add", {"files": "a.png"}),
    ("add", {"files": ["a.png", " "]}),
    ("remove", {}), ("remove", {"file": " "}),
    ("caption", {}), ("caption", {"file": " "}),
    ("reorder", {}), ("reorder", {"order": "a.png"}),
])
def test_presentations_validation_preserves_disk(presentations_project, action, data):
    handler, path = presentations_project
    pid = presentation_post(handler, name="Name")["presentation"]["id"]
    before = path.read_bytes()
    with pytest.raises(shot_dash.ApiError) as exc:
        presentation_post(handler, action, id=pid, **data)
    assert exc.value.status == 400
    if action in ("", "rename"):
        assert str(exc.value) == "Name is required"
    assert path.read_bytes() == before


def test_presentations_project_switch_and_snapshot(presentations_project):
    handler, path = presentations_project
    first = presentation_post(handler, name="First")["presentation"]
    old_ctx = shot_dash.ctx()
    shot_dash.load_project("second")
    assert shot_dash.load_presentations() == {"presentations": []}
    second = presentation_post(handler, name="Second")["presentation"]
    assert second["id"] == "pres_1"
    second_ctx = shot_dash.ctx()
    shot_dash.set_ctx(old_ctx)
    presentation_post(handler, "rename", id=first["id"], name="Old request")
    shot_dash.set_ctx(second_ctx)
    assert shot_dash.load_presentations() == {"presentations": [second]}
    shot_dash.load_project("first")
    assert shot_dash.load_presentations() == json.loads(path.read_text())
    assert shot_dash.load_presentations()["presentations"][0]["name"] == "Old request"


def test_presentations_ids_duplicates_and_partial_reorder(presentations_project):
    handler, path = presentations_project
    first = presentation_post(handler, name="First")["presentation"]
    first["id"] = "pres_12"
    path.write_text(json.dumps({"presentations": [first]}))
    pid = presentation_post(handler, name="Next")["presentation"]["id"]
    assert pid == "pres_13"
    pres = presentation_post(handler, "add", id=pid, files=["a", "b", "a", "c", "d"], kind="ref")["presentation"]
    assert [i["file"] for i in pres["items"]] == ["a", "b", "c", "d"]
    assert all(i["kind"] == "ref" for i in pres["items"])
    pres = presentation_post(handler, "reorder", id=pid, order=["c", "c", "unknown"], kind="ref")["presentation"]
    assert [i["file"] for i in pres["items"]] == ["c", "a", "b", "d"]


def test_presentations_dedupe_is_keyed_by_file_and_kind(presentations_project):
    handler, _ = presentations_project
    pid = presentation_post(handler, name="Deck")["presentation"]["id"]
    presentation_post(handler, "add", id=pid, files=["shared.png"])
    pres = presentation_post(handler, "add", id=pid, files=["shared.png"], kind="ref")["presentation"]
    assert [(item["file"], item["kind"]) for item in pres["items"]] == [
        ("shared.png", "frame"), ("shared.png", "ref")]
    assert presentation_post(handler, "add", id=pid, files=["shared.png"], kind="ref")["presentation"]["items"] == pres["items"]


def test_presentations_same_file_different_kind_are_separate_items(presentations_project):
    handler, _ = presentations_project
    pid = presentation_post(handler, name="Deck")["presentation"]["id"]
    presentation_post(handler, "add", id=pid, files=["dup.png", "other.png"])
    presentation_post(handler, "add", id=pid, files=["dup.png"], kind="ref")
    pres = presentation_post(handler, "caption", id=pid, file="dup.png", kind="ref",
                             caption="Ref caption")["presentation"]
    assert [(i["file"], i["kind"], i["caption"]) for i in pres["items"]] == [
        ("dup.png", "frame", ""), ("other.png", "frame", ""), ("dup.png", "ref", "Ref caption")]
    pres = presentation_post(handler, "reorder", id=pid, order=[
        {"file": "dup.png", "kind": "ref"}, "other.png"])["presentation"]
    assert [(i["file"], i["kind"]) for i in pres["items"]] == [
        ("dup.png", "ref"), ("other.png", "frame"), ("dup.png", "frame")]
    pres = presentation_post(handler, "remove", id=pid, file="dup.png")["presentation"]
    assert [(i["file"], i["kind"]) for i in pres["items"]] == [
        ("dup.png", "ref"), ("other.png", "frame")]


@pytest.mark.parametrize("action,data", [
    ("add", {"files": ["a.png"], "kind": "bogus"}),
    ("remove", {"file": "a.png", "kind": "bogus"}),
    ("caption", {"file": "a.png", "kind": ""}),
    ("reorder", {"order": [{"file": "a.png", "kind": "bogus"}]}),
])
def test_presentations_reject_unknown_kind(presentations_project, action, data):
    handler, path = presentations_project
    pid = presentation_post(handler, name="Name")["presentation"]["id"]
    before = path.read_bytes()
    with pytest.raises(shot_dash.ApiError, match="^Kind must be one of") as exc:
        presentation_post(handler, action, id=pid, **data)
    assert exc.value.status == 400
    assert path.read_bytes() == before


def test_presentations_concurrent_writes(presentations_project):
    from concurrent.futures import ThreadPoolExecutor
    _, path = presentations_project
    context = shot_dash.ctx()

    def create(n):
        shot_dash.set_ctx(context)
        return shot_dash.mutate_presentation({"name": str(n)}, "create")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(create, range(24)))
    ids = {result["presentation"]["id"] for result in results}
    assert ids == {"pres_%d" % n for n in range(1, 25)}
    assert len(json.loads(path.read_text())["presentations"]) == 24


@pytest.mark.parametrize("content", ['{"presentations":', '{"presentations": null}'])
def test_presentations_invalid_store_not_overwritten(presentations_project, content):
    handler, path = presentations_project
    path.write_text(content)
    with pytest.raises(shot_dash.ApiError) as exc:
        presentation_post(handler, name="Name")
    assert exc.value.status == 500
    assert path.read_text() == content


def test_presentations_failed_replace_preserves_disk(presentations_project, monkeypatch):
    handler, path = presentations_project
    presentation_post(handler, name="Original")
    before = path.read_bytes()

    def fail_replace(*args):
        raise OSError("Simulated failure")

    monkeypatch.setattr(shot_dash.os, "replace", fail_replace)
    with pytest.raises(OSError, match="Simulated failure"):
        presentation_post(handler, name="New")
    assert path.read_bytes() == before
    assert not path.with_suffix(".json.tmp").exists()


def test_presentation_pdf_export_creates_title_and_item_pages(
    presentations_project, tmp_path, monkeypatch
):
    from PIL import Image, PdfImagePlugin  # noqa: F401

    handler, _ = presentations_project
    frames = tmp_path / "first" / "frames"
    Image.new("RGB", (320, 180), "red").save(frames / "one.png")
    Image.new("RGB", (180, 320), "blue").save(frames / "two.png")
    csv_file = tmp_path / "shots.csv"
    csv_file.write_text("scene_number,shot_number,output_file\n"
                        "7,2,one.png\n8,3,two.png\n", encoding="utf-8")
    monkeypatch.setattr(shot_dash, "csv_path", lambda: str(csv_file))

    pid = presentation_post(handler, name="A / Nice Deck") ["presentation"]["id"]
    presentation_post(handler, "add", id=pid, files=["one.png", "two.png"])
    result = shot_dash.Handler.POST_ROUTES["/api/presentations/export"](
        handler, {"id": pid}
    )
    pdf_path = tmp_path / "first" / result["pdf"]
    assert pdf_path.is_file()
    assert pdf_path.read_bytes().startswith(b"%PDF")
    assert result["skipped"] == []
    assert pdf_path.read_bytes().count(b"/Type /Page") - pdf_path.read_bytes().count(b"/Type /Pages") == 3
    assert result["url"].startswith("api/presentation_pdf/")


def test_presentation_image_paths_and_pdf_export_mixed_kinds(
    presentations_project, tmp_path, monkeypatch
):
    from PIL import Image

    handler, _ = presentations_project
    project = tmp_path / "first"
    refs = project / "refs" / "characters"
    generic_images = tmp_path / "generic-images"
    generic_sources = tmp_path / "generic-sources"
    refs.mkdir(parents=True)
    generic_images.mkdir()
    generic_sources.mkdir()
    Image.new("RGB", (100, 100), "red").save(project / "frames" / "frame.png")
    Image.new("RGB", (100, 100), "blue").save(refs / "ref.png")
    Image.new("RGB", (100, 100), "green").save(generic_images / "generic.png")
    monkeypatch.setattr(shot_dash, "GENERIC_IMAGES_DIR", str(generic_images))
    monkeypatch.setattr(shot_dash, "GENERIC_SOURCES_DIR", str(generic_sources))

    assert shot_dash.presentation_image_path({"file": "characters/ref.png", "kind": "ref"}) == str(refs / "ref.png")
    assert shot_dash.presentation_image_path({"file": "generic.png", "kind": "generic"}) == str(generic_images / "generic.png")

    pid = presentation_post(handler, name="Mixed Deck")["presentation"]["id"]
    presentation_post(handler, "add", id=pid, files=["frame.png"])
    presentation_post(handler, "add", id=pid, files=["characters/ref.png"], kind="ref")
    presentation_post(handler, "add", id=pid, files=["generic.png"], kind="generic")
    result = shot_dash.Handler.POST_ROUTES["/api/presentations/export"](handler, {"id": pid})
    pdf_path = project / result["pdf"]
    assert result["skipped"] == []
    assert pdf_path.read_bytes().count(b"/Type /Page") - pdf_path.read_bytes().count(b"/Type /Pages") == 4


def test_presentation_pdf_export_skips_missing_and_empty_is_400(
    presentations_project, tmp_path
):
    handler, _ = presentations_project
    pid = presentation_post(handler, name="Deck") ["presentation"]["id"]
    presentation_post(handler, "add", id=pid, files=["missing.png"])
    with pytest.raises(shot_dash.ApiError, match="^Nothing to export$") as exc:
        shot_dash.Handler.POST_ROUTES["/api/presentations/export"](
            handler, {"id": pid}
        )
    assert exc.value.status == 400

    empty = presentation_post(handler, name="Empty") ["presentation"]["id"]
    with pytest.raises(shot_dash.ApiError, match="^Nothing to export$") as exc:
        shot_dash.Handler.POST_ROUTES["/api/presentations/export"](
            handler, {"id": empty}
        )
    assert exc.value.status == 400


def test_presentation_pdf_export_reports_missing_alongside_existing(
    presentations_project, tmp_path
):
    from PIL import Image

    handler, _ = presentations_project
    Image.new("RGB", (100, 100), "green").save(tmp_path / "first" / "frames" / "ok.png")
    pid = presentation_post(handler, name="Deck") ["presentation"]["id"]
    presentation_post(handler, "add", id=pid, files=["ok.png", "gone.png"])
    result = shot_dash.Handler.POST_ROUTES["/api/presentations/export"](
        handler, {"id": pid}
    )
    assert result["skipped"] == ["gone.png"]
    assert (tmp_path / "first" / result["pdf"]).is_file()


def test_presentation_pdf_get_rejects_traversal(presentations_project):
    handler, _ = presentations_project
    handler.path = "/api/presentation_pdf/%2e%2e%2fsecret.pdf"
    with pytest.raises(shot_dash.ApiError) as exc:
        handler._route_get()
    assert exc.value.status == 400


def _pdf_page_count(path):
    data = path.read_bytes()
    return data.count(b"/Type /Page ") + data.count(b"/Type /Page>>")


def test_presentation_pdf_long_caption_and_title_fit_on_page(
    presentations_project, tmp_path
):
    from PIL import Image, ImageDraw

    handler, _ = presentations_project
    Image.new("RGB", (1600, 900), "red").save(tmp_path / "first" / "frames" / "wide.png")
    pid = presentation_post(handler, name="Very long title " * 20)["presentation"]["id"]
    presentation_post(handler, "add", id=pid, files=["wide.png"])
    presentation_post(handler, "caption", id=pid, file="wide.png",
                      caption="A long caption that keeps going. " * 60)
    result = shot_dash.Handler.POST_ROUTES["/api/presentations/export"](handler, {"id": pid})
    assert _pdf_page_count(tmp_path / "first" / result["pdf"]) == 2

    draw = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    font = shot_dash.presentation_font(25)
    lines = shot_dash._wrap_text(draw, "word " * 500, font, 600, 4)
    assert len(lines) == 4 and lines[-1].endswith("…")
    assert all(shot_dash._text_width(draw, line, font) <= 600 for line in lines)
    long_word = shot_dash._wrap_text(draw, "x" * 400, font, 300, 10)
    assert all(shot_dash._text_width(draw, line, font) <= 300 for line in long_word)


def test_presentation_pdf_export_without_system_fonts(
    presentations_project, tmp_path, monkeypatch
):
    from PIL import Image

    handler, _ = presentations_project
    monkeypatch.setattr(shot_dash, "PRESENTATION_FONTS", ("/nonexistent/a.ttf",))
    monkeypatch.setattr(shot_dash, "PRESENTATION_BOLD_FONTS", ("/nonexistent/b.ttf",))
    Image.new("RGB", (100, 100), "green").save(tmp_path / "first" / "frames" / "ok.png")
    pid = presentation_post(handler, name="Deck")["presentation"]["id"]
    presentation_post(handler, "add", id=pid, files=["ok.png"])
    presentation_post(handler, "caption", id=pid, file="ok.png", caption="Caption")
    result = shot_dash.Handler.POST_ROUTES["/api/presentations/export"](handler, {"id": pid})
    assert _pdf_page_count(tmp_path / "first" / result["pdf"]) == 2


def test_presentation_pdf_exports_never_overwrite(presentations_project, tmp_path, monkeypatch):
    from PIL import Image

    handler, _ = presentations_project
    monkeypatch.setattr(shot_dash.time, "strftime", lambda fmt, *a: "20260101-000000")
    Image.new("RGB", (100, 100), "green").save(tmp_path / "first" / "frames" / "ok.png")
    pid = presentation_post(handler, name="Deck")["presentation"]["id"]
    presentation_post(handler, "add", id=pid, files=["ok.png"])
    export = shot_dash.Handler.POST_ROUTES["/api/presentations/export"]
    names = [export(handler, {"id": pid})["pdf"] for _ in range(3)]
    assert names == ["exports/Deck-20260101-000000.pdf", "exports/Deck-20260101-000000-2.pdf",
                     "exports/Deck-20260101-000000-3.pdf"]


def test_presentation_pdf_nothing_to_export_leaves_no_file(presentations_project, tmp_path):
    handler, _ = presentations_project
    pid = presentation_post(handler, name="Deck")["presentation"]["id"]
    presentation_post(handler, "add", id=pid, files=["missing.png"])
    with pytest.raises(shot_dash.ApiError, match="^Nothing to export$"):
        shot_dash.Handler.POST_ROUTES["/api/presentations/export"](handler, {"id": pid})
    assert list((tmp_path / "first" / "exports").glob("*.pdf")) == []


def test_presentation_item_labels():
    by_file = {"f.png": {"scene_number": "7", "shot_number": "2"}}
    label = shot_dash.presentation_item_label
    assert label({"file": "f.png", "kind": "frame"}, by_file) == "Scene 7 · Shot 2"
    assert label({"file": "f.png", "kind": "ref"}, by_file) == "f.png"
    assert label({"file": "chars/joe.png", "kind": "ref"}, by_file) == "joe.png"
    assert label({"file": "unknown.png"}, by_file) == "unknown.png"


def test_moving_a_ref_repoints_presentations(presentations_project, tmp_path):
    from PIL import Image

    handler, path = presentations_project
    refs = tmp_path / "first" / "refs"
    (refs / "characters").mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (10, 10)).save(refs / "characters" / "joe.png")
    pid = presentation_post(handler, name="Deck")["presentation"]["id"]
    presentation_post(handler, "add", id=pid, files=["characters/joe.png"], kind="ref")
    presentation_post(handler, "add", id=pid, files=["characters/joe.png"])  # a frame: untouched

    def items():
        return [(i["file"], i["kind"]) for i in json.loads(path.read_text())["presentations"][0]["items"]]

    shot_dash.Handler.api_ref_move(handler, {"file": "characters/joe.png", "category": "leads"})
    assert items() == [("leads/joe.png", "ref"), ("characters/joe.png", "frame")]
    shot_dash.Handler.api_ref_archive(handler, {"file": "leads/joe.png"})
    assert items() == [("_archive/leads/joe.png", "ref"), ("characters/joe.png", "frame")]
    shot_dash.Handler.api_ref_restore(handler, {"file": "_archive/leads/joe.png"})
    assert items() == [("leads/joe.png", "ref"), ("characters/joe.png", "frame")]


def test_ref_move_survives_corrupt_presentations_store(presentations_project, tmp_path):
    from PIL import Image

    handler, path = presentations_project
    refs = tmp_path / "first" / "refs"
    (refs / "a").mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (10, 10)).save(refs / "a" / "x.png")
    path.write_text("{bad")
    shot_dash.Handler.api_ref_move(handler, {"file": "a/x.png", "category": "b"})
    assert (refs / "b" / "x.png").is_file()
    assert path.read_text() == "{bad"


def test_glyphless_font_is_valid_truetype():
    from PIL import ImageFont
    ttf = shot_dash._glyphless_ttf()
    font = ImageFont.truetype(io.BytesIO(ttf), 20)
    assert font.getlength("abc") == 30  # every char is the blank 500-unit glyph


def test_presentation_pdf_has_searchable_text_in_any_script(
    presentations_project, tmp_path
):
    import shutil
    import subprocess
    from PIL import Image

    handler, _ = presentations_project
    Image.new("RGB", (100, 100), "green").save(tmp_path / "first" / "frames" / "ok.png")
    pid = presentation_post(handler, name="Обзор 第一幕")["presentation"]["id"]
    presentation_post(handler, "add", id=pid, files=["ok.png"])
    presentation_post(handler, "caption", id=pid, file="ok.png", caption="Кадр — 日本語 🎬")
    result = shot_dash.Handler.POST_ROUTES["/api/presentations/export"](handler, {"id": pid})
    data = (tmp_path / "first" / result["pdf"]).read_bytes()
    assert b"3 Tr" in data and b"/ToUnicode" in data
    for ch in "ОК第日🎬":
        assert ch.encode("utf-16-be").hex().upper().encode() in data
    if shutil.which("pdftotext"):
        text = subprocess.run(["pdftotext", str(tmp_path / "first" / result["pdf"]), "-"],
                              capture_output=True, text=True, check=True).stdout
        assert "Обзор 第一幕" in text
        assert "Кадр — 日本語 🎬" in text
        assert "ok.png" in text


def test_font_for_text_falls_back_for_missing_glyphs(monkeypatch):
    from PIL import ImageFont
    import glob
    candidates = [p for p in glob.glob("/usr/share/fonts/**/*", recursive=True)
                  if p.endswith((".ttf", ".ttc", ".otf"))
                  and ("wqy" in p or "CJK" in p or "ipa" in p.lower())]
    if not candidates or not os.path.exists(shot_dash.PRESENTATION_FONTS[0]):
        pytest.skip("needs DejaVu and a CJK font")
    monkeypatch.setattr(shot_dash, "PRESENTATION_FALLBACK_FONTS", tuple(candidates))
    base = ImageFont.truetype(shot_dash.PRESENTATION_FONTS[0], 25)
    cache = {}
    assert shot_dash._font_for_text("Plain Latin, Кириллица", base, cache) is base
    alt = shot_dash._font_for_text("日本語", base, cache)
    assert alt is not base and alt.path in candidates


# -- Screenplay import ---------------------------------------------------------

SAMPLE_FDX = """<?xml version="1.0" encoding="UTF-8" standalone="no" ?>
<FinalDraft DocumentType="Script" Template="No" Version="5">
  <Content>
    <Paragraph Type="Scene Heading" Number="11">
      <SceneProperties Length="3/8" Page="4"><Summary><Paragraph><Text>Ben wakes.</Text></Paragraph></Summary></SceneProperties>
      <Text>INT. MOTEL ROOM -- DAY</Text>
    </Paragraph>
    <Paragraph Type="Action"><Text>BEN wakes. </Text><Text Style="Bold">Hungover.</Text></Paragraph>
    <Paragraph Type="Character"><Text>BEN (V.O.)</Text></Paragraph>
    <Paragraph Type="Parenthetical"><Text>quietly</Text></Paragraph>
    <Paragraph Type="Dialogue"><Text>Where's Jack?</Text></Paragraph>
    <Paragraph Type="Scene Heading"><Text>INT. BATHROOM</Text></Paragraph>
    <Paragraph Type="Action"><Text>Empty.</Text></Paragraph>
    <Paragraph Type="Character"><Text>MARIE (CONT'D)</Text></Paragraph>
    <Paragraph Type="Dialogue"><Text>Gone.</Text></Paragraph>
    <Paragraph Type="Scene Heading" Number="12A">
      <SceneProperties Length="1/8"/>
      <Text>EXT. MOTEL - NIGHT</Text>
    </Paragraph>
    <Paragraph>
      <DualDialogue>
        <Paragraph Type="Character"><Text>BEN</Text></Paragraph>
        <Paragraph Type="Dialogue"><Text>Jack!</Text></Paragraph>
        <Paragraph Type="Character"><Text>MARIE</Text></Paragraph>
        <Paragraph Type="Dialogue"><Text>Jack!</Text></Paragraph>
      </DualDialogue>
    </Paragraph>
  </Content>
</FinalDraft>
"""

SAMPLE_FOUNTAIN = """Title: The Waif

INT. MOTEL ROOM - DAY #11#

Ben wakes. Hungover.

BEN (V.O.)
(quietly)
Where's Jack?

.INT. BATHROOM

Empty.

EXT. MOTEL - NIGHT #12A#

MARIE
Jack!
"""


def test_parse_fdx_screenplay_numbers_text_and_characters():
    scenes = shot_dash.parse_screenplay_file("draft.fdx", SAMPLE_FDX)
    assert [(s["number"], s["number_source"]) for s in scenes] == [
        ("11", "script"), ("11A", "derived"), ("12A", "script")]
    first, added, second = scenes
    assert first["slugline"] == "INT. MOTEL ROOM -- DAY"
    assert (first["ie"], first["location"], first["time"]) == ("INT", "MOTEL ROOM", "Day")
    assert first["page_eighths"] == 3
    assert first["synopsis"] == "Ben wakes."
    assert first["characters"] == ["BEN"]
    assert first["text"].startswith("BEN wakes. Hungover.\n\nBEN (V.O.)\n(quietly)\nWhere's Jack?")
    # a heading with no stored number is numbered as Fade In prints it
    assert added["slugline"] == "INT. BATHROOM" and added["characters"] == ["MARIE"]
    assert added["text"] == "Empty.\n\nMARIE (CONT'D)\nGone."
    assert second["characters"] == ["BEN", "MARIE"]  # dual dialogue
    assert second["page_eighths"] == 1


def test_parse_fountain_screenplay_matches_fdx():
    scenes = shot_dash.parse_screenplay_file("draft.fountain", SAMPLE_FOUNTAIN)
    assert [s["number"] for s in scenes] == ["11", "11A", "12A"]
    assert scenes[0]["characters"] == ["BEN"]
    assert scenes[1]["slugline"] == "INT. BATHROOM"
    assert scenes[2]["characters"] == ["MARIE"]
    assert scenes[2]["slugline"] == "EXT. MOTEL - NIGHT"


def test_unnumbered_script_is_numbered_in_order():
    text = "INT. A - DAY\n\nOne.\n\nEXT. B - NIGHT\n\nTwo.\n"
    scenes = shot_dash.parse_screenplay_file("x.fountain", text)
    assert [(s["number"], s["number_source"]) for s in scenes] == [("1", "auto"), ("2", "auto")]


@pytest.mark.parametrize("filename,content,message", [
    ("x.docx", "whatever", "Upload a Fade In project"),
    ("x.fdx", "<FinalDraft><Content/></FinalDraft>", "No scenes found"),
    ("x.fdx", "<html/>", "Not a Final Draft"),
    ("x.fdx", "not xml", "Not a valid Final Draft"),
    ("x.fdx", '<!DOCTYPE x [<!ENTITY a "b">]><FinalDraft/>', "DOCTYPE"),
])
def test_screenplay_file_errors(filename, content, message):
    with pytest.raises(shot_dash.ApiError, match=message) as exc:
        shot_dash.parse_screenplay_file(filename, content)
    assert exc.value.status == 400


@pytest.fixture
def screenplay_project(presentations_project, tmp_path):
    handler, _ = presentations_project
    rows = []
    for sc, sn, loc, of in [("11", "1", "INT. MOTEL ROOM - DAY", "a.png"),
                            ("11", "2", "Motel Room (custom)", "b.png"),
                            ("99", "1", "", "c.png")]:
        row = {c: "" for c in shot_dash.CSV_COLUMNS}
        row.update(scene_number=sc, shot_number=sn, location=loc, output_file=of,
                   fountain_text="old text", prompt="keep me", status="approved")
        rows.append(row)
    shot_dash.write_csv(rows, shot_dash.CSV_COLUMNS)
    sl = {c: "" for c in shot_dash.SHOTLIST_COLUMNS}
    sl.update({"Order": "1", "Scene": "11", "Fountain Excerpt": "old"})
    shot_dash.write_shotlist([sl])
    monkey_old = {"11": {"slugline": "INT. MOTEL ROOM - DAY", "text": "old text"},
                  "99": {"slugline": "INT. GONE - DAY", "text": "gone"}}
    return handler, tmp_path / "first", monkey_old


def test_screenplay_preview_reports_changes_without_writing(screenplay_project, monkeypatch):
    handler, project, old = screenplay_project
    monkeypatch.setattr(shot_dash, "current_scene_map", lambda: old)
    before = (project / "shots.csv").read_bytes()
    result = shot_dash.Handler.POST_ROUTES["/api/screenplay/preview"](
        handler, {"filename": "Waif.fdx", "content": SAMPLE_FDX})
    assert result["scene_count"] == 3
    assert result["added"] == ["11A", "12A"] and result["removed"] == ["99"]
    assert result["changed"] == ["11"]
    assert result["derived_numbers"] == ["11A"]
    assert result["cut_archive_allowed"] is True
    assert result["shots_refreshed"] == 2
    assert result["shots_in_removed_scenes"] == {"99": 1}
    assert result["shotlist_rows_refreshed"] == 1
    assert (project / "shots.csv").read_bytes() == before
    assert not (project / "screenplay").exists()


def test_screenplay_import_refreshes_board_and_becomes_canon(screenplay_project):
    handler, project, _ = screenplay_project
    result = shot_dash.Handler.POST_ROUTES["/api/screenplay/import"](
        handler, {"filename": "Waif.fdx", "content": SAMPLE_FDX})
    assert result["scene_count"] == 3
    assert result["shots"] == {"text": 2, "location": 1, "location_kept": 1}
    assert result["shotlist_rows"] == 1

    rows, _ = shot_dash.read_csv()
    by_file = {r["output_file"]: r for r in rows}
    assert by_file["a.png"]["fountain_text"].startswith("BEN wakes. Hungover.")
    assert by_file["a.png"]["location"] == "INT. MOTEL ROOM -- DAY"       # followed the draft
    assert by_file["b.png"]["location"] == "Motel Room (custom)"         # hand-edited: kept
    assert by_file["c.png"]["fountain_text"] == "old text"               # scene not in draft
    assert all(r["prompt"] == "keep me" for r in rows)
    # scene 99 was in the board's previous draft and isn't in this one: cut
    assert {r["output_file"]: r["status"] for r in rows} == {
        "a.png": "approved", "b.png": "approved", "c.png": "archived"}
    assert by_file["c.png"]["archived_by"] == "draft:" + shot_dash.load_screenplay()["draft"]
    assert result["cut_archived"] == 1 and result["cut_restored"] == 0
    excerpt = shot_dash.read_shotlist()[0]
    assert excerpt["Fountain Excerpt"].startswith("BEN wakes.")
    assert excerpt["Length(8ths)"] == "3"

    # the draft is stored byte-for-byte and is now the canon
    drafts = list((project / "screenplay" / "drafts").iterdir())
    assert len(drafts) == 1 and drafts[0].read_text() == SAMPLE_FDX
    assert [s["id"] for s in shot_dash.canon_scenes()] == ["11", "11A", "12A"]
    assert shot_dash.canon_scene_text("12a").startswith("BEN\nJack!")
    assert "EXT. MOTEL - NIGHT" in shot_dash.canon_sluglines()

    handler.path = "/api/screenplay"
    handler.do_GET()
    assert handler.payload["current"]["scene_count"] == 3
    assert handler.payload["current"]["source"] == "Waif.fdx"


def test_second_draft_keeps_history_and_follows_previous_slugline(screenplay_project):
    handler, project, _ = screenplay_project
    route = shot_dash.Handler.POST_ROUTES["/api/screenplay/import"]
    route(handler, {"filename": "Waif.fdx", "content": SAMPLE_FDX})
    rewrite = SAMPLE_FDX.replace("INT. MOTEL ROOM -- DAY", "INT. MOTEL ROOM -- NIGHT")
    result = route(handler, {"filename": "Waif v2.fdx", "content": rewrite})
    assert result["shots"]["location"] == 1
    rows, _ = shot_dash.read_csv()
    assert {r["output_file"]: r["location"] for r in rows}["a.png"] == "INT. MOTEL ROOM -- NIGHT"
    sp = shot_dash.load_screenplay()
    assert [h["source"] for h in sp["history"]] == ["Waif.fdx", "Waif v2.fdx"]
    assert len(list((project / "screenplay" / "drafts").iterdir())) == 2


def test_import_without_refresh_leaves_board_alone(screenplay_project):
    handler, project, _ = screenplay_project
    before = (project / "shots.csv").read_bytes()
    result = shot_dash.Handler.POST_ROUTES["/api/screenplay/import"](
        handler, {"filename": "Waif.fdx", "content": SAMPLE_FDX, "refresh": False})
    assert result["shots"] == {"text": 0, "location": 0, "location_kept": 0}
    assert (project / "shots.csv").read_bytes() == before


def test_autofill_uses_imported_screenplay(screenplay_project):
    handler, _, _ = screenplay_project
    shot_dash.Handler.POST_ROUTES["/api/screenplay/import"](
        handler, {"filename": "Waif.fdx", "content": SAMPLE_FDX})
    shot = {"scene_number": "12a", "verbatim_instructions": "Marie calls out in the car park"}
    shot_dash.autofill_shot(shot)
    assert shot["location"] == "EXT. MOTEL - NIGHT"
    assert shot["characters"] == "Marie"
    assert shot["fountain_text"].startswith("BEN\nJack!")


def test_screenplay_uploads_get_a_larger_body_limit(presentations_project):
    handler, _ = presentations_project
    handler.path = "/api/screenplay/import"
    handler.headers = {"Content-Length": str(5 * 1024 * 1024)}
    handler.rfile = io.BytesIO(b"{}")
    try:
        handler._read_body()
    except shot_dash.ApiError as e:
        assert e.status != 413
    handler.headers = {"Content-Length": str(11 * 1024 * 1024)}
    with pytest.raises(shot_dash.ApiError) as exc:
        handler._read_body()
    assert exc.value.status == 413


def _fake_setup_reply(payload):
    return {"model": "gpt-4o-test",
            "choices": [{"message": {"content": json.dumps(payload)}}]}


def test_suggest_setups_sends_scene_and_existing_and_parses(screenplay_project, monkeypatch):
    handler, _, _ = screenplay_project
    shot_dash.Handler.POST_ROUTES["/api/screenplay/import"](
        handler, {"filename": "Waif.fdx", "content": SAMPLE_FDX})
    sent = {}

    def fake_http(url, data=None, headers=None, timeout=None, method=None):
        sent["body"] = json.loads(data)
        return _fake_setup_reply({"reason": "Two beats.", "setups": [
            {"framing": "wide", "lens": "24mm", "characters": ["BEN (V.O.)", "NOBODY"],
             "beat": "waking", "instructions": "Ben wakes in a cheap motel bed."},
            {"framing": "insert", "lens": "85mm", "characters": [], "instructions": "  "},
            "junk"]})

    monkeypatch.setattr(shot_dash, "get_openai_key", lambda: "sk-test")
    monkeypatch.setattr(shot_dash, "_generic_http_json", fake_http)
    result = shot_dash.Handler.POST_ROUTES["/api/screenplay/setups"](handler, {"scene": "11"})
    brief = json.loads(sent["body"]["messages"][1]["content"])
    assert brief["scene"] == "11" and brief["characters"] == ["BEN"]
    assert brief["text"].startswith("BEN wakes.")
    assert brief["existing_storyboards"] == []  # the fixture's rows have no instructions
    assert sent["body"]["response_format"] == {"type": "json_object"}
    assert result["reason"] == "Two beats." and result["model"] == "gpt-4o-test"
    assert result["setups"] == [{"heroes": [], "framing": "wide", "lens": "24mm", "beat": "waking",
                                 "characters": ["BEN"],
                                 "instructions": "Ben wakes in a cheap motel bed."}]


def test_suggest_setups_bad_reply_and_unknown_scene(screenplay_project, monkeypatch):
    handler, _, _ = screenplay_project
    shot_dash.Handler.POST_ROUTES["/api/screenplay/import"](
        handler, {"filename": "Waif.fdx", "content": SAMPLE_FDX})
    monkeypatch.setattr(shot_dash, "get_openai_key", lambda: "sk-test")
    monkeypatch.setattr(shot_dash, "_generic_http_json",
                        lambda *a, **k: {"choices": [{"message": {"content": "not json"}}]})
    with pytest.raises(shot_dash.ApiError) as exc:
        shot_dash.Handler.POST_ROUTES["/api/screenplay/setups"](handler, {"scene": "11"})
    assert exc.value.status == 502
    with pytest.raises(shot_dash.ApiError) as exc:
        shot_dash.Handler.POST_ROUTES["/api/screenplay/setups"](handler, {"scene": "404"})
    assert exc.value.status == 404


def test_create_setups_adds_unrendered_rows_after_the_scene(screenplay_project, monkeypatch):
    handler, project, _ = screenplay_project
    shot_dash.Handler.POST_ROUTES["/api/screenplay/import"](
        handler, {"filename": "Waif.fdx", "content": SAMPLE_FDX})
    monkeypatch.setattr(shot_dash, "_generic_http_json",
                        lambda *a, **k: pytest.fail("creating setups must not call any API"))
    result = shot_dash.Handler.POST_ROUTES["/api/screenplay/setups/create"](handler, {
        "scene": "11", "setups": [
            {"instructions": "Wide: Ben wakes.", "lens": "24mm", "characters": ["BEN"]},
            {"instructions": "Insert: the empty bed.", "lens": "85mm", "characters": []}]})
    rows, _ = shot_dash.read_csv()
    order = [(r["scene_number"], r["shot_number"], r["output_file"]) for r in rows]
    assert [o[0] for o in order] == ["11", "11", "11", "11", "99"]
    new = [r for r in rows if r["output_file"] in result["created"]]
    assert len(new) == 2 and len(set(result["created"])) == 2
    assert [r["shot_number"] for r in new] == ["3", "4"]
    assert all(r["status"] == "pending" and r["location"] == "INT. MOTEL ROOM -- DAY"
               for r in new)
    assert new[0]["characters"] == "Ben" and new[0]["lens"] == "24mm"
    assert new[0]["fountain_text"].startswith("BEN wakes.")
    assert not list((project / "frames").glob("*"))


@pytest.mark.parametrize("data,message", [
    ({"scene": "11", "setups": []}, "at least one"),
    ({"scene": "11", "setups": [{"instructions": " "}]}, "needs instructions"),
    ({"scene": "11", "setups": [{"instructions": "x"}] * 9}, "At most"),
    ({"scene": "11", "setups": [{"instructions": "x"}], "status": "approved"}, "always pending"),
    ({"scene": "", "setups": [{"instructions": "x"}]}, "Pick a scene"),
])
def test_create_setups_validation(screenplay_project, data, message):
    handler, project, _ = screenplay_project
    shot_dash.Handler.POST_ROUTES["/api/screenplay/import"](
        handler, {"filename": "Waif.fdx", "content": SAMPLE_FDX})
    before = (project / "shots.csv").read_bytes()
    with pytest.raises(shot_dash.ApiError, match=message):
        shot_dash.Handler.POST_ROUTES["/api/screenplay/setups/create"](handler, data)
    assert (project / "shots.csv").read_bytes() == before


# ---- Fade In (.fadein) and PDF imports -----------------------------------
# Fixtures are built here from invented scenes, never from a real draft, so
# no screenplay text lives in this repository.

def _synthetic_scenes(count=4, start=1):
    fdx_parser = pytest.importorskip("fdx_parser")
    out = []
    for i in range(count):
        n = start + i
        out.append(fdx_parser.ParsedScene(
            scene_number=str(n), scene_number_source="script",
            # Fade In keeps its own casing; the import must tidy it up.
            slugline="int. sample room %d - day" % n,
            interior_exterior="INT", location="SAMPLE ROOM %d" % n, set_name="",
            time_of_day="DAY",
            body_lines=["Alex waits by the window.", "", "ALEX", "We should go."],
            characters=["ALEX"]))
    return out


def test_parse_fadein_upload_reads_the_project_file():
    fadein_builder = pytest.importorskip("fadein_builder")
    data = fadein_builder.build_fadein(_synthetic_scenes(),
                                       title_page={"Title": "Sample"})
    scenes = shot_dash.parse_screenplay_file("sample.fadein", data)
    assert [s["number"] for s in scenes] == ["1", "2", "3", "4"]
    assert [s["slugline"] for s in scenes] == [
        "INT. SAMPLE ROOM %d - DAY" % n for n in (1, 2, 3, 4)]
    assert (scenes[0]["ie"], scenes[0]["location"], scenes[0]["time"]) == \
        ("INT", "SAMPLE ROOM 1", "Day")
    assert "We should go." in scenes[0]["text"]


def test_parse_pdf_upload_reads_a_pdf_export(tmp_path):
    pytest.importorskip("reportlab")
    pdf_export = pytest.importorskip("pdf_export")
    path = tmp_path / "sample.pdf"
    pdf_export.write_pdf(str(path), _synthetic_scenes(), title="Sample")
    scenes = shot_dash.parse_screenplay_file("sample.pdf", path.read_bytes())
    assert [s["number"] for s in scenes] == ["1", "2", "3", "4"]
    assert [s["slugline"] for s in scenes] == [
        "INT. SAMPLE ROOM %d - DAY" % n for n in (1, 2, 3, 4)]


def test_binary_screenplay_upload_decodes_base64():
    fadein_builder = pytest.importorskip("fadein_builder")
    data = fadein_builder.build_fadein(_synthetic_scenes(2))
    name, content = shot_dash.Handler._screenplay_upload(
        {"filename": "sample.fadein", "content": base64.b64encode(data).decode(),
         "binary": True})
    assert name == "sample.fadein" and content == data
    assert len(shot_dash.parse_screenplay_file(name, content)) == 2

    # text formats keep the plain-text path
    name, content = shot_dash.Handler._screenplay_upload(
        {"filename": "a.fountain", "content": "INT. ROOM - DAY\n\nAlex waits.\n"})
    assert isinstance(content, str)


@pytest.mark.parametrize("data,message", [
    ({"filename": "x.pdf", "content": "not base64!!", "binary": True},
     "Could not read the uploaded file"),
    ({"filename": "x.pdf", "content": "", "binary": True}, "The file is empty"),
    ({"filename": "x.fdx", "content": "   "}, "The file is empty"),
    ({"filename": "", "content": "x"}, "Missing filename"),
])
def test_screenplay_upload_rejects_bad_payloads(data, message):
    with pytest.raises(shot_dash.ApiError, match=message):
        shot_dash.Handler._screenplay_upload(data)


def test_bad_pdf_is_a_400_when_the_toolkit_is_installed():
    shot_dash.ensure_toolkit_path()
    pytest.importorskip("script_cli")
    with pytest.raises(shot_dash.ApiError, match="Could not read x.pdf") as exc:
        shot_dash.parse_screenplay_file("x.pdf", "whatever")
    assert exc.value.status == 400


def test_ensure_toolkit_path_appends_without_shadowing(tmp_path, monkeypatch):
    """Extra library paths are appended, so app/venv packages still win, and
    a path is never added twice."""
    import sys
    extra = tmp_path / "site-packages"
    extra.mkdir()
    monkeypatch.setenv("SHOTDASH_LIB_PATH", str(extra))
    marker = "/stdlib-marker"  # stands in for a path that must stay ahead of ours
    monkeypatch.setattr(sys, "path", list(sys.path) + [marker])
    shot_dash.ensure_toolkit_path()
    shot_dash.ensure_toolkit_path()
    assert sys.path.count(str(extra)) == 1
    assert sys.path.index(str(extra)) > sys.path.index(marker)


def test_screenplay_import_route_accepts_a_fadein_upload(screenplay_project):
    fadein_builder = pytest.importorskip("fadein_builder")
    handler, project, _ = screenplay_project
    # scene 11 is the one the fixture board has rows for
    data = fadein_builder.build_fadein(_synthetic_scenes(2, start=11))
    result = shot_dash.Handler.POST_ROUTES["/api/screenplay/import"](
        handler, {"filename": "sample.fadein",
                  "content": base64.b64encode(data).decode(), "binary": True})
    assert result["scene_count"] == 2
    assert result["shots"] == {"text": 2, "location": 1, "location_kept": 1}
    rows, _ = shot_dash.read_csv()
    by_file = {r["output_file"]: r for r in rows}
    assert by_file["a.png"]["fountain_text"].startswith("Alex waits by the window.")
    assert by_file["a.png"]["location"] == "INT. SAMPLE ROOM 11 - DAY"  # followed the draft
    assert by_file["b.png"]["location"] == "Motel Room (custom)"  # hand-edited: kept
    assert by_file["c.png"]["fountain_text"] == "old text"        # scene not in draft
    # the raw upload is archived with its own extension, byte-for-byte
    drafts = list((project / "screenplay" / "drafts").glob("*.fadein"))
    assert len(drafts) == 1 and drafts[0].read_bytes() == data



def _board(rows_spec):
    rows = []
    for spec in rows_spec:
        row = {c: "" for c in shot_dash.CSV_COLUMNS}
        row.update(spec)
        rows.append(row)
    return rows


def test_normalize_board_fixes_duplicates_numbers_and_order(presentations_project, tmp_path):
    from PIL import Image
    frames = tmp_path / "first" / "frames"
    Image.new("RGB", (8, 8), "red").save(frames / "dup.png")
    rows = _board([
        {"scene_number": "11", "shot_number": "2", "output_file": "b.png"},
        {"scene_number": "2", "shot_number": "1", "output_file": "dup.png"},
        {"scene_number": "11", "shot_number": "1", "output_file": "dup.png"},
        {"scene_number": "", "shot_number": "1", "output_file": "x.png"},
    ])
    report = shot_dash.normalize_board(rows)
    assert report["duplicates"] == [("dup.png", "dup_dup2.png")]
    assert (frames / "dup.png").exists() and (frames / "dup_dup2.png").exists()
    assert [r["output_file"] for r in rows] == ["b.png", "dup.png", "dup_dup2.png", "x.png"]
    # scene_order follows the old per-scene numbers; shot numbers become
    # unique, assigned once in board order (scene 2, scene 11, no scene)
    assert [r["scene_order"] for r in rows] == ["2", "1", "1", "1"]
    assert [r["shot_number"] for r in rows] == ["3", "1", "2", "4"]
    again = shot_dash.normalize_board(rows)
    assert again == {"duplicates": [], "renumbered": 0, "ordered": 0, "statuses": 0}


def test_unique_numbers_are_never_renumbered(presentations_project):
    rows = _board([{"scene_number": "5", "shot_number": "40", "output_file": "a.png"},
                   {"scene_number": "1", "shot_number": "7", "output_file": "b.png"}])
    shot_dash.normalize_board(rows)
    assert [r["shot_number"] for r in rows] == ["40", "7"]
    assert shot_dash.next_shot_number(rows) == 41


def test_ensure_board_invariants_keeps_the_original_csv(screenplay_project):
    handler, project, _ = screenplay_project   # rows: 11/1, 11/2, 99/1
    original = (project / "shots.csv").read_bytes()
    report = shot_dash.ensure_board_invariants()
    assert report["renumbered"] > 0
    kept = list(project.glob("shots.before-board-fix-*.csv"))
    assert len(kept) == 1 and kept[0].read_bytes() == original
    rows, _ = shot_dash.read_csv()
    assert sorted(int(r["shot_number"]) for r in rows) == [1, 2, 3]
    assert shot_dash.ensure_board_invariants()["renumbered"] == 0
    assert len(list(project.glob("shots.before-board-fix-*.csv"))) == 1


def test_reorder_scene_only_moves_positions_within_a_scene(screenplay_project):
    handler, project, _ = screenplay_project
    shot_dash.ensure_board_invariants()
    route = shot_dash.Handler.POST_ROUTES["/api/reorder_scene"]
    before = {r["output_file"]: r["shot_number"] for r in shot_dash.read_csv()[0]}
    route(handler, {"order": ["b.png", "a.png"]})
    rows, _ = shot_dash.read_csv()
    by = {r["output_file"]: r for r in rows}
    assert (by["b.png"]["scene_order"], by["a.png"]["scene_order"]) == ("1", "2")
    assert {r["output_file"]: r["shot_number"] for r in rows} == before   # IDs untouched
    route(handler, {"order": ["a.png", "b.png"]})                          # undo
    by = {r["output_file"]: r for r in shot_dash.read_csv()[0]}
    assert (by["a.png"]["scene_order"], by["b.png"]["scene_order"]) == ("1", "2")
    with pytest.raises(shot_dash.ApiError, match="within one scene"):
        route(handler, {"order": ["a.png", "c.png"]})


def test_new_and_duplicated_rows_get_new_ids_and_sit_after_their_neighbour(screenplay_project):
    handler, project, _ = screenplay_project
    shot_dash.ensure_board_invariants()
    shot_dash.Handler.api_create(handler, {"scene_number": "11", "verbatim_instructions": "x",
                                           "output_file": "n.png", "after_file": "a.png"})
    shot_dash.Handler.api_duplicate(handler, {"output_file": "b.png"})
    rows, _ = shot_dash.read_csv()
    by = {r["output_file"]: r for r in rows}
    assert by["n.png"]["shot_number"] == "4" and by["b_copy.png"]["shot_number"] == "5"
    order = sorted(shot_dash.scene_rows(rows, "11"), key=lambda r: int(r["scene_order"]))
    assert [r["output_file"] for r in order] == ["a.png", "n.png", "b.png", "b_copy.png"]


def test_update_guards_shot_ids_and_moves_scene_changes_to_the_end(screenplay_project):
    handler, project, _ = screenplay_project
    shot_dash.ensure_board_invariants()
    with pytest.raises(shot_dash.ApiError) as exc:
        shot_dash.Handler.api_update(handler, {"output_file": "a.png", "field": "shot_number", "value": "2"})
    assert exc.value.status == 409
    shot_dash.Handler.api_update(handler, {"output_file": "c.png", "field": "scene_number", "value": "11"})
    by = {r["output_file"]: r for r in shot_dash.read_csv()[0]}
    assert by["c.png"]["scene_order"] == "3"


def test_swap_version_refuses_another_rows_file(screenplay_project, tmp_path):
    from PIL import Image
    handler, project, _ = screenplay_project
    Image.new("RGB", (8, 8)).save(project / "frames" / "b.png")
    rows, fieldnames = shot_dash.read_csv()
    rows[0]["version_history"] = json.dumps(["b.png"])
    shot_dash.write_csv(rows, fieldnames)
    with pytest.raises(shot_dash.ApiError) as exc:
        shot_dash.Handler.api_swap_version(handler, {"output_file": "a.png", "swap_file": "b.png"})
    assert exc.value.status == 409


def test_write_csv_never_persists_duplicate_files(screenplay_project):
    rows, fieldnames = shot_dash.read_csv()
    rows[1]["output_file"] = rows[0]["output_file"]
    shot_dash.write_csv(rows, fieldnames)
    names = [r["output_file"] for r in shot_dash.read_csv()[0]]
    assert len(names) == len(set(names))


def test_retired_statuses_migrate_and_are_refused(screenplay_project):
    from PIL import Image
    handler, project, _ = screenplay_project
    Image.new("RGB", (8, 8)).save(project / "frames" / "a.png")
    rows, fieldnames = shot_dash.read_csv()
    rows[0]["status"], rows[1]["status"], rows[2]["status"] = "approved", "selected", "curated"
    shot_dash.write_csv(rows, fieldnames)
    report = shot_dash.ensure_board_invariants()
    assert report["statuses"] == 3
    by = {r["output_file"]: r["status"] for r in shot_dash.read_csv()[0]}
    assert by == {"a.png": "generated", "b.png": "pending", "c.png": "pending"}
    with pytest.raises(shot_dash.ApiError, match="Status must be one of"):
        shot_dash.Handler.api_update(handler, {"output_file": "a.png", "field": "status", "value": "approved"})


HEROES = [
    {"id": "hero_1", "type": "character_variant", "name": "Ben — Motel / Divorce",
     "description": "VARIANT — MOTEL / DIVORCE (Sc. 11–21): unshaven."},
    {"id": "hero_2", "type": "character_variant", "name": "Ben — Cabin / Mechanic",
     "description": "VARIANT — CABIN (Sc. 26–124): flannel."},
    {"id": "hero_3", "type": "character", "name": "Marie — Domestic",
     "description": "VARIANT — DOMESTIC (Sc. 5, 8, 42): cardigan."},
    {"id": "hero_4", "type": "character", "name": "The Waif", "description": "Pale girl."},
    {"id": "hero_5", "type": "location", "name": "The Motel — Exterior / Catwalk",
     "description": "Two-storey motel."},
    {"id": "hero_6", "type": "prop", "name": "The Revolver", "description": "Heptagonal."},
    {"id": "hero_7", "type": "character", "name": "Ben (base)", "description": "x", "archived": True},
]


def test_hero_defaults_follow_variant_scene_lists():
    assert shot_dash.hero_scene_ranges(HEROES[2]) == [(5, 5), (8, 8), (42, 42)]
    pick = lambda c, sc: (shot_dash.default_hero_for(c, sc, HEROES) or {}).get("id")
    assert pick("BEN", "12A") == "hero_1"
    assert pick("BEN (V.O.)", "30") == "hero_2"
    assert pick("BEN", "500") is None        # two variants, neither covers it
    assert pick("WAIF", "3") == "hero_4" and pick("THE WAIF", "3") == "hero_4"
    assert pick("MARIE", "8") == "hero_3"


def test_scene_hero_options_offer_variants_and_relevant_assets():
    scene = {"number": "11", "slugline": "EXT. MOTEL - NIGHT", "characters": ["BEN"],
             "text": "Ben checks the revolver."}
    opts = {o["id"]: o for o in shot_dash.scene_hero_options(scene, HEROES)}
    assert set(opts) == {"hero_1", "hero_2", "hero_5", "hero_6"}
    assert opts["hero_1"]["default"] and not opts["hero_2"]["default"]
    assert opts["hero_1"]["role"] == "character: BEN" and opts["hero_6"]["role"] == "prop"


def test_parsed_setups_always_carry_a_look_for_visible_characters():
    scene = {"number": "11", "slugline": "EXT. MOTEL", "characters": ["BEN", "MARIE"], "text": ""}
    opts = shot_dash.scene_hero_options(scene, HEROES)
    resp = _fake_setup_reply({"setups": [
        {"instructions": "Ben alone.", "characters": ["BEN"], "heroes": ["hero_6", "bogus"]},
        {"instructions": "Ben, cabin look.", "characters": ["BEN"], "heroes": ["hero_2"]}]})
    setups = shot_dash.parse_setup_response(resp, scene, opts)["setups"]
    assert [h["id"] for h in setups[0]["heroes"]] == ["hero_1"]   # unknown ids dropped, default added
    assert [h["id"] for h in setups[1]["heroes"]] == ["hero_2"]   # the model's variant choice kept


def test_setup_request_includes_neighbours_and_project_look():
    scene = {"number": "11", "slugline": "INT. A", "characters": [], "text": "now"}
    body = shot_dash.build_setup_request(
        scene, [], heroes=[{"id": "hero_1"}],
        neighbours=({"number": "10", "slugline": "INT. B", "text": "before " * 900}, None),
        project={"aspect_ratio": "1.85:1", "look": "Warm 16mm."})
    brief = json.loads(body["messages"][1]["content"])
    assert brief["previous_scene"]["scene"] == "10" and brief["next_scene"] is None
    assert len(brief["previous_scene"]["text"]) == shot_dash.SETUP_NEIGHBOUR_CHARS
    assert brief["project"] == {"aspect_ratio": "1.85:1", "look": "Warm 16mm."}
    assert brief["hero_assets"] == [{"id": "hero_1"}]


def test_created_setups_tag_their_heroes(screenplay_project, monkeypatch):
    handler, project, _ = screenplay_project
    shot_dash.Handler.POST_ROUTES["/api/screenplay/import"](
        handler, {"filename": "Waif.fdx", "content": SAMPLE_FDX})
    monkeypatch.setattr(shot_dash, "load_heroes", lambda: HEROES)
    result = shot_dash.Handler.POST_ROUTES["/api/screenplay/setups/create"](handler, {
        "scene": "11", "setups": [{"instructions": "Wide.", "characters": ["BEN"],
                                   "heroes": [{"id": "hero_1"}, "hero_6", "hero_7", "nope"]}]})
    row = next(r for r in shot_dash.read_csv()[0] if r["output_file"] == result["created"][0])
    assert row["hero_tags"] == "Ben — Motel / Divorce, The Revolver"   # archived/unknown ignored
    assert "Keep this element exactly consistent — VARIANT — MOTEL / DIVORCE (Sc. 11–21): unshaven. " in row["curated_description"]
    assert ".." not in row["curated_description"]


def test_style_suffix_keeps_the_original_house_style_by_default(presentations_project):
    assert shot_dash.style_suffix() == (
        "Desaturated palette, cool shadows. Photorealistic cinematic still from an indie "
        "horror film. Scope 2.39:1. No text, no watermark, no logos.")
    assert shot_dash.style_suffix("16:9").endswith("Aspect ratio 16:9. No text, no watermark, no logos.")


@pytest.mark.parametrize("field,value,ok", [
    ("look", "Warm 16mm grain, golden hour.", True),
    ("aspect_ratio", "1.85:1", True),
    ("aspect_ratio", "wide", False),
    ("look", "x" * 601, False),
])
def test_project_look_settings(presentations_project, field, value, ok):
    handler, _ = presentations_project
    if ok:
        shot_dash.Handler.api_project_update(handler, {"field": field, "value": value})
        assert handler.payload["settings"][field] == value
    else:
        with pytest.raises(shot_dash.ApiError):
            shot_dash.Handler.api_project_update(handler, {"field": field, "value": value})


def test_action_only_characters_are_detected():
    text = ("INT. A - DAY #1#\n\nBEN\nHi.\n\nMARIE\nHi.\n\n"
            "EXT. B - DAY #2#\n\nBen walks alone. Marie's car is gone. A MAN waves.\n\n"
            "MAN\nHey.\n")
    scenes = shot_dash.parse_screenplay_file("x.fountain", text)
    assert scenes[0]["characters"] == ["BEN", "MARIE"]
    assert scenes[1]["characters"] == ["MAN", "BEN"]   # Marie's is possessive, MAN stays a cue only


def test_hero_options_include_characters_named_in_action():
    scene = {"number": "11", "slugline": "INT. MOTEL", "characters": [],
             "text": "Ben wakes. The Waif watches."}
    opts = {o["id"]: o for o in shot_dash.scene_hero_options(scene, HEROES)}
    assert {"hero_1", "hero_2", "hero_4"} <= set(opts)
    assert opts["hero_1"]["default"] and opts["hero_4"]["default"]


def test_loading_a_project_never_rewrites_its_board(screenplay_project):
    """Scripts call load_project() to inspect a project; only the server's
    startup and project switch may migrate the board."""
    handler, project, _ = screenplay_project
    rows, fieldnames = shot_dash.read_csv()
    rows[1]["output_file"] = rows[0]["output_file"]      # a duplicate, unsaved by write_csv
    shot_dash._write_csv_file(shot_dash.csv_path(), rows, fieldnames)
    before = (project / "shots.csv").read_bytes()
    shot_dash.load_project("first")
    assert (project / "shots.csv").read_bytes() == before
    assert not list(project.glob("shots.before-board-fix-*.csv"))
    shot_dash.Handler.api_project_switch(handler, {"name": "first"})
    names = [r["output_file"] for r in shot_dash.read_csv()[0]]
    assert len(names) == len(set(names))
    assert len(list(project.glob("shots.before-board-fix-*.csv"))) == 1


def test_toolkit_formats_keep_unnumbered_scenes_unnumbered(monkeypatch):
    """A .fadein/.pdf goes through the toolkit, which numbers unnumbered
    scenes itself; those must not come back as script numbers."""
    import sys
    import types
    shot_dash.ensure_toolkit_path()
    pytest.importorskip("fdx_builder")

    class Parsed:
        def __init__(self, number, source, slug):
            self.scene_number, self.scene_number_source, self.slugline = number, source, slug
            self.page_eighths, self.paragraphs, self.body_lines = 1, [], ["Action."]

    fake = types.ModuleType("script_cli")
    fake.parse_any = lambda path: [Parsed("12A", "script", "int. a - day"),
                                   Parsed("2", "auto", "ext. b - night")]
    monkeypatch.setitem(sys.modules, "script_cli", fake)
    scenes = shot_dash.parse_screenplay_file("draft.fadein", b"ignored")
    assert [(s["number"], s["number_source"]) for s in scenes] == [
        ("12A", "script"), ("12B", "derived")]                     # printed as Fade In does
    fake.parse_any = lambda path: [Parsed("1", "auto", "int. a - day"),
                                   Parsed("2", "auto", "ext. b - night")]
    scenes = shot_dash.parse_screenplay_file("draft.fadein", b"ignored")
    assert [(s["number"], s["number_source"]) for s in scenes] == [("1", "auto"), ("2", "auto")]


def test_cut_scenes_archive_and_come_back(screenplay_project, monkeypatch):
    handler, project, old = screenplay_project
    real_scene_map = shot_dash.current_scene_map
    monkeypatch.setattr(shot_dash, "current_scene_map", lambda: old)   # 11 and 99 in the old draft
    route = shot_dash.Handler.POST_ROUTES["/api/screenplay/import"]
    preview = shot_dash.Handler.POST_ROUTES["/api/screenplay/preview"](
        handler, {"filename": "Waif.fdx", "content": SAMPLE_FDX})
    assert preview["cut_archive_allowed"] is True
    assert preview["cut_storyboards"] == {"99": 1} and preview["restored_storyboards"] == {}
    assert route(handler, {"filename": "Waif.fdx", "content": SAMPLE_FDX})["cut_archived"] == 1
    status = lambda: {r["output_file"]: r["status"] for r in shot_dash.read_csv()[0]}
    assert status()["c.png"] == "archived"
    # a later draft brings scene 99 back: its storyboard returns
    back = SAMPLE_FDX.replace('Number="12A"', 'Number="99"')
    monkeypatch.setattr(shot_dash, "current_scene_map", real_scene_map)
    p2 = shot_dash.Handler.POST_ROUTES["/api/screenplay/preview"](
        handler, {"filename": "Waif v2.fdx", "content": back})
    assert p2["restored_storyboards"] == {"99": 1}
    r2 = route(handler, {"filename": "Waif v2.fdx", "content": back})
    assert r2["cut_restored"] == 1
    row = next(r for r in shot_dash.read_csv()[0] if r["output_file"] == "c.png")
    assert row["status"] == "pending" and row["archived_by"] == ""


def test_hand_archived_storyboards_are_never_restored_by_a_draft(screenplay_project, monkeypatch):
    handler, project, old = screenplay_project
    shot_dash.Handler.api_archive(handler, {"output_file": "c.png"})
    route = shot_dash.Handler.POST_ROUTES["/api/screenplay/import"]
    back = SAMPLE_FDX.replace('Number="12A"', 'Number="99"')
    assert route(handler, {"filename": "Waif.fdx", "content": back})["cut_restored"] == 0
    assert next(r for r in shot_dash.read_csv()[0] if r["output_file"] == "c.png")["status"] == "archived"


def test_unnumbered_drafts_never_archive(screenplay_project, monkeypatch):
    handler, project, old = screenplay_project
    monkeypatch.setattr(shot_dash, "current_scene_map", lambda: old)
    unnumbered = "INT. A - DAY\n\nOne.\n\nEXT. B - NIGHT\n\nTwo.\n"
    p = shot_dash.Handler.POST_ROUTES["/api/screenplay/preview"](
        handler, {"filename": "x.fountain", "content": unnumbered})
    assert p["cut_archive_allowed"] is False
    r = shot_dash.Handler.POST_ROUTES["/api/screenplay/import"](
        handler, {"filename": "x.fountain", "content": unnumbered})
    assert r["cut_archived"] == 0 and "without script numbers" in r["cut_archive_skipped"]
    assert "archived" not in {x["status"] for x in shot_dash.read_csv()[0]}


def test_archive_cut_can_be_turned_off(screenplay_project, monkeypatch):
    handler, project, old = screenplay_project
    monkeypatch.setattr(shot_dash, "current_scene_map", lambda: old)
    r = shot_dash.Handler.POST_ROUTES["/api/screenplay/import"](
        handler, {"filename": "Waif.fdx", "content": SAMPLE_FDX, "archive_cut": False})
    assert r["cut_archived"] == 0
    assert "archived" not in {x["status"] for x in shot_dash.read_csv()[0]}


@pytest.mark.parametrize("numbers,expected", [
    (["12", "", "", "13"], ["12", "12A", "12B", "13"]),
    (["12", "12A", "", "13"], ["12", "12A", "12B", "13"]),
    (["12", "", "12A", "13"], ["12", "12B", "12A", "13"]),   # never reuse a locked number
    (["", "", "1", "2"], ["A1", "B1", "1", "2"]),
    (["12Z", "", "13"], ["12Z", "12AA", "13"]),
    # a free whole number comes first, as Fade In prints it (The Waif 74 -> 75)
    (["74", "", "76"], ["74", "75", "76"]),
    (["210", "", "", "", "213"], ["210", "211", "212", "212A", "213"]),
    (["272", "", "275", "", ""], ["272", "273", "275", "276", "277"]),
    (["74", "", "76", "75A"], ["74", "74A", "76", "75A"]),  # 75 taken by 75A
    (["", ""], ["1", "2"]),                                   # unnumbered script: 1..N
])
def test_added_headings_are_numbered_as_printed(numbers, expected):
    scenes = [{"number": n or str(i + 1), "number_source": "script" if n else "auto"}
              for i, n in enumerate(numbers)]
    assert [s["number"] for s in shot_dash.number_added_headings(scenes)] == expected

# ==== Selectable shotlist export (POST /api/shotlist_export) ================

@pytest.fixture
def shotlist_export_project(presentations_project, tmp_path):
    """Shots + shotlist + a frames dir for the selectable-export endpoint.

    Resolution matrix: Order 1 exact Setup join, 2 blank Setup -> Scene
    fallback, 3 exact, 4 Setup resolves but the file is absent on disk,
    5 nothing resolves. scene_number 9 has no shot.
    """
    handler, _ = presentations_project
    shots = []
    for sc, sn, of in [("1", "1", "shot_a.png"),
                       ("1", "2", "shot_b.png"),
                       ("2", "1", "shot_c.png"),
                       ("3", "1", "shot_d.png")]:
        row = {c: "" for c in shot_dash.CSV_COLUMNS}
        row.update(scene_number=sc, shot_number=sn, output_file=of,
                   status="approved")
        shots.append(row)
    shot_dash.write_csv(shots, shot_dash.CSV_COLUMNS)

    sl = []
    for order, scene, setup in [("1", "1", "shot_a.png"),
                                ("2", "1", ""),
                                ("3", "2", "shot_c.png"),
                                ("4", "3", "shot_d.png"),
                                ("5", "9", "shot_missing.png")]:
        row = {c: "" for c in shot_dash.SHOTLIST_COLUMNS}
        row.update({"Order": order, "Scene": scene, "Setup": setup,
                    "Description": "row " + order})
        sl.append(row)
    shot_dash.write_shotlist(sl)

    frames = tmp_path / "first" / "frames"
    frames.mkdir(parents=True, exist_ok=True)
    for fn in ("shot_a.png", "shot_b.png", "shot_c.png"):
        (frames / fn).write_bytes(b"\x89PNG\r\n\x1a\n" + fn.encode())

    handler.downloads = []

    def _download(body, content_type, filename, extra_headers=None):
        handler.downloads.append({"body": body, "content_type": content_type,
                                  "filename": filename,
                                  "headers": dict(extra_headers or {})})

    handler._download = _download
    return handler


def _sl_export(handler, **data):
    return shot_dash.Handler.POST_ROUTES["/api/shotlist_export"](handler, data)


def _sl_rows(body):
    return list(csv.DictReader(io.StringIO(body.decode("utf-8"))))


def _sl_header(body):
    return next(csv.reader(io.StringIO(body.decode("utf-8"))))


def test_shotlist_export_route_registered():
    route = shot_dash.Handler.POST_ROUTES["/api/shotlist_export"]
    assert route is shot_dash.Handler.api_shotlist_export


def test_shotlist_export_explicit_orders_are_exactly_those_rows(shotlist_export_project):
    h = shotlist_export_project
    _sl_export(h, orders=["3", "1"], format="csv")
    d = h.downloads[-1]
    assert d["content_type"] == "text/csv"
    assert d["filename"].startswith("first_shotlist_selected_")
    assert d["filename"].endswith(".csv")
    # rows come out in shotlist (Order) order, not in the order asked for
    assert [r["Order"] for r in _sl_rows(d["body"])] == ["1", "3"]


def test_shotlist_export_empty_and_missing_orders_export_all(shotlist_export_project):
    h = shotlist_export_project
    _sl_export(h, orders=[], format="csv")
    assert [r["Order"] for r in _sl_rows(h.downloads[-1]["body"])] == \
        ["1", "2", "3", "4", "5"]
    _sl_export(h, format="csv")            # key omitted entirely
    assert [r["Order"] for r in _sl_rows(h.downloads[-1]["body"])] == \
        ["1", "2", "3", "4", "5"]


def test_shotlist_export_unknown_orders_are_ignored(shotlist_export_project):
    h = shotlist_export_project
    _sl_export(h, orders=["2", "999"], format="csv")
    assert [r["Order"] for r in _sl_rows(h.downloads[-1]["body"])] == ["2"]
    # none of the given orders exist -> fall back to the whole shotlist
    _sl_export(h, orders=["777"], format="csv")
    assert [r["Order"] for r in _sl_rows(h.downloads[-1]["body"])] == \
        ["1", "2", "3", "4", "5"]


def test_shotlist_export_csv_appends_still_and_thumb_as_last_columns(shotlist_export_project):
    h = shotlist_export_project
    _sl_export(h, orders=[], format="csv")
    header = _sl_header(h.downloads[-1]["body"])
    assert header[:len(shot_dash.SHOTLIST_COLUMNS)] == shot_dash.SHOTLIST_COLUMNS
    assert header[len(shot_dash.SHOTLIST_COLUMNS):] == ["Still", "Thumb"]


def test_shotlist_export_still_resolution_matrix(shotlist_export_project):
    h = shotlist_export_project
    _sl_export(h, orders=[], format="csv")
    by_order = {r["Order"]: r for r in _sl_rows(h.downloads[-1]["body"])}
    # exact Setup == output_file join
    assert by_order["1"]["Still"] == "shot_a.png"
    assert by_order["1"]["Thumb"] == "/api/thumb/frame/shot_a.png"
    # blank Setup -> first shot of the row's Scene
    assert by_order["2"]["Still"] == "shot_a.png"
    # another exact join
    assert by_order["3"]["Still"] == "shot_c.png"
    # Setup resolves against the shots CSV even though no file exists on disk
    assert by_order["4"]["Still"] == "shot_d.png"


def test_shotlist_export_unmatched_row_still_exports_blank(shotlist_export_project):
    h = shotlist_export_project
    _sl_export(h, orders=["5"], format="csv")   # Setup matches no shot
    rows = _sl_rows(h.downloads[-1]["body"])
    assert [r["Order"] for r in rows] == ["5"]
    assert rows[0]["Still"] == "" and rows[0]["Thumb"] == ""


def test_shotlist_export_zip_contains_csv_and_deduped_stills(shotlist_export_project):
    h = shotlist_export_project
    _sl_export(h, orders=["1", "2", "3"], format="zip")
    d = h.downloads[-1]
    assert d["content_type"] == "application/zip"
    assert d["filename"].startswith("first_shotlist_selected_")
    assert d["filename"].endswith(".zip")
    with zipfile.ZipFile(io.BytesIO(d["body"])) as zf:
        names = zf.namelist()
        csv_inside = zf.read("shotlist.csv")
        assert "shotlist.csv" in names
        assert "stills/shot_a.png" in names
        assert "stills/shot_c.png" in names
        assert "stills/shot_b.png" not in names          # never referenced
        assert names.count("stills/shot_a.png") == 1     # rows 1+2 share it
    # the embedded CSV is byte-identical to the plain csv export of those rows
    _sl_export(h, orders=["1", "2", "3"], format="csv")
    assert csv_inside == h.downloads[-1]["body"]
    assert d["headers"]["X-Stills-Included"] == "2"
    assert d["headers"]["X-Stills-Skipped"] == "0"


def test_shotlist_export_zip_skips_missing_files_and_counts_them(shotlist_export_project):
    h = shotlist_export_project
    _sl_export(h, format="zip")   # all rows; shot_d.png has no file on disk
    d = h.downloads[-1]
    with zipfile.ZipFile(io.BytesIO(d["body"])) as zf:
        names = zf.namelist()
    assert "stills/shot_a.png" in names and "stills/shot_c.png" in names
    assert not any(n.startswith("stills/shot_d") for n in names)
    assert d["headers"]["X-Stills-Included"] == "2"
    assert d["headers"]["X-Stills-Skipped"] == "1"


def test_shotlist_export_validates_format_and_orders(shotlist_export_project):
    h = shotlist_export_project
    with pytest.raises(shot_dash.ApiError, match="format must be"):
        _sl_export(h, orders=["1"], format="xml")
    with pytest.raises(shot_dash.ApiError, match="orders must be a list"):
        _sl_export(h, orders="1", format="csv")


def test_shotlist_row_still_rel_helper():
    shots = [{"scene_number": "1", "output_file": "a.png"},
             {"scene_number": "1", "output_file": "b.png"}]
    assert shot_dash.shotlist_row_still_rel(
        {"Setup": " b.png ", "Scene": "9"}, shots) == "b.png"       # Setup wins
    assert shot_dash.shotlist_row_still_rel(
        {"Setup": "", "Scene": "1"}, shots) == "a.png"              # scene fallback
    assert shot_dash.shotlist_row_still_rel(
        {"Setup": "nope.png", "Scene": "9"}, shots) == ""


def test_cli_help_exits_zero_without_filesystem_side_effects(tmp_path):
    """shot_dash.py --help must exit 0 before scaffolding/migrations or binding ports."""
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    work = tmp_path / "repo"
    work.mkdir()
    shutil.copy2(Path(shot_dash.__file__), work / "shot_dash.py")
    (work / "storyboard_shots.csv").write_text(
        "shot_number,scene_number,status,prompt\n1,1,pending,Wide establishing shot\n",
        encoding="utf-8",
    )
    csv_before = (work / "storyboard_shots.csv").read_bytes()

    proc = subprocess.run(
        [sys.executable, str(work / "shot_dash.py"), "--help"],
        cwd=str(work),
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--port" in proc.stdout
    assert "--no-browser" in proc.stdout
    assert not (work / "projects").exists()
    assert not (work / ".csv_backups").exists()
    assert not (work / "backups").exists()
    assert (work / "storyboard_shots.csv").read_bytes() == csv_before
