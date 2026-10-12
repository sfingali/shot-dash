"""Shotdash prompt system v2 — inert, reversible core.

Import-safe by construction: this package never imports ``shot_dash.py`` and
performs no I/O at import time. Nothing here runs until the integration step
explicitly dispatches to it behind the project feature flag (spec 12).

Modules
-------
schema                versioned schemas, stable IDs, atomic revision stores
provider_capabilities declared provider capability + pre-dispatch validation
assets                visual-only asset revisions (narrative kept separate)
asset_resolver        staged, typed, whole-phrase asset resolution
prompt_compiler       deterministic ``compile_render_request``
legacy_adapter        legacy hero/csv records -> v2 revisions (migration)
"""

from .schema import (  # noqa: F401
    COMPILER_VERSION,
    REV_KINDS,
    SCHEMA_VERSION,
    RequestJournal,
    RevisionStore,
    atomic_write_json,
    canonical_json,
    new_asset_id,
    new_candidate_id,
    new_request_id,
    new_shot_uid,
    obj_hash,
    read_json,
    redact_secrets,
    safe_id,
    text_hash,
    utcnow,
)

__all__ = [
    "SCHEMA_VERSION",
    "COMPILER_VERSION",
    "REV_KINDS",
    "RevisionStore",
    "RequestJournal",
    "safe_id",
    "new_id",
    "new_shot_uid",
    "new_candidate_id",
    "new_request_id",
    "new_asset_id",
    "canonical_json",
    "obj_hash",
    "text_hash",
    "utcnow",
    "atomic_write_json",
    "read_json",
    "redact_secrets",
]


def new_id(prefix):  # noqa: F811 - thin alias kept for callers
    from .schema import new_id as _new_id

    return _new_id(prefix)
