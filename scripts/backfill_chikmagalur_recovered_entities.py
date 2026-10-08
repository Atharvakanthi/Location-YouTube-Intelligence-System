"""
One-off backfill for Chikmagalur entities orphaned by crashed/stuck
pipeline runs (si_chikmagalur_youtube_20260813T140350Z's disk I/O
crash after snapshot_stats, si_chikmagalur_youtube_20260813T164404Z
killed mid-sentiment): unlike Sakleshpur's recovery (which only needed
fetch_comments -> sentiment catch-up, since categorization already
existed), Chikmagalur never got a single theme pass, so this covers the
FULL chain: theme (categorize) -> fetch_comments -> detect_language ->
sentiment.

Sequencing matters: the never-comment-fetched entities are currently
ALL uncategorized, so relevance can't be known yet. Categorizing first
(Phase 1) means some fraction resolve to off_topic and get correctly
excluded from fetch_comments (Phase 2/3), instead of wasting YouTube/
Sarvam quota fetching+scoring content that gets thrown away anyway.

  Phase 1: categorize every entity with no si_analysis doc (or no
           category set) yet. Mirrors categorize_recovered_entities.py's
           pattern, generalized from its recheck_landmarks-specific
           targeting to a plain "needs categorization" query.
  Phase 2: re-derive the fetch_comments target set AFTER Phase 1 --
           relevant (non-off-topic) entities whose discovering run(s)
           never reached fetch_comments. Mirrors
           backfill_comments_recovered_entities.py's fetch_comments
           pattern (batch_write, push a discovered_by entry per entity
           so a re-run/audit sees it as genuinely attempted).
  Phase 3: detect_language + sentiment catch-up, covering both this
           run's newly-fetched comments AND the pre-existing orphaned
           comments from run 1 / run 2 that were fetched but never
           processed. run_language_id_pass() is called once per
           source run_id (it already self-filters to lang_detected=None
           for that run_id, so it's naturally idempotent). Sentiment
           targets are re-derived fresh (comments with no
           analysis_target="comment" doc yet) and passed explicitly to
           run_sentiment_pass(), since that function does not filter
           "already scored" on its own when given a run_id.

Idempotency: every phase re-derives its target set fresh from the DB at
run time (never a hardcoded ID list) and is safe to re-run -- a second
run should find ~0 remaining work at every phase.

Usage:
    python scripts/backfill_chikmagalur_recovered_entities.py
"""

import sys

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import time
from collections import Counter
from datetime import datetime, timezone

import yaml
from dotenv import load_dotenv

load_dotenv()

from social_intel.db import get_db
from social_intel.collectors.registry import build_collector
from social_intel.analysis.categorize import run_categorize_pass
from social_intel.analysis.language_id import run_language_id_pass
from social_intel.analysis.sentiment import run_sentiment_pass

LOCATION = "chikmagalur"
PLATFORM = "youtube"


def _now():
    return datetime.now(timezone.utc)


def _new_run(suffix: str) -> str:
    run_id = f"si_{LOCATION}_youtube_recovery_{suffix}_{_now().strftime('%Y%m%dT%H%M%SZ')}"
    db = get_db()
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
    return run_id


def _complete_run(run_id: str, stages_completed: list[str]) -> None:
    db = get_db()
    db["si_runs"].update_one(
        {"_id": run_id},
        {"$set": {"status": "completed", "completed_at": _now(), "stages_completed": stages_completed}},
    )


