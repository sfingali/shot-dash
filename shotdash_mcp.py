#!/usr/bin/env python3
"""Shot Dash MCP server — lets an agent (Hermes, Claude Desktop, Claude Code)
work with a running Shot Dash through a small set of guarded tools.

It talks ONLY to Shot Dash's HTTP API (the same calls the browser makes); it
never imports shot_dash.py or touches project files, so it can't bypass the
server's locking, validation or backups.

Guardrails, enforced here rather than left to the agent:
  * Screenplay import only for a file previewed in this session, unchanged
    since (preview returns a token; import must present it).
  * Suggested/added setups are always pending storyboards; nothing renders.
  * shotdash_generate is a dry run unless dry_run=false AND budget_usd covers
    the estimate; at most --max-generate storyboards per call.
  * No tool deletes anything. Archive is the only removal, and it's undoable.
  * Shot numbers and file names can't be edited.

Transport: MCP over stdio (newline-delimited JSON-RPC), stdlib only.

Hermes Agent (~/.hermes/config.yaml):

    mcp_servers:
      shotdash:
        command: "python3"
        args: ["/path/to/shot-dash/shotdash_mcp.py", "--url", "http://127.0.0.1:8090"]

Add --read-only to expose only the read tools.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

SERVER_INFO = {"name": "shotdash", "title": "Shot Dash", "version": "1.0.0"}
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SCREENPLAY_EXTS = (".fdx", ".fountain", ".fadein", ".pdf")
SCREENPLAY_MAX_BYTES = 7 * 1024 * 1024
GENERATE_CONCURRENCY = 3            # the server allows 5 per client
EDITABLE_FIELDS = ("verbatim_instructions", "curated_description", "lens",
                   "aspect_ratio", "characters", "location", "hero_tags",
                   "scene_number")
INSTRUCTIONS = (
    "Shot Dash is a film storyboard board. Storyboards belong to screenplay "
    "scenes; the board is in scene order, then order within the scene. Each "
    "storyboard has a permanent shot number and a unique file name. Start "
    "with shotdash_board_summary. Rendering images costs money: always run "
    "shotdash_generate as a dry run first, tell the user the count and "
    "estimated cost, and only render with their go-ahead and a budget_usd. "
    "Import a screenplay only after shotdash_screenplay_preview and showing "
    "the user what will change.")


class ShotDashError(Exception):
    pass


# -- HTTP client ----------------------------------------------------------------
class Client:
    def __init__(self, base_url, timeout=60):
        self.base = base_url.rstrip("/") + "/"
        self.timeout = timeout

    def _call(self, method, path, body=None, params=None, timeout=None):
        url = urllib.parse.urljoin(self.base, path.lstrip("/"))
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                msg = json.loads(raw).get("error") or raw.decode(errors="replace")
            except ValueError:
                msg = raw.decode(errors="replace")[:300]
            raise ShotDashError("Shot Dash said (%d): %s" % (e.code, msg))
        except urllib.error.URLError as e:
            raise ShotDashError("Can't reach Shot Dash at %s (%s). Is it running?"
                                % (self.base, e.reason))
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            raise ShotDashError("Shot Dash returned something that isn't JSON")

    def get(self, path, params=None):
        return self._call("GET", path, params=params)

    def post(self, path, body, timeout=None):
        return self._call("POST", path, body=body, timeout=timeout)


# -- Board helpers (mirror the browser's rules) -----------------------------------
def _natural(sc):
    m = re.match(r"(\d+)(.*)", sc)
    return (int(m.group(1)), m.group(2)) if m else (10 ** 9, sc)


def scene_rank(scene, draft_ids):
    """Same order as the board: draft scenes by draft position; others just
    after the nearest draft scene numerically before them; blank last."""
    sc = str(scene or "").strip().upper()
    if not sc:
        return (10 ** 9, 0, "")
    if sc in draft_ids:
        return (draft_ids[sc], 0, "")
    nat = _natural(sc)
    after = max((i for k, i in draft_ids.items() if _natural(k) < nat), default=-1)
    return (after + 0.5,) + nat


def _num(v, default):
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return default


def board_order(rows, draft_ids):
    keyed = [(scene_rank(r.get("scene_number"), draft_ids),
              _num(r.get("scene_order"), 10 ** 9), _num(r.get("shot_number"), 10 ** 9), i, r)
             for i, r in enumerate(rows)]
    return [k[-1] for k in sorted(keyed, key=lambda k: k[:4])]


def scene_matcher(spec):
    """'1-20, 45, 50A' -> predicate. A range matches by number (12A is in
    1-20). Blank matches every scene."""
    parts = [p.strip().upper() for p in str(spec or "").split(",") if p.strip()]
    if not parts:
        return lambda sc: True
    singles, ranges = set(), []
    for p in parts:
        m = re.fullmatch(r"(\d+)\s*[-–]\s*(\d+)", p)
        if m:
            a, b = sorted((int(m.group(1)), int(m.group(2))))
            ranges.append((a, b))
        else:
            singles.add(p)

    def match(sc):
        sc = str(sc or "").strip().upper()
        if sc in singles:
            return True
        m = re.match(r"\d+", sc)
        return bool(m) and any(a <= int(m.group(0)) <= b for a, b in ranges)
    return match


def _money(s):
    try:
        return float(str(s).replace("$", "").strip())
    except ValueError:
        return 0.0


# -- Tools ----------------------------------------------------------------------
class ShotDash:
    def __init__(self, client, max_generate=25, read_only=False):
        self.api = client
        self.max_generate = max_generate
        self.read_only = read_only
        self.previewed = {}           # token -> (path, filename)
        self.tools = self._define_tools()

    # data loading
    def _board(self):
        rows = self.api.get("api/shots").get("shots") or []
        frames = self.api.get("api/frames")
        have = frames.get("frames") or {}
        lower = frames.get("frames_lower") or {}
        for r in rows:
            fn = r.get("output_file") or ""
            r["_has_image"] = bool(fn and (fn in have or fn.lower() in lower))
        scenes = self.api.get("api/canon").get("scenes") or []
        draft_ids = {str(s["id"]).upper(): i for i, s in enumerate(scenes)}
        return rows, scenes, draft_ids

    def _project(self):
        return self.api.get("api/projects")

    @staticmethod
    def _compact(r):
        instr = (r.get("verbatim_instructions") or "").strip()
        return {"shot": r.get("shot_number"), "scene": r.get("scene_number"),
                "order_in_scene": r.get("scene_order"), "status": r.get("status"),
                "file": r.get("output_file"), "has_image": r.get("_has_image", False),
                "instructions": instr[:200] + ("…" if len(instr) > 200 else ""),
                "characters": r.get("characters"), "heroes": r.get("hero_tags"),
                "lens": r.get("lens"), "location": r.get("location")}

    def _find(self, rows, args):
        """A storyboard by file name or shot number -> (row, request payload)."""
        file = str(args.get("file") or "").strip()
        shot = str(args.get("shot") or "").strip()
        if not file and not shot:
            raise ShotDashError("Give the storyboard's file or shot number")
        for i, r in enumerate(rows):
            if (file and (r.get("output_file") or "") == file) or \
               (shot and _num(r.get("shot_number"), None) == _num(shot, -1)):
                payload = ({"output_file": r["output_file"]} if r.get("output_file")
                           else {"row_index": i})
                return r, payload
        raise ShotDashError("No storyboard with %s" % ("file " + file if file else "shot " + shot))

    def _cost_each(self, quality):
        proj = self._project()
        q = quality or (proj.get("settings") or {}).get("quality") or "medium"
        costs = proj.get("costs") or {}
        if q not in costs:
            raise ShotDashError("Quality must be one of: " + ", ".join(costs))
        return q, _money(costs[q]), proj

    # read tools
    def board_summary(self, args):
        rows, scenes, _ = self._board()
        proj = self._project()
        active = [r for r in rows if r.get("status") != "archived"]
        by_status = {}
        for r in rows:
            by_status[r.get("status") or "?"] = by_status.get(r.get("status") or "?", 0) + 1
        boarded = {str(r.get("scene_number") or "").strip().upper() for r in active}
        unboarded = [s["id"] for s in scenes if str(s["id"]).upper() not in boarded]
        missing = [r for r in active if not r["_has_image"]]
        q, each, _ = self._cost_each(None)
        draft = self.api.get("api/screenplay").get("current")
        return {"project": proj.get("active"), "settings": proj.get("settings"),
                "storyboards": len(active), "archived": by_status.get("archived", 0),
                "by_status": by_status, "with_image": len(active) - len(missing),
                "without_image": len(missing),
                "render_missing_estimate": "$%.2f at %s ($%.2f each)" % (each * len(missing), q, each),
                "scenes_in_draft": len(scenes), "scenes_without_storyboards": len(unboarded),
                "first_unboarded_scenes": unboarded[:20],
                "screenplay_draft": draft and {k: draft.get(k) for k in
                                                ("source", "imported", "scene_count")}}

    def list_storyboards(self, args):
        rows, _, draft_ids = self._board()
        match = scene_matcher(args.get("scenes"))
        status = args.get("status")
        rows = [r for r in board_order(rows, draft_ids)
                if match(r.get("scene_number")) and
                (r.get("status") == status if status else r.get("status") != "archived")]
        if args.get("without_image"):
            rows = [r for r in rows if not r["_has_image"]]
        offset, limit = int(args.get("offset") or 0), min(int(args.get("limit") or 50), 200)
        return {"total": len(rows), "offset": offset,
                "storyboards": [self._compact(r) for r in rows[offset:offset + limit]]}

    def get_storyboard(self, args):
        rows, _, _ = self._board()
        row, _ = self._find(rows, args)
        out = {k: v for k, v in row.items() if not k.startswith("_")}
        out["has_image"] = row["_has_image"]
        try:
            out["version_history"] = json.loads(row.get("version_history") or "[]")
        except ValueError:
            pass
        return out

    def list_scenes(self, args):
        rows, scenes, _ = self._board()
        counts = {}
        for r in rows:
            if r.get("status") != "archived":
                sc = str(r.get("scene_number") or "").strip().upper()
                counts[sc] = counts.get(sc, 0) + 1
        out = [{"scene": s["id"], "heading": s["label"],
                "storyboards": counts.get(str(s["id"]).upper(), 0)} for s in scenes]
        if args.get("only_unboarded"):
            out = [s for s in out if not s["storyboards"]]
        offset, limit = int(args.get("offset") or 0), min(int(args.get("limit") or 100), 500)
        return {"total": len(out), "offset": offset, "scenes": out[offset:offset + limit]}

    def screenplay_status(self, args):
        return self.api.get("api/screenplay")

    # screenplay
    def _read_screenplay(self, path):
        path = os.path.abspath(os.path.expanduser(str(path or "")))
        ext = os.path.splitext(path)[1].lower()
        if ext not in SCREENPLAY_EXTS:
            raise ShotDashError("Use a .fadein, .fdx, .pdf or .fountain file")
        try:
            size = os.path.getsize(path)
            if size > SCREENPLAY_MAX_BYTES:
                raise ShotDashError("That file is %.1f MB; the limit is 7 MB" % (size / 1048576))
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            raise ShotDashError("Can't read %s: %s" % (path, e))
        name = os.path.basename(path)
        if ext in (".fadein", ".pdf"):
            body = {"filename": name, "content": base64.b64encode(data).decode(), "binary": True}
        else:
            body = {"filename": name, "content": data.decode("utf-8", errors="replace")}
        return path, body, hashlib.sha256(data).hexdigest()[:16]

    def screenplay_preview(self, args):
        path, body, token = self._read_screenplay(args.get("path"))
        result = self.api.post("api/screenplay/preview", body, timeout=180)
        self.previewed[token] = path
        result.pop("scenes", None)
        result["preview_token"] = token
        result["next_step"] = ("Show the user this summary. To import, call "
                               "shotdash_screenplay_import with this path and preview_token.")
        return result

    def screenplay_import(self, args):
        path, body, token = self._read_screenplay(args.get("path"))
        if args.get("preview_token") != token or self.previewed.get(token) != path:
            raise ShotDashError("Preview this exact file first (shotdash_screenplay_preview); "
                                "it changed or wasn't previewed in this session")
        body["refresh"] = args.get("refresh", True) is not False
        body["archive_cut"] = args.get("archive_cut_scenes", body["refresh"]) is not False
        result = self.api.post("api/screenplay/import", body, timeout=300)
        self.previewed.pop(token, None)
        return result

    # setups
    def suggest_setups(self, args):
        scene = str(args.get("scene") or "").strip()
        if not scene:
            raise ShotDashError("Give a scene number")
        return self.api.post("api/screenplay/setups", {"scene": scene}, timeout=180)

    def add_setups(self, args):
        scene = str(args.get("scene") or "").strip()
        setups = args.get("setups")
        if not scene or not isinstance(setups, list) or not setups:
            raise ShotDashError("Give a scene and at least one setup")
        clean = []
        for s in setups:
            if not isinstance(s, dict) or not str(s.get("instructions") or "").strip():
                raise ShotDashError("Every setup needs instructions")
            clean.append({"instructions": str(s["instructions"]).strip(),
                          "lens": str(s.get("lens") or "").strip(),
                          "characters": [str(c) for c in s.get("characters") or []],
                          "heroes": [h.get("id") if isinstance(h, dict) else str(h)
                                     for h in s.get("heroes") or []]})
        result = self.api.post("api/screenplay/setups/create", {"scene": scene, "setups": clean})
        result["note"] = "Added as pending storyboards. Nothing was rendered."
        return result

    # edits
    def update_storyboard(self, args):
        field = args.get("field")
        if field not in EDITABLE_FIELDS:
            raise ShotDashError("Editable fields: " + ", ".join(EDITABLE_FIELDS))
        rows, _, _ = self._board()
        _, payload = self._find(rows, args)
        self.api.post("api/update", dict(payload, field=field, value=str(args.get("value") or "")))
        return {"ok": True, "updated": field, "storyboard": payload}

    def reorder_scene(self, args):
        files = args.get("files")
        if not isinstance(files, list) or len(files) < 2:
            raise ShotDashError("List at least two of the scene's storyboard files, in the new order")
        return self.api.post("api/reorder_scene", {"order": [str(f) for f in files]})

    def archive_storyboard(self, args):
        rows, _, _ = self._board()
        _, payload = self._find(rows, args)
        res = self.api.post("api/archive", payload)
        res["note"] = "Archived (undo with shotdash_unarchive_storyboard)."
        return res

    def unarchive_storyboard(self, args):
        rows, _, _ = self._board()
        _, payload = self._find(rows, args)
        return self.api.post("api/unarchive", payload)

    # rendering
    def generate(self, args):
        rows, _, draft_ids = self._board()
        match = scene_matcher(args.get("scenes"))
        files = set(str(f) for f in args.get("files") or [])
        only_missing = args.get("only_missing", True) is not False
        plan = [r for r in board_order(rows, draft_ids)
                if r.get("status") != "archived" and r.get("output_file")
                and (r["output_file"] in files if files else match(r.get("scene_number")))
                and (not only_missing or not r["_has_image"])]
        cap = min(int(args.get("max") or self.max_generate), self.max_generate)
        trimmed = len(plan) > cap
        plan = plan[:cap]
        quality, each, proj = self._cost_each(args.get("quality"))
        model = args.get("model") or (proj.get("settings") or {}).get("model") or ""
        known = [m["id"] for m in proj.get("models") or []]
        if model and known and model not in known:
            raise ShotDashError("Model must be one of: " + ", ".join(known))
        estimate = round(each * len(plan), 2)
        summary = {"storyboards": len(plan), "quality": quality, "model": model,
                   "estimate_usd": estimate, "each_usd": each,
                   "capped_at": cap if trimmed else None,
                   "scenes": sorted({r.get("scene_number") or "—" for r in plan},
                                    key=lambda s: scene_rank(s, draft_ids)),
                   "files": [r["output_file"] for r in plan]}
        if args.get("dry_run", True) is not False:
            summary["dry_run"] = True
            summary["next_step"] = ("Nothing rendered. Tell the user the count and estimate; "
                                    "to render, call again with dry_run=false and budget_usd "
                                    "of at least %.2f." % estimate)
            return summary
        if self.read_only:
            raise ShotDashError("This Shot Dash MCP server is read-only")
        if not plan:
            raise ShotDashError("Nothing to render with these options")
        budget = args.get("budget_usd")
        if not isinstance(budget, (int, float)) or budget + 1e-9 < estimate:
            raise ShotDashError("budget_usd must be at least the estimate ($%.2f)" % estimate)

        def render(r):
            body = {"output_file": r["output_file"], "quality": quality}
            if model:
                body["model"] = model
            try:
                d = self.api.post("api/generate", body, timeout=600)
                return {"file": r["output_file"], "ok": True, "new_file": d.get("output_file")}
            except ShotDashError as e:
                return {"file": r["output_file"], "ok": False, "error": str(e)}

        with ThreadPoolExecutor(GENERATE_CONCURRENCY) as pool:
            results = list(pool.map(render, plan))
        ok = sum(1 for x in results if x["ok"])
        return {"rendered": ok, "failed": len(results) - ok,
                "estimated_cost_usd": round(each * ok, 2), "results": results}

    # registry
    def _define_tools(self):
        file_or_shot = {
            "file": {"type": "string", "description": "The storyboard's file name (output_file)"},
            "shot": {"type": ["string", "integer"], "description": "Or its shot number"}}
        scenes_arg = {"type": "string",
                      "description": "Scenes, e.g. '1-20, 45, 50A' (a range matches 12A). Blank = all"}
        T = []

        def tool(name, title, desc, props, handler, required=(), read=True, destructive=False,
                 idempotent=None):
            T.append({"name": name, "title": title, "description": desc,
                      "inputSchema": {"type": "object", "properties": props,
                                      "required": list(required), "additionalProperties": False},
                      "annotations": {"title": title, "readOnlyHint": read,
                                      "destructiveHint": destructive,
                                      "idempotentHint": read if idempotent is None else idempotent,
                                      "openWorldHint": False},
                      "_handler": handler, "_read": read})

        tool("shotdash_board_summary", "Board summary",
             "Project, storyboard counts by status, how many have images, the cost to render "
             "the rest, scenes without storyboards, and the current screenplay draft. Start here.",
             {}, self.board_summary)
        tool("shotdash_list_storyboards", "List storyboards",
             "Storyboards in board order (scene order, then order within the scene), compact.",
             {"scenes": scenes_arg,
              "status": {"type": "string", "enum": ["pending", "generated", "edited", "archived"]},
              "without_image": {"type": "boolean"},
              "limit": {"type": "integer", "minimum": 1, "maximum": 200},
              "offset": {"type": "integer", "minimum": 0}}, self.list_storyboards)
        tool("shotdash_get_storyboard", "Get storyboard",
             "Everything about one storyboard, including its full prompt and version history.",
             file_or_shot, self.get_storyboard)
        tool("shotdash_list_scenes", "List scenes",
             "Scenes of the current screenplay draft with how many storyboards each has.",
             {"only_unboarded": {"type": "boolean"},
              "limit": {"type": "integer", "minimum": 1, "maximum": 500},
              "offset": {"type": "integer", "minimum": 0}}, self.list_scenes)
        tool("shotdash_screenplay_status", "Screenplay draft",
             "The current screenplay draft and the history of imported drafts.",
             {}, self.screenplay_status)
        tool("shotdash_screenplay_preview", "Preview a screenplay draft",
             "Read a .fadein/.fdx/.pdf/.fountain file on this machine and report what importing "
             "it would change (scenes changed/new/cut, storyboards refreshed, missing scene "
             "numbers). Writes nothing. Returns a preview_token for the import.",
             {"path": {"type": "string", "description": "Path to the screenplay file"}},
             self.screenplay_preview, required=("path",), idempotent=True)
        tool("shotdash_screenplay_import", "Import a screenplay draft",
             "Make a previewed file the project's screenplay. Existing storyboards keep images, "
             "prompts and shot numbers; their scene text follows the draft (refresh=true), "
             "and storyboards on scenes the draft cut are archived (undoable). "
             "Needs the preview_token from shotdash_screenplay_preview for the unchanged file.",
             {"path": {"type": "string"}, "preview_token": {"type": "string"},
              "refresh": {"type": "boolean"},
              "archive_cut_scenes": {"type": "boolean", "description":
                  "Archive storyboards whose scene the new draft cut, and restore ones an "
                  "earlier draft archived when their scene is back (default: same as "
                  "refresh). Only happens when every scene has a script number; the "
                  "preview's cut_storyboards / restored_storyboards say what will change."}},
             self.screenplay_import, required=("path", "preview_token"), read=False)
        tool("shotdash_suggest_setups", "Suggest setups",
             "AI breaks one scene into the camera setups it needs (about a cent), with framing, "
             "lens, visible characters and the hero assets that keep them consistent. Writes "
             "nothing.",
             {"scene": {"type": "string"}}, self.suggest_setups, required=("scene",),
             idempotent=False)
        tool("shotdash_add_setups", "Add setups",
             "Add setups (e.g. from shotdash_suggest_setups) to a scene as pending storyboards, "
             "after its existing ones. Never renders.",
             {"scene": {"type": "string"},
              "setups": {"type": "array", "maxItems": 8, "items": {
                  "type": "object", "required": ["instructions"],
                  "properties": {"instructions": {"type": "string"}, "lens": {"type": "string"},
                                 "characters": {"type": "array", "items": {"type": "string"}},
                                 "heroes": {"type": "array", "items": {}}}}}},
             self.add_setups, required=("scene", "setups"), read=False, idempotent=False)
        tool("shotdash_update_storyboard", "Edit a storyboard",
             "Change one field of a storyboard: " + ", ".join(EDITABLE_FIELDS) + ". Changing "
             "scene_number moves it to the end of that scene.",
             dict(file_or_shot, field={"type": "string", "enum": list(EDITABLE_FIELDS)},
                  value={"type": "string"}),
             self.update_storyboard, required=("field", "value"), read=False, idempotent=True)
        tool("shotdash_reorder_scene", "Reorder within a scene",
             "Put storyboards of ONE scene in a new order (list their files). Shot numbers "
             "don't change.",
             {"files": {"type": "array", "items": {"type": "string"}, "minItems": 2}},
             self.reorder_scene, required=("files",), read=False, idempotent=True)
        tool("shotdash_archive_storyboard", "Archive a storyboard",
             "Move a storyboard to the archive (undoable; nothing is deleted).",
             file_or_shot, self.archive_storyboard, read=False, idempotent=True)
        tool("shotdash_unarchive_storyboard", "Restore a storyboard",
             "Bring an archived storyboard back.",
             file_or_shot, self.unarchive_storyboard, read=False, idempotent=True)
        tool("shotdash_generate", "Render storyboards",
             "Render images for storyboards chosen by scenes or files (default: only those "
             "without an image). COSTS MONEY. Dry run by default: returns the count and "
             "estimated cost. To render, pass dry_run=false and budget_usd >= the estimate. "
             "At most %d per call; each image takes 1-3 minutes." % self.max_generate,
             {"scenes": scenes_arg,
              "files": {"type": "array", "items": {"type": "string"}},
              "only_missing": {"type": "boolean"},
              "max": {"type": "integer", "minimum": 1, "maximum": self.max_generate},
              "quality": {"type": "string"}, "model": {"type": "string"},
              "dry_run": {"type": "boolean"}, "budget_usd": {"type": "number"}},
             self.generate, read=False, idempotent=False)
        if self.read_only:
            T = [t for t in T if t["_read"] or t["name"] == "shotdash_generate"]
        return {t["name"]: t for t in T}

    def list_tools(self):
        return [{k: v for k, v in t.items() if not k.startswith("_")}
                for t in self.tools.values()]

    def call(self, name, args):
        tool = self.tools.get(name)
        if tool is None:
            raise ShotDashError("Unknown tool: %s" % name)
        if self.read_only and not tool["_read"] and name != "shotdash_generate":
            raise ShotDashError("This Shot Dash MCP server is read-only")
        return tool["_handler"](args or {})


# -- MCP over stdio ------------------------------------------------------------------
class StdioServer:
    def __init__(self, shotdash, inp=sys.stdin, out=sys.stdout):
        self.sd = shotdash
        self.inp, self.out = inp, out
        self.lock = threading.Lock()

    def send(self, msg):
        with self.lock:
            self.out.write(json.dumps(msg, ensure_ascii=False) + "\n")
            self.out.flush()

    def handle(self, msg):
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:
            return                      # notifications (initialized, cancelled...)
        try:
            if method == "initialize":
                asked = (msg.get("params") or {}).get("protocolVersion")
                result = {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                          "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.sd.list_tools()}
            elif method == "tools/call":
                p = msg.get("params") or {}
                try:
                    value = self.sd.call(p.get("name"), p.get("arguments") or {})
                    result = {"content": [{"type": "text",
                                           "text": json.dumps(value, indent=1, ensure_ascii=False)}],
                              "isError": False}
                except ShotDashError as e:
                    result = {"content": [{"type": "text", "text": str(e)}], "isError": True}
            else:
                return self.send({"jsonrpc": "2.0", "id": mid,
                                  "error": {"code": -32601, "message": "Unknown method: %s" % method}})
            self.send({"jsonrpc": "2.0", "id": mid, "result": result})
        except Exception as e:          # never let one request kill the server
            self.send({"jsonrpc": "2.0", "id": mid,
                       "error": {"code": -32603, "message": "Internal error: %r" % e}})

    def serve(self):
        workers = []
        for line in self.inp:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None,
                           "error": {"code": -32700, "message": "Parse error"}})
                continue
            for m in (msg if isinstance(msg, list) else [msg]):
                # Each request on its own thread: a long render doesn't block ping.
                t = threading.Thread(target=self.handle, args=(m,), daemon=True)
                t.start()
                workers.append(t)
            workers = [t for t in workers if t.is_alive()]
        for t in workers:               # input closed: finish what's in flight
            t.join()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Shot Dash MCP server (stdio)")
    ap.add_argument("--url", default=os.environ.get("SHOTDASH_URL", "http://127.0.0.1:8090"),
                    help="Shot Dash base URL (default %(default)s)")
    ap.add_argument("--max-generate", type=int, default=25,
                    help="Most storyboards one render call may do (default %(default)s)")
    ap.add_argument("--read-only", action="store_true",
                    help="Only read tools (generate stays dry-run only)")
    a = ap.parse_args(argv)
    sd = ShotDash(Client(a.url), max_generate=max(1, a.max_generate), read_only=a.read_only)
    print("shotdash MCP: serving %s%s" % (a.url, " (read-only)" if a.read_only else ""),
          file=sys.stderr)
    StdioServer(sd).serve()


if __name__ == "__main__":
    main()
