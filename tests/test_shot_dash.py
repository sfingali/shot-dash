"""Pytest suite for the Shot Dash backend (shot_dash.py).

These tests import shot_dash as a module only.  The server is only started
from ``if __name__ == "__main__"``, so importing the module never binds a
socket.
"""

import csv
import json
import threading
import time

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
