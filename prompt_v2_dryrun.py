#!/usr/bin/env python3
"""Dry-compile the historical Shotdash batch under prompt system v2.

Read-only: makes NO image calls and writes NO production data.

The path exercised here is the COMPLETE historical-record conversion
(``shotdash_v2.historical_import``) feeding the deterministic compiler — not a
resolver tested on its own. That is the path the review found had never been
exercised (11 Oct, finding 1), which is why a blue rubber ball could still be
compiled into a dinosaur shot.

Readiness is reported in tiers, never as a single "clean" count: an asset with
unreconciled prose is a migration draft, so a shot that binds it cannot be
called ready (review, 11 Oct, finding 2).

Usage::

    python3 prompt_v2_dryrun.py [--audit DIR] [--heroes FILE] [--out DIR]
                                [--limit N] [--diff-records 0019 0033 ...]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

from shotdash_v2 import assets as A  # noqa: E402
from shotdash_v2 import historical_import as H  # noqa: E402
from shotdash_v2 import prompt_compiler as C  # noqa: E402

DEFAULTS = {
    "audit": os.environ.get("SHOTDASH_AUDIT_DIR") or str(REPO / "audit"),
    "heroes": os.environ.get("SHOTDASH_HEROES_FILE") or str(REPO / "projects" / "the-waif" / "hero_assets.json"),
    "out": os.environ.get("SHOTDASH_DRYRUN_OUT") or str(REPO / "out" / "prompt_v2_dryrun"),
}

STYLE = {
    "look": ("Desaturated palette, cool shadows. Photorealistic cinematic still "
             "from an indie horror film."),
    "aspect_ratio": "2.39:1",
    "model": "gpt-image-2",
    "quality": "medium",
}

# An open issue on a bound asset means the shot cannot be called ready. Listed
# separately so a benign note never silently blocks a shot.
READINESS_ISSUES = {
    "no_visual_facts_extracted",
    "variant_has_no_visual_facts",
    "variant_no_scene_applicability",
    "unclassified_clauses",
}
NON_BLOCKING_ISSUES = {"verbose_prose_trimmed"}

_PUNCT = re.compile(r"[^a-z0-9 ]+")
_WS = re.compile(r"\s+")


def norm(s):
    return _WS.sub(" ", _PUNCT.sub(" ", str(s or "").lower())).strip()


def ngrams(text, n=6):
    words = norm(text).split()
    return {" ".join(words[i:i + n]) for i in range(0, max(0, len(words) - n + 1))}


def load_library(path):
    src = json.loads(Path(path).read_text(encoding="utf-8"))
    lib, review = {}, []
    for hero in src:
        rev, items = A.asset_revision_from_legacy_hero(hero, source=path)
        lib[hero["id"]] = rev
        review.extend(items)
    return lib, review


def contamination_removed(old_prompt, new_prompt, bound_assets):
    """Narrative 6-grams present in the historical prompt and gone from the new
    one. DIAGNOSTIC ONLY: removing narrative overlap does not establish that the
    right object survived (review, 11 Oct, finding 7)."""
    old, new = norm(old_prompt), norm(new_prompt)
    removed, surviving = [], 0
    for asset in bound_assets:
        for g in ngrams(asset.get("narrative_context") or ""):
            if g and g in old:
                if g in new:
                    surviving += 1
                else:
                    removed.append({"asset": asset.get("asset_id"), "ngram": g})
    seen, uniq = set(), []
    for r in removed:
        if r["ngram"] not in seen:
            seen.add(r["ngram"])
            uniq.append(r)
    return uniq, surviving


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--audit", default=DEFAULTS["audit"])
    ap.add_argument("--heroes", default=DEFAULTS["heroes"])
    ap.add_argument("--out", default=DEFAULTS["out"])
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--diff-records", nargs="*", default=[
        "SD-20261008-0019", "SD-20261008-0033", "SD-20261008-0083",
        "SD-20261008-0117", "SD-20261008-0302", "SD-20261008-0330",
        "SD-20261008-0455"])
    args = ap.parse_args(argv)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    library, lib_review = load_library(args.heroes)
    issues_by_asset = {}
    for it in lib_review:
        issues_by_asset.setdefault(it["asset_id"], []).append(it)

    records = [json.loads(l) for l in
               Path(args.audit, "generations.jsonl").read_text(encoding="utf-8").splitlines()
               if l.strip()]
    if args.limit:
        records = records[:args.limit]

    per_record = []
    readiness_tally = Counter()
    err_counter, warning_counter, review_counter = Counter(), Counter(), Counter()
    removed_total = surviving_total = 0
    word_counts = []
    missing_counter = Counter()
    rejected_bindings = 0

    for rec in records:
        si = rec.get("source_input") or {}
        shot, findings_h = H.import_record(
            rec, library, scene_text=str(si.get("scene_fountain_text") or ""))
        old_prompt = H.historical_prompt(rec)
        shot.pop("_historical_prompt", None)

        # dependency-linked asset findings: only assets this shot actually binds
        bound_ids = [b["asset_id"] for b in shot["asset_bindings"]]
        asset_findings = []
        for aid in sorted(set(bound_ids)):
            for it in issues_by_asset.get(aid, []):
                asset_findings.append({"asset_id": aid, "reason": it["reason"],
                                       "detail": it.get("detail")})

        lib_for_shot = {b["entity_id"]: library[b["entity_id"].replace("legacy_", "")]
                        for b in shot["asset_bindings"]}
        res = C.compile_render_request(shot, lib_for_shot, STYLE)

        # an open issue on a bound asset means the shot is not ready, even when
        # nothing blocks the compile
        readiness = dict(res["readiness"])
        reasons = list(readiness["review_reasons"])
        for f in asset_findings:
            if f["reason"] in READINESS_ISSUES:
                reasons.append("asset_issue:%s:%s" % (f["asset_id"], f["reason"]))
        for m in findings_h["missing_assets"]:
            reasons.append("missing_asset:%s" % m["requirement"])
        for u in findings_h["unbound_requirements"]:
            reasons.append("unbound_requirement:%s" % u["requirement"])
        readiness["review_reasons"] = sorted(set(reasons))
        if res["validation"]["blocking"]:
            readiness["state"] = "blocked"
        elif readiness["review_reasons"]:
            readiness["state"] = "review_required"
        else:
            readiness["state"] = "ready_to_render"
        readiness_tally[readiness["state"]] += 1

        err_counter.update(e.split(":")[0] for e in res["validation"]["errors"])
        warning_counter.update(w.split(":")[0] for w in res["validation"]["warnings"])
        review_counter.update(r.split(":")[0] for r in readiness["review_reasons"])
        for m in findings_h["missing_assets"]:
            missing_counter[m["requirement"]] += 1
        rejected_bindings += len(findings_h["unwarranted_bindings"])

        bound = [library[b["entity_id"].replace("legacy_", "")]
                 for b in shot["asset_bindings"]]
        removed, surviving = contamination_removed(old_prompt, res["prompt"], bound)
        removed_total += len(removed)
        surviving_total += surviving
        word_counts.append(res["word_count"])

        per_record.append({
            "record_id": rec.get("record_id"),
            "scene_id": rec.get("scene_id"),
            "board_status": rec.get("status"),
            "compile_state": ("blocked" if res["validation"]["blocking"]
                              else "compiled"),
            "readiness": readiness,
            "errors": res["validation"]["errors"],
            "warnings": res["validation"]["warnings"],
            "lighting_source": res["lighting_source"],
            "binding_findings": findings_h["binding_findings"],
            "missing_assets": findings_h["missing_assets"],
            "unbound_requirements": findings_h["unbound_requirements"],
            "incidental_objects": findings_h["incidental_objects"],
            "asset_findings": asset_findings,
            "sequence_split": findings_h["sequence_split"],
            "keyframe_count": findings_h["keyframe_count"],
            "word_count": res["word_count"],
            "historical_prompt_words": len(old_prompt.split()),
            "historical_prompt_sha256": shot.get("legacy_prompt_sha256"),
            "v2_prompt_sha256": res["prompt_hash"],
            "provenance_hash": res["provenance_hash"],
            "request_fingerprint": res["request_fingerprint"],
            "diagnostic_narrative_ngrams_removed": len(removed),
            "diagnostic_narrative_ngrams_surviving": surviving,
            "v2_prompt": res["prompt"],
        })

    word_counts.sort()
    summary = {
        "records": len(per_record),
        "readiness": dict(readiness_tally),
        "readiness_note": ("an asset with unreconciled prose is a migration draft; a "
                           "shot that binds one is not ready to render (review, 11 Oct, "
                           "finding 2)"),
        "compile_state": dict(Counter(r["compile_state"] for r in per_record)),
        "blocking_error_kinds": dict(err_counter),
        "warning_kinds": dict(warning_counter),
        "review_reason_kinds": dict(review_counter),
        "missing_assets": dict(missing_counter),
        "rejected_unwarranted_bindings": rejected_bindings,
        "library_assets": len(library),
        "library_review_items": len(lib_review),
        "library_issue_kinds": dict(Counter(i["reason"] for i in lib_review)),
        "word_count": {"min": word_counts[0] if word_counts else 0,
                       "median": word_counts[len(word_counts) // 2] if word_counts else 0,
                       "max": word_counts[-1] if word_counts else 0,
                       "mean": round(sum(word_counts) / len(word_counts), 1) if word_counts else 0},
        "diagnostic_narrative_ngrams_removed_total": removed_total,
        "diagnostic_narrative_ngrams_surviving_total": surviving_total,
        "diagnostic_note": ("n-gram removal is a DIAGNOSTIC, not acceptance: a prompt "
                            "can remove nearly all narrative overlap and still name the "
                            "wrong object (review, 11 Oct, finding 7)"),
        "bypasses": {
            "historical_instructions_are_the_shot_text": (
                "the dry run deliberately treats the recorded setup instructions as the "
                "shot's own text, because that is what the batch rendered"),
            "timeline_id_unknown": (
                "the export records no timeline id, so every shot compiles with "
                "timeline_id 'unknown' and variant resolution reports rather than guesses"),
            "no_provider_call": "no model is dispatched; sizes come from declared capability only",
        },
        "note": ("Dry compile only. No image calls, no production writes, no provider "
                 "parameters invented."),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    with open(out / "records.jsonl", "w", encoding="utf-8") as fh:
        for r in per_record:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    (out / "library_review.json").write_text(
        json.dumps(lib_review, indent=1, ensure_ascii=False), encoding="utf-8")

    by_id = {r["record_id"]: r for r in per_record}
    lines = ["# Shotdash prompt system v2 — dry-run prompt diffs", "",
             "Historical audit prompt (as sent in `board_fill_20261008`) versus the",
             "v2 compile of the same recorded setup through the complete",
             "historical-record conversion.", "",
             "Readiness is stated per record. `blocked` means the compile refused;",
             "`review_required` means a prompt was produced but a human must resolve a",
             "finding first; only `ready_to_render` may be dispatched as-is.", ""]
    for rid in args.diff_records:
        rec = by_id.get(rid)
        if not rec:
            continue
        lines += [
            "## %s — scene %s" % (rid, rec["scene_id"]), "",
            "- readiness: **%s**" % rec["readiness"]["state"],
            "- review reasons: %s" % (", ".join(rec["readiness"]["review_reasons"]) or "none"),
            "- historical prompt: **%d words**" % rec["historical_prompt_words"],
            "- v2 compiled prompt: **%d words**" % rec["word_count"],
            "- bindings rejected (not warranted by this shot): **%d**"
            % len([b for b in rec["binding_findings"] if b["status"] == "rejected"]),
            "- missing assets: %s"
            % (", ".join("`%s`" % m["requirement"] for m in rec["missing_assets"]) or "none"),
            "- lighting source: `%s`" % rec["lighting_source"],
            "- diagnostic narrative n-grams removed: **%d** (surviving: %d)"
            % (rec["diagnostic_narrative_ngrams_removed"],
               rec["diagnostic_narrative_ngrams_surviving"]),
            ""]
        if rec["errors"]:
            lines += ["Blocking errors:"] + ["  - `%s`" % e for e in rec["errors"]] + [""]
        if rec["binding_findings"]:
            lines += ["Binding findings:"]
            for b in rec["binding_findings"]:
                lines.append("  - %s — `%s`%s" % (b["status"], b["name"],
                             (" (%s)" % b.get("reason")) if b.get("reason") else ""))
            lines.append("")
        if rec["asset_findings"]:
            lines += ["Dependency-linked asset findings:"]
            for f in rec["asset_findings"]:
                lines.append("  - `%s` %s" % (f["asset_id"], f["reason"]))
            lines.append("")
        lines += ["### historical prompt", "", "```", rec_v2_source(records, rid), "```", "",
                  "### v2 compiled prompt", "", "```", rec["v2_prompt"], "```", "",
                  "### diff", "", "```diff",
                  C.unified_prompt_diff(rec_v2_source(records, rid), rec["v2_prompt"]),
                  "```", ""]
    (out / "prompt_diffs.md").write_text("\n".join(lines), encoding="utf-8")

    print(json.dumps(summary, indent=2))
    print("\nwrote:", out / "summary.json", out / "records.jsonl",
          out / "prompt_diffs.md", out / "library_review.json")
    return 0


def rec_v2_source(records, rid):
    for r in records:
        if r.get("record_id") == rid:
            return H.historical_prompt(r).strip()
    return ""


if __name__ == "__main__":
    raise SystemExit(main())
