"""Pytest suite for the Shot Dash backend (shot_dash.py).

These tests import shot_dash as a module only.  The server is only started
from ``if __name__ == "__main__"``, so importing the module never binds a
socket.
"""

import csv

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
