"""
Bounded comment/reply backfill for Chikmagalur's EXISTING entities,
using the corrected fetch_comments() (uncapped pagination + real reply
capture, added in social_intel/collectors/youtube.py). Entities
discovered under the OLD 100-cap/no-reply-capture behavior need their
comments re-fetched to actually catch up -- this is a real backfill of
already-collected data, not just "new discoveries get the new
behavior for free."

Explicitly bounded, NOT meant to reach 100% completion in one pass:
stops after either QUOTA_CAP_UNITS general-bucket quota units are spent
on THIS backfill specifically, or TIME_CAP_SECONDS of wall-clock time,
whichever comes first. No persisted cursor -- a follow-up pass
re-walks entities in the same priority order from the start; already
caught-up videos are cheap to re-touch (one page-1 call, mostly
$setOnInsert no-ops for comments already on record).

Priority order: entities with existing comments first (highest view
count first) -- these are the ones a re-fetch actually helps (catching
truncation beyond the old 100-cap, and fetching replies for the first
time ever, since replies were never captured at all before this
change). Entities with zero comments on record are processed last --
lower marginal value, most are likely already-correct
disabled/genuinely-empty.

Usage:
    python scripts/backfill_chikmagalur_comment_replies.py
"""

import sys
import time
from datetime import datetime, timezone

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv

load_dotenv()

from social_intel.db import get_db
from social_intel.collectors.registry import build_collector
from social_intel.analysis.language_id import run_language_id_pass
from social_intel.analysis.sentiment import run_sentiment_pass

LOCATION = "chikmagalur"
PLATFORM = "youtube"

QUOTA_CAP_UNITS = 3000
TIME_CAP_SECONDS = 90 * 60
CHECK_STOP_EVERY_N_ENTITIES = 20      # how often to check the caps -- balances overshoot vs. query overhead
PROGRESS_EVERY_N_ENTITIES = 500
PROGRESS_EVERY_SECONDS = 600


def _now():
    return datetime.now(timezone.utc)


def _general_quota_used(db, run_id: str) -> int:
    run = db["si_runs"].find_one({"_id": run_id})
    quota_used = (run or {}).get("quota_used", {}) if run else {}
    return sum(v for k, v in quota_used.items() if k.startswith("youtube__general"))


def _rank_entities(entities: list[dict], comment_pids: set[str], snapshots: dict[str, dict]) -> list[dict]:
    def sort_key(e):
        pid = e["platform_id"]
        has_comments = pid in comment_pids
        views = snapshots.get(pid, {}).get("view_count", 0) or 0
        return (0 if has_comments else 1, -views)
    return sorted(entities, key=sort_key)


