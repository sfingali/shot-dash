"""prompt system v2 — versioned schemas, stable identities, atomic stores.

Deliberately stdlib-only, and it must never import ``shot_dash.py``: importing
the v2 core has no effect on the running application.

Storage layout (spec 4), rooted at ``<project>/prompt_v2/``::

    assets/<asset_id>/r0001.json
    scenes/<scene_id>/r0001.json
    shots/<shot_uid>/r0001.json
    requests/<request_id>/request.json
    requests/<request_id>/events.jsonl
    requests/<request_id>/result.json

Revision files are immutable: ``write_revision`` refuses to replace an existing
revision. Paths are built from application-generated safe identifiers, never
from raw user strings.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 2
COMPILER_VERSION = "2.0.0"

# Record classes that get immutable numbered revisions.
REV_KINDS = ("assets", "scenes", "shots")

_SAFE_RE = re.compile(r"[^a-z0-9_.\-]+")
_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|authorization|auth|bearer|token|secret|password|signature|"
    r"signed[_-]?url|credential|cookie|session)",
    re.I,
)
_SIGNED_URL_RE = re.compile(
    r"https?://[^\s\"']*[?&](?:sig|signature|token|X-Amz-Signature|"
    r"X-Amz-Credential|Expires)=[^\s\"']*",
    re.I,
)


# --------------------------------------------------------------------------
# identities
# --------------------------------------------------------------------------
def safe_id(raw, fallback="x"):
    """Application-generated, path-safe identifier for a raw user string."""
    s = _SAFE_RE.sub("_", str(raw if raw is not None else "").strip().lower())
    s = re.sub(r"\.{2,}", "_", s)   # never leave a parent-directory segment
    s = s.strip("_.-")
    return s[:64] or fallback


def new_id(prefix):
    return "%s_%s" % (prefix, uuid.uuid4().hex)


def new_shot_uid():
    """Stable shot identity. Filenames and row indices are NOT identities."""
    return new_id("shot")


def new_candidate_id():
    return new_id("cand")


def new_request_id():
    return new_id("req")


def new_asset_id(kind, name=""):
    slug = safe_id(name, "")[:24]
    stem = ("%s_%s" % (kind, slug)) if slug else kind
    return "%s_%s" % (safe_id(stem, "asset"), uuid.uuid4().hex[:10])


# --------------------------------------------------------------------------
# hashing / time
# --------------------------------------------------------------------------
def canonical_json(obj):
    """Stable serialisation — the basis of every hash and fingerprint."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def obj_hash(obj):
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def text_hash(text):
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def utcnow():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# --------------------------------------------------------------------------
# credentials never enter the evidence trail (spec 2, 9)
# --------------------------------------------------------------------------
def redact_secrets(obj):
    """Strip credentials and signed-URL secrets, keeping substantive content.

    Redacts by KEY NAME and by signed-URL shape; prompt bytes are never
    touched, because the prompt *is* the evidence.
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if _SECRET_KEY_RE.search(str(k)):
                out[k] = "[REDACTED]"
            else:
                out[k] = redact_secrets(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [redact_secrets(v) for v in obj]
    if isinstance(obj, str):
        return _SIGNED_URL_RE.sub("[REDACTED-SIGNED-URL]", obj)
    return obj


# --------------------------------------------------------------------------
# atomic JSON I/O
# --------------------------------------------------------------------------
def atomic_write_json(path, obj):
    """Write JSON via a temp file in the same directory, then os.replace.

    A half-written revision must never be observable, and an interrupted write
    must never destroy the previous file.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


