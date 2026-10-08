"""
One-off backfill for Sakleshpur entities orphaned by crashed/stuck
pipeline runs (si_sakleshpur_youtube_20260810T163036Z's '_id' KeyError,
the stuck verify_*_test runs, part of 20260808T163630Z's crash, etc.):
entities that got WRITTEN to si_entities but whose discovering run(s)
never reached fetch_comments, so they never had a single comment
fetched. Also catches up the small residual of entities missed by
snapshot_stats despite being currently retrievable (as opposed to
genuinely deleted/private, which this script leaves alone). Mirrors
categorize_recovered_entities.py's pattern -- idempotent, targets are
re-derived fresh from the DB at run time (never a hardcoded ID list),
safe to re-run.

Idempotency mechanism: fetch_comments()/snapshot_stats() don't push a
discovered_by entry on their own (unlike enumerate, which is how a
"has this run touched this entity" check normally works) -- so after
processing each orphan, this script pushes one itself
(method="backfill_comments_recovered") and marks this run's own
stages_completed accordingly. A second run of this script will then
correctly see these entities as already attempted and skip them,
matching every other stage's "was this genuinely attempted" semantics
used by the Part C audit.

Usage:
    python scripts/backfill_comments_recovered_entities.py
"""

import sys

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import time
from datetime import datetime, timezone

from dotenv import load_dotenv

load_dotenv()

from social_intel.db import get_db
from social_intel.collectors.registry import build_collector
from social_intel.analysis.language_id import run_language_id_pass
from social_intel.analysis.sentiment import run_sentiment_pass

LOCATION = "sakleshpur"
PLATFORM = "youtube"


def _now():
    return datetime.now(timezone.utc)


def _discovering_run_reached(entity: dict, stage: str, runs_by_id: dict) -> bool:
    for d in entity.get("discovered_by", []):
        run = runs_by_id.get(d.get("run_id"))
        if run and stage in (run.get("stages_completed") or []):
            return True
    return False


def find_comment_fetch_orphans(db, runs_by_id: dict) -> list[dict]:
    """Relevant, non-off-topic entities whose discovering run(s) never
    reached fetch_comments -- see Part C's audit. Uncategorized
    entities (unknown relevance) are excluded, matching the audit."""
    entities = list(db["si_entities"].find({"platform": PLATFORM, "location_tags": LOCATION}))
    analysis_by_pid = {
        a["target_id"]: a for a in db["si_analysis"].find({"analysis_target": "entity"})
    }

    orphans = []
    for e in entities:
        if _discovering_run_reached(e, "fetch_comments", runs_by_id):
            continue
        analysis = analysis_by_pid.get(e["platform_id"])
        if analysis is None or analysis.get("category") == "off_topic":
            continue
        orphans.append(e)
    return orphans


def find_missing_snapshot_entities(db) -> list[dict]:
    entities = list(db["si_entities"].find({"platform": PLATFORM, "location_tags": LOCATION}))
    snapshotted_ids = {s["platform_id"] for s in db["si_stat_snapshots"].find({})}
    return [e for e in entities if e["platform_id"] not in snapshotted_ids]


def main():
    db = get_db()
    runs_by_id = {r["_id"]: r for r in db["si_runs"].find({})}

    orphans = find_comment_fetch_orphans(db, runs_by_id)
    snapshot_gap_entities = find_missing_snapshot_entities(db)
    print(f"comments-fetch orphans found: {len(orphans)}")
    print(f"entities still missing a stats snapshot: {len(snapshot_gap_entities)}")

    if not orphans and not snapshot_gap_entities:
        print("Nothing to do.")
        return

    run_id = f"si_{LOCATION}_youtube_recovery_comments_{_now().strftime('%Y%m%dT%H%M%SZ')}"
    db["si_runs"].insert_one({
        "_id": run_id,
        "location": LOCATION,
        "platform": PLATFORM,
        "started_at": _now(),
        "completed_at": None,
        "status": "running",
        "stages_completed": [],
        "quota_used": {},
        "quota_cost_usd": 0.0,
        "failure_reason": None,
    })

    collector = build_collector(PLATFORM)
    stages_done = []

    # --- catch up entities missing a snapshot despite being retrievable ---
    if snapshot_gap_entities:
        ids = [e["platform_id"] for e in snapshot_gap_entities]
        collector.snapshot_stats(ids, run_id)
        stages_done.append("snapshot_stats")

    # --- fetch_comments for the real orphan set, then mark each one
    # touched so a re-run of this script (or a future audit) sees it
    # as genuinely attempted, not still orphaned ---
    entities_coll = db["si_entities"]
    stage_start = time.monotonic()
    BATCH_SIZE = 50
    for batch_start in range(0, len(orphans), BATCH_SIZE):
        batch = orphans[batch_start:batch_start + BATCH_SIZE]
        with entities_coll.batch_write():
            for offset, e in enumerate(batch):
                i = batch_start + offset
                collector.fetch_comments(e["platform_id"], run_id)
                entities_coll.update_one(
                    {"_id": e["_id"]},
                    {"$push": {"discovered_by": {
                        "run_id": run_id,
                        "method": "backfill_comments_recovered",
                        "query": None,
                        "location": LOCATION,
                        "discovered_at": _now(),
                    }}},
                )
                if (i + 1) % 50 == 0:
                    elapsed = time.monotonic() - stage_start
                    print(f"[backfill] progress: {i + 1}/{len(orphans)} entities processed, "
                          f"{elapsed:.0f}s elapsed", flush=True)
    if orphans:
        stages_done.append("fetch_comments")

    lang_result = run_language_id_pass(run_id)
    stages_done.append("detect_language")
    sentiment_result = run_sentiment_pass(run_id)
    stages_done.append("sentiment")

    run_doc = db["si_runs"].find_one({"_id": run_id})
    db["si_runs"].update_one(
        {"_id": run_id},
        {"$set": {"status": "completed", "completed_at": _now(), "stages_completed": stages_done}},
    )

    # --- report ---
    comments_added = lang_result.get("total", 0)
    print()
    print(f"=== Backfill {run_id} complete ===")
    print(f"Comments-fetch orphans processed: {len(orphans)}")
    print(f"Snapshot-gap entities processed: {len(snapshot_gap_entities)}")
    print(f"Comments added (language-classified this run): {comments_added}")
    print(f"Sentiment: {sentiment_result.get('written', 0)} scored, "
          f"{sentiment_result.get('thin_count', 0)} thin-flagged")
    print(f"quota_used: {run_doc.get('quota_used')}")
    print(f"quota_cost_usd: {run_doc.get('quota_cost_usd')}")


if __name__ == "__main__":
    main()