def main():
    db = get_db()
    entities = list(db["si_entities"].find({"location_tags": LOCATION, "platform": PLATFORM}))
    entity_pids = [e["platform_id"] for e in entities]
    print(f"=== Comment/reply backfill: {len(entities)} tracked {LOCATION}/{PLATFORM} entities ===")
    print(f"Caps: {QUOTA_CAP_UNITS} general-bucket quota units OR {TIME_CAP_SECONDS/60:.0f} min wall-clock, "
          "whichever comes first.")

    comment_pids = {c["platform_id"] for c in db["si_comments"].find({}) if c["platform_id"] in set(entity_pids)}
    snapshots = {s["platform_id"]: s for s in db["si_stat_snapshots"].find({})}
    ranked = _rank_entities(entities, comment_pids, snapshots)

    n_top_level_before = sum(
        1 for c in db["si_comments"].find({}) if c["platform_id"] in set(entity_pids) and not c.get("is_reply")
    )
    n_replies_before = sum(
        1 for c in db["si_comments"].find({}) if c["platform_id"] in set(entity_pids) and c.get("is_reply")
    )
    print(f"Before: {n_top_level_before} top-level comments, {n_replies_before} replies on record.")

    run_id = f"si_{LOCATION}_{PLATFORM}_comment_reply_backfill_{_now().strftime('%Y%m%dT%H%M%SZ')}"
    db["si_runs"].insert_one({
        "_id": run_id, "location": LOCATION, "platform": PLATFORM, "started_at": _now(),
        "completed_at": None, "status": "running", "stages_completed": [],
        "quota_used": {}, "quota_cost_usd": 0.0, "failure_reason": None,
    })

    collector = build_collector(PLATFORM)
    start_time = time.monotonic()
    last_progress_time = start_time
    last_progress_count = 0
    stop_reason = None
    n_processed = 0

    for i, e in enumerate(ranked):
        collector.fetch_comments(e["platform_id"], run_id)
        n_processed = i + 1

        if n_processed % CHECK_STOP_EVERY_N_ENTITIES == 0:
            elapsed = time.monotonic() - start_time
            quota_used = _general_quota_used(db, run_id)
            if quota_used >= QUOTA_CAP_UNITS:
                stop_reason = f"quota cap reached ({quota_used} >= {QUOTA_CAP_UNITS} units)"
                break
            if elapsed >= TIME_CAP_SECONDS:
                stop_reason = f"time cap reached ({elapsed/60:.1f} >= {TIME_CAP_SECONDS/60:.0f} min)"
                break

        elapsed = time.monotonic() - start_time
        if n_processed - last_progress_count >= PROGRESS_EVERY_N_ENTITIES or \
                elapsed - (last_progress_time - start_time) >= PROGRESS_EVERY_SECONDS:
            quota_used = _general_quota_used(db, run_id)
            print(f"[backfill] progress: {n_processed}/{len(ranked)} entities processed, "
                  f"{elapsed/60:.1f} min elapsed, {quota_used} quota units used so far.", flush=True)
            last_progress_time = time.monotonic()
            last_progress_count = n_processed

    else:
        stop_reason = f"all {len(ranked)} entities processed"

    elapsed_total = time.monotonic() - start_time
    quota_used_total = _general_quota_used(db, run_id)

    print(f"\n[backfill] stopped: {stop_reason}")
    print(f"[backfill] {n_processed} of {len(ranked)} entities processed "
          f"({len(ranked) - n_processed} remaining), {elapsed_total/60:.1f} min elapsed, "
          f"{quota_used_total} general-bucket quota units used.")

    # Language ID + sentiment for whatever this pass newly collected --
    # same downstream stages the main pipeline runs, scoped to this
    # run_id so replies get scored identically to top-level comments
    # (see tests/test_replies_flow_through_pipeline.py).
    lang_result = run_language_id_pass(run_id)
    sentiment_result = run_sentiment_pass(run_id)

    db["si_runs"].update_one(
        {"_id": run_id},
        {"$set": {"status": "completed", "completed_at": _now(),
                   "stages_completed": ["fetch_comments", "detect_language", "sentiment"]}},
    )

    n_top_level_after = sum(
        1 for c in db["si_comments"].find({}) if c["platform_id"] in set(entity_pids) and not c.get("is_reply")
    )
    n_replies_after = sum(
        1 for c in db["si_comments"].find({}) if c["platform_id"] in set(entity_pids) and c.get("is_reply")
    )

    print(f"\n=== Backfill pass complete (run_id={run_id}) ===")
    print(f"Top-level comments: {n_top_level_before} -> {n_top_level_after} "
          f"(+{n_top_level_after - n_top_level_before})")
    print(f"Replies: {n_replies_before} -> {n_replies_after} (+{n_replies_after - n_replies_before})")
    print(f"Language ID pass: {lang_result}")
    print(f"Sentiment pass written: {sentiment_result.get('written')}")

    if n_processed and n_processed < len(ranked):
        remaining = len(ranked) - n_processed
        rate_per_entity_quota = quota_used_total / n_processed if n_processed else 0
        rate_per_entity_seconds = elapsed_total / n_processed if n_processed else 0
        est_remaining_quota = round(remaining * rate_per_entity_quota)
        est_remaining_minutes = round(remaining * rate_per_entity_seconds / 60, 1)
        print(f"\nEstimate for the remaining {remaining} entities at the observed per-entity rate: "
              f"~{est_remaining_quota} quota units, ~{est_remaining_minutes} min wall-clock "
              f"(i.e. ~{max(1, round(est_remaining_quota / QUOTA_CAP_UNITS))} more pass(es) at this cap, "
              f"or ~{max(1, round(est_remaining_minutes / (TIME_CAP_SECONDS/60)))} more pass(es) at this "
              "time cap).")


if __name__ == "__main__":
    main()
