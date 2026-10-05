"""Tests for shotdash_mcp.py against a real Shot Dash server.

A ThreadingHTTPServer runs shot_dash.Handler on a temporary project, and the
MCP tools are called through their real HTTP client, so the tests cover the
same path an agent uses. One test also drives the stdio JSON-RPC loop.
"""

import io
import json
import os
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer

import pytest

import shot_dash
import shotdash_mcp as mcp

FDX = """<?xml version="1.0" encoding="UTF-8"?>
<FinalDraft DocumentType="Script" Version="5"><Content>
<Paragraph Type="Scene Heading" Number="11"><Text>INT. MOTEL ROOM - DAY</Text></Paragraph>
<Paragraph Type="Action"><Text>BEN wakes, alone.</Text></Paragraph>
<Paragraph Type="Scene Heading" Number="12"><Text>INT. BATHROOM - DAY</Text></Paragraph>
<Paragraph Type="Action"><Text>Ben shaves.</Text></Paragraph>
<Paragraph Type="Scene Heading" Number="13"><Text>EXT. MOTEL - DAY</Text></Paragraph>
<Paragraph Type="Action"><Text>An empty car park.</Text></Paragraph>
</Content></FinalDraft>
"""


@pytest.fixture
def live(tmp_path, monkeypatch):
    sd = shot_dash
    monkeypatch.setattr(sd, "PROJECTS_DIR", str(tmp_path))
    monkeypatch.setattr(sd, "ACTIVE_PATH", str(tmp_path / "active.json"))
    for key in ("PROJECT", "CSV_PATH", "FRAMES_DIR", "REFS_DIR", "SHOTLIST_PATH", "CANON_DIR"):
        monkeypatch.setattr(sd, key, getattr(sd, key))
    monkeypatch.setattr(sd._TLS, "ctx", None, raising=False)
    sd.save_settings(sd.default_settings("first"))
    sd.load_project("first")
    rows = []
    for sc, sn, order, of, status in [("11", "1", "1", "a.png", "generated"),
                                      ("11", "2", "2", "b.png", "pending"),
                                      ("12", "3", "1", "c.png", "pending"),
                                      ("", "4", "1", "x.png", "pending")]:
        row = {c: "" for c in sd.CSV_COLUMNS}
        row.update(scene_number=sc, shot_number=sn, scene_order=order, output_file=of,
                   status=status, verbatim_instructions="Shot " + of)
        rows.append(row)
    sd.write_csv(rows, sd.CSV_COLUMNS)
    (tmp_path / "first" / "frames" / "a.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    script = tmp_path / "draft.fdx"
    script.write_text(FDX)
    server = ThreadingHTTPServer(("127.0.0.1", 0), sd.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "http://127.0.0.1:%d" % server.server_address[1]
    try:
        yield mcp.ShotDash(mcp.Client(url), max_generate=3), tmp_path, script, url
    finally:
        server.shutdown()
        server.server_close()


def test_board_summary_and_listing(live):
    tools, project, script, _ = live
    s = tools.call("shotdash_board_summary", {})
    assert s["storyboards"] == 4 and s["with_image"] == 1 and s["without_image"] == 3
    assert s["render_missing_estimate"] == "$0.21 at medium ($0.07 each)"
    listed = tools.call("shotdash_list_storyboards", {"scenes": "11-12"})
    assert [(x["scene"], x["shot"]) for x in listed["storyboards"]] == [("11", "1"), ("11", "2"), ("12", "3")]
    assert listed["storyboards"][0]["has_image"] is True
    one = tools.call("shotdash_get_storyboard", {"shot": 3})
    assert one["output_file"] == "c.png" and one["has_image"] is False


def test_screenplay_import_requires_a_matching_preview(live):
    tools, project, script, _ = live
    with pytest.raises(mcp.ShotDashError, match="Preview this exact file first"):
        tools.call("shotdash_screenplay_import", {"path": str(script), "preview_token": "nope"})
    p = tools.call("shotdash_screenplay_preview", {"path": str(script)})
    assert p["scene_count"] == 3 and p["auto_numbered"] == 0
    assert not (project / "first" / "screenplay").exists()          # preview wrote nothing
    script.write_text(FDX.replace("shaves", "cuts himself"))          # file changed since preview
    with pytest.raises(mcp.ShotDashError, match="changed or wasn't previewed"):
        tools.call("shotdash_screenplay_import", {"path": str(script), "preview_token": p["preview_token"]})
    p = tools.call("shotdash_screenplay_preview", {"path": str(script)})
    r = tools.call("shotdash_screenplay_import", {"path": str(script), "preview_token": p["preview_token"]})
    assert r["scene_count"] == 3
    scenes = tools.call("shotdash_list_scenes", {"only_unboarded": True})
    assert [s["scene"] for s in scenes["scenes"]] == ["13"]
    with pytest.raises(mcp.ShotDashError):                             # a token is single-use
        tools.call("shotdash_screenplay_import", {"path": str(script), "preview_token": p["preview_token"]})


def test_screenplay_file_checks(live, tmp_path):
    tools, *_ = live
    bad = tmp_path / "notes.txt"
    bad.write_text("x")
    with pytest.raises(mcp.ShotDashError, match="Use a .fadein"):
        tools.call("shotdash_screenplay_preview", {"path": str(bad)})
    with pytest.raises(mcp.ShotDashError, match="Can't read"):
        tools.call("shotdash_screenplay_preview", {"path": str(tmp_path / "missing.fdx")})


def test_add_setups_edit_reorder_archive(live):
    tools, project, script, _ = live
    p = tools.call("shotdash_screenplay_preview", {"path": str(script)})
    tools.call("shotdash_screenplay_import", {"path": str(script), "preview_token": p["preview_token"]})
    added = tools.call("shotdash_add_setups", {"scene": "13", "setups": [
        {"instructions": "Wide of the empty car park.", "lens": "24mm"}]})
    assert len(added["created"]) == 1
    new = tools.call("shotdash_get_storyboard", {"file": added["created"][0]})
    assert new["status"] == "pending" and new["shot_number"] == "5"
    tools.call("shotdash_update_storyboard", {"file": "b.png", "field": "lens", "value": "85mm"})
    assert tools.call("shotdash_get_storyboard", {"file": "b.png"})["lens"] == "85mm"
    with pytest.raises(mcp.ShotDashError, match="Editable fields"):
        tools.call("shotdash_update_storyboard", {"file": "b.png", "field": "shot_number", "value": "9"})
    tools.call("shotdash_reorder_scene", {"files": ["b.png", "a.png"]})
    order = tools.call("shotdash_list_storyboards", {"scenes": "11"})["storyboards"]
    assert [x["file"] for x in order] == ["b.png", "a.png"]
    with pytest.raises(mcp.ShotDashError, match="within one scene"):
        tools.call("shotdash_reorder_scene", {"files": ["a.png", "c.png"]})
    tools.call("shotdash_archive_storyboard", {"file": "c.png"})
    assert tools.call("shotdash_get_storyboard", {"file": "c.png"})["status"] == "archived"
    tools.call("shotdash_unarchive_storyboard", {"file": "c.png"})
    assert tools.call("shotdash_get_storyboard", {"file": "c.png"})["status"] == "pending"


def test_generate_is_a_dry_run_until_budgeted(live, monkeypatch):
    tools, *_ = live
    calls = []

    def fake_generate(data, batch_id=None, batch_file=None):
        calls.append(data)
        return {"ok": True, "output_file": data["output_file"].replace(".png", "_v2.png")}

    monkeypatch.setattr(shot_dash, "generate_shot", fake_generate)
    plan = tools.call("shotdash_generate", {"scenes": "11-12"})
    assert plan["dry_run"] and plan["storyboards"] == 2 and plan["estimate_usd"] == 0.14
    assert plan["files"] == ["b.png", "c.png"] and calls == []
    with pytest.raises(mcp.ShotDashError, match="budget_usd must be at least"):
        tools.call("shotdash_generate", {"scenes": "11-12", "dry_run": False, "budget_usd": 0.10})
    assert calls == []
    done = tools.call("shotdash_generate", {"scenes": "11-12", "dry_run": False, "budget_usd": 0.14,
                                            "quality": "medium"})
    assert done["rendered"] == 2 and done["failed"] == 0
    assert sorted(c["output_file"] for c in calls) == ["b.png", "c.png"]
    assert all(c["quality"] == "medium" for c in calls)
    capped = tools.call("shotdash_generate", {"only_missing": False})
    assert capped["storyboards"] == 3 and capped["capped_at"] == 3   # --max-generate 3
    with pytest.raises(mcp.ShotDashError, match="Quality must be one of"):
        tools.call("shotdash_generate", {"quality": "ultra"})


def test_read_only_hides_write_tools(live):
    _, _, _, url = live
    ro = mcp.ShotDash(mcp.Client(url), read_only=True)
    names = {t["name"] for t in ro.list_tools()}
    assert "shotdash_add_setups" not in names and "shotdash_board_summary" in names
    with pytest.raises(mcp.ShotDashError, match="read-only"):
        ro.call("shotdash_generate", {"dry_run": False, "budget_usd": 100})


def test_unreachable_server_is_a_clear_error():
    tools = mcp.ShotDash(mcp.Client("http://127.0.0.1:9", timeout=2))
    with pytest.raises(mcp.ShotDashError, match="Can't reach Shot Dash"):
        tools.call("shotdash_board_summary", {})


def test_stdio_protocol_roundtrip(live):
    _, _, _, url = live
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "shotdash_board_summary", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
         "params": {"name": "shotdash_get_storyboard", "arguments": {"file": "nope.png"}}},
        {"jsonrpc": "2.0", "id": 5, "method": "bogus/method"},
    ]
    proc = subprocess.run(
        [sys.executable, os.path.join(os.path.dirname(mcp.__file__), "shotdash_mcp.py"), "--url", url],
        input="\n".join(json.dumps(r) for r in requests) + "\n",
        capture_output=True, text=True, timeout=60)
    replies = {m["id"]: m for m in map(json.loads, proc.stdout.splitlines())}
    assert set(replies) == {1, 2, 3, 4, 5}
    assert replies[1]["result"]["protocolVersion"] == "2025-06-18"
    assert replies[1]["result"]["serverInfo"]["name"] == "shotdash"
    tools = {t["name"]: t for t in replies[2]["result"]["tools"]}
    assert len(tools) == 14
    assert tools["shotdash_board_summary"]["annotations"]["readOnlyHint"] is True
    assert tools["shotdash_generate"]["annotations"]["readOnlyHint"] is False
    assert all(not k.startswith("_") for t in tools.values() for k in t)
    summary = json.loads(replies[3]["result"]["content"][0]["text"])
    assert replies[3]["result"]["isError"] is False and summary["storyboards"] == 4
    assert replies[4]["result"]["isError"] is True
    assert "No storyboard with file nope.png" in replies[4]["result"]["content"][0]["text"]
    assert replies[5]["error"]["code"] == -32601