def load_categories() -> list[str]:
    with open("config/locations.yaml", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    for entry in config.get("locations", []):
        if entry["slug"] == LOCATION:
            return entry.get("categories", [])
    raise ValueError(f"Location '{LOCATION}' not found in config/locations.yaml")


def location_entities(db) -> list[dict]:
    return list(db["si_entities"].find({"platform": PLATFORM, "location_tags": LOCATION}))


def entity_analysis_by_pid(db) -> dict:
    return {a["target_id"]: a for a in db["si_analysis"].find({"analysis_target": "entity"})}


# ---------------------------------------------------------------------
# Phase 1: categorize everything that's never been categorized
# ---------------------------------------------------------------------

def phase1_categorize(db) -> str | None:
    entities = location_entities(db)
    analysis_by_pid = entity_analysis_by_pid(db)
    needs_cat = [e for e in entities if analysis_by_pid.get(e["platform_id"], {}).get("category") is None]

    print(f"[Phase 1] entities: {len(entities)}, needing categorization: {len(needs_cat)}")
    if not needs_cat:
        print("[Phase 1] Nothing to do.")
        return None

    categories = load_categories()
    run_id = _new_run("categorize")
    result = run_categorize_pass(run_id, categories, entities=needs_cat)

    # Mark each categorized entity as touched by this recovery run so a
    # re-run's "discovering run reached theme" check sees it as
    # genuinely attempted -- matches backfill_comments_recovered_entities.py's
    # convention for fetch_comments.
    entities_coll = db["si_entities"]
    BATCH_SIZE = 200
    for batch_start in range(0, len(needs_cat), BATCH_SIZE):
        batch = needs_cat[batch_start:batch_start + BATCH_SIZE]
        with entities_coll.batch_write():
            for e in batch:
                entities_coll.update_one(
                    {"_id": e["_id"]},
                    {"$push": {"discovered_by": {
                        "run_id": run_id,
                        "method": "backfill_categorize_recovered",
                        "query": None,
                        "location": LOCATION,
                        "discovered_at": _now(),
                    }}},
                )
    _complete_run(run_id, ["theme"])

    print(f"[Phase 1] run {run_id}: {result}")
    return run_id


# ---------------------------------------------------------------------
# Phase 2: re-derive the fetch_comments target set after categorization
# ---------------------------------------------------------------------

def _discovering_run_reached(entity: dict, stage: str, runs_by_id: dict) -> bool:
    for d in entity.get("discovered_by", []):
        run = runs_by_id.get(d.get("run_id"))
        if run and stage in (run.get("stages_completed") or []):
            return True
    return False


def phase2_rederive_fetch_targets(db) -> list[dict]:
    runs_by_id = {r["_id"]: r for r in db["si_runs"].find({})}
    entities = location_entities(db)
    analysis_by_pid = entity_analysis_by_pid(db)

    never_fetched = [e for e in entities if not _discovering_run_reached(e, "fetch_comments", runs_by_id)]
    off_topic = [e for e in never_fetched if analysis_by_pid.get(e["platform_id"], {}).get("category") == "off_topic"]
    relevant = [e for e in never_fetched if analysis_by_pid.get(e["platform_id"], {}).get("category") not in (None, "off_topic")]
    still_uncategorized = [e for e in never_fetched if analysis_by_pid.get(e["platform_id"]) is None
                            or analysis_by_pid.get(e["platform_id"], {}).get("category") is None]

    print(f"[Phase 2] never-comment-fetched entities: {len(never_fetched)}")
    print(f"[Phase 2]   off_topic (correctly excluded): {len(off_topic)}")
    print(f"[Phase 2]   relevant (proceeding to fetch): {len(relevant)}")
    print(f"[Phase 2]   still uncategorized (unexpected post-Phase-1): {len(still_uncategorized)}")
    return relevant


# ---------------------------------------------------------------------
# Phase 3a: fetch_comments for the correctly-scoped relevant set
# ---------------------------------------------------------------------

def phase3a_fetch_comments(db, orphans: list[dict]) -> str | None:
    if not orphans:
        print("[Phase 3a] Nothing to fetch.")
        return None

    run_id = _new_run("comments")
    collector = build_collector(PLATFORM)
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
                    print(f"[Phase 3a] progress: {i + 1}/{len(orphans)} entities processed, "
                          f"{elapsed:.0f}s elapsed", flush=True)
    _complete_run(run_id, ["fetch_comments"])
    print(f"[Phase 3a] run {run_id}: fetch_comments done for {len(orphans)} entities")
    return run_id


# ---------------------------------------------------------------------
# Phase 3b: detect_language catch-up (self-filtering, per source run_id)
# ---------------------------------------------------------------------

def phase3b_detect_language(db, extra_run_id: str | None) -> None:
    entity_pids = {e["platform_id"] for e in location_entities(db)}
    comments = [c for c in db["si_comments"].find({}) if c.get("platform_id") in entity_pids]
    pending_run_ids = sorted({c["run_id"] for c in comments if c.get("lang_detected") is None})
    print(f"[Phase 3b] comments pending language detection, by source run_id: "
          f"{dict(Counter(c['run_id'] for c in comments if c.get('lang_detected') is None))}")
    for rid in pending_run_ids:
        run_language_id_pass(rid)


# ---------------------------------------------------------------------
# Phase 3c: sentiment catch-up (fresh target set, explicit comments list)
# ---------------------------------------------------------------------

def phase3c_sentiment(db) -> None:
    entity_pids = {e["platform_id"] for e in location_entities(db)}
    comments = [c for c in db["si_comments"].find({}) if c.get("platform_id") in entity_pids]
    scored_ids = {a["target_id"] for a in db["si_analysis"].find({"analysis_target": "comment"})}
    unscored = [c for c in comments if c["comment_id"] not in scored_ids]

    print(f"[Phase 3c] comments still needing sentiment: {len(unscored)} of {len(comments)}")
    if not unscored:
        print("[Phase 3c] Nothing to do.")
        return

    run_id = _new_run("sentiment")
    result = run_sentiment_pass(run_id, comments=unscored)
    _complete_run(run_id, ["sentiment"])
    print(f"[Phase 3c] run {run_id}: {result}")


def main():
    db = get_db()

    print("=" * 70)
    print("PHASE 1: categorize")
    print("=" * 70)
    phase1_categorize(db)

    print()
    print("=" * 70)
    print("PHASE 2: re-derive fetch_comments target set")
    print("=" * 70)
    relevant = phase2_rederive_fetch_targets(db)

    print()
    print("=" * 70)
    print("PHASE 3a: fetch_comments")
    print("=" * 70)
    fetch_run_id = phase3a_fetch_comments(db, relevant)

    print()
    print("=" * 70)
    print("PHASE 3b: detect_language catch-up")
    print("=" * 70)
    phase3b_detect_language(db, fetch_run_id)

    print()
    print("=" * 70)
    print("PHASE 3c: sentiment catch-up")
    print("=" * 70)
    phase3c_sentiment(db)


if __name__ == "__main__":
    main()