# --------------------------------------------------------------------------
# revision store
# --------------------------------------------------------------------------
class RevisionStore:
    """Immutable, lock-protected ``rNNNN.json`` revisions per entity."""

    def __init__(self, root):
        self.root = Path(root)
        self._lock_path = self.root / ".lock"

    @contextmanager
    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self._lock_path, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def dir_for(self, kind, entity_id):
        if kind not in REV_KINDS:
            raise ValueError("unknown revision kind: %r" % (kind,))
        return self.root / kind / safe_id(entity_id)

    def revisions(self, kind, entity_id):
        d = self.dir_for(kind, entity_id)
        if not d.is_dir():
            return []
        out = []
        for p in sorted(d.glob("r*.json")):
            m = re.fullmatch(r"r(\d{4})\.json", p.name)
            if m:
                out.append(int(m.group(1)))
        return out

    def next_revision(self, kind, entity_id):
        revs = self.revisions(kind, entity_id)
        return (revs[-1] + 1) if revs else 1

    def write_revision(self, kind, entity_id, obj):
        """Allocate the next revision and write it. Never replaces one.

        Revision allocation and the write happen under the store lock so two
        concurrent writers cannot claim the same number.
        """
        with self._locked():
            rev = self.next_revision(kind, entity_id)
            rec = dict(obj)
            rec["schema_version"] = int(rec.get("schema_version") or SCHEMA_VERSION)
            rec["revision"] = rev
            rec.setdefault("written_at", utcnow())
            path = self.dir_for(kind, entity_id) / ("r%04d.json" % rev)
            if path.exists():
                raise FileExistsError("revision is immutable: %s" % path)
            atomic_write_json(path, rec)
            return rev, path

    def read_revision(self, kind, entity_id, rev):
        return read_json(self.dir_for(kind, entity_id) / ("r%04d.json" % int(rev)))

    def latest(self, kind, entity_id):
        revs = self.revisions(kind, entity_id)
        return self.read_revision(kind, entity_id, revs[-1]) if revs else None

    def write_if_changed(self, kind, entity_id, obj):
        """Create a revision only when the content differs from the latest.

        Makes re-running the same migration a no-op instead of accumulating
        duplicate revisions (spec 11.9). Returns ``(revision, created)``.
        """
        latest = self.latest(kind, entity_id)
        if latest is not None:
            prev = {k: v for k, v in latest.items()
                    if k not in ("revision", "written_at")}
            want = dict(obj)
            want.pop("revision", None)
            want.pop("written_at", None)
            want.setdefault("schema_version", SCHEMA_VERSION)
            if prev == want:
                return int(latest.get("revision") or 0), False
        rev, _ = self.write_revision(kind, entity_id, obj)
        return rev, True


# --------------------------------------------------------------------------
# request journal — evidence exists even when the render fails (spec 9)
# --------------------------------------------------------------------------
class RequestJournal:
    """Per-request immutable snapshot + append-only event log + result."""

    def __init__(self, root):
        self.root = Path(root) / "requests"

    def dir_for(self, request_id):
        return self.root / safe_id(request_id)

    def write_snapshot(self, request_id, snapshot):
        """Write the immutable request snapshot. MUST happen before dispatch."""
        path = self.dir_for(request_id) / "request.json"
        if path.exists():
            raise FileExistsError("request snapshot is immutable: %s" % path)
        body = redact_secrets(dict(snapshot))
        body.setdefault("schema_version", SCHEMA_VERSION)
        body.setdefault("request_id", request_id)
        body.setdefault("prepared_at", utcnow())
        atomic_write_json(path, body)
        return path

    def append_event(self, request_id, event):
        d = self.dir_for(request_id)
        d.mkdir(parents=True, exist_ok=True)
        rec = dict(event)
        rec.setdefault("at", utcnow())
        line = json.dumps(redact_secrets(rec), ensure_ascii=False, sort_keys=True)
        with open(d / "events.jsonl", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return rec

    def write_result(self, request_id, result):
        return atomic_write_json(self.dir_for(request_id) / "result.json",
                                 redact_secrets(dict(result)))

    def read_snapshot(self, request_id):
        return read_json(self.dir_for(request_id) / "request.json")

    def read_result(self, request_id):
        return read_json(self.dir_for(request_id) / "result.json")

    def read_events(self, request_id):
        p = self.dir_for(request_id) / "events.jsonl"
        out = []
        try:
            with open(p, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        out.append(json.loads(line))
        except (OSError, ValueError):
            pass
        return out
