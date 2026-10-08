"""
PART A.2 one-time recovery: re-checks videos from already-tracked
Sakleshpur/YouTube channels that were enumerated but filtered out,
against the PART A.1 expanded relevance_terms vocabulary. See
YouTubeCollector.recheck_relevance()'s docstring for why this can't be
a pure history recheck -- filtered-out video IDs were never persisted.

Idempotent: re-running finds the same "still not relevant" set again;
already-recovered videos are already in si_entities and get skipped.

Usage:
    python scripts/recheck_relevance_landmarks.py
"""

import sys

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from datetime import datetime, timezone

import yaml
from dotenv import load_dotenv

load_dotenv()

from social_intel.db import get_db
from social_intel.collectors.youtube import YouTubeCollector

LOCATION = "sakleshpur"
PLATFORM = "youtube"


def _now():
    return datetime.now(timezone.utc)


def load_relevance_terms() -> list[str]:
    with open("config/locations.yaml", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    for entry in config.get("locations", []):
        if entry["slug"] == LOCATION:
            platform_config = entry.get("platforms", {}).get(PLATFORM, {})
            discovery_queries = platform_config.get("discovery_queries", [])
            relevance_terms = platform_config.get("relevance_terms", [])
            return discovery_queries + relevance_terms
    raise ValueError(f"Location '{LOCATION}' not found in config/locations.yaml")


def main():
    db = get_db()
    relevance_terms = load_relevance_terms()
    run_id = f"si_{LOCATION}_{PLATFORM}_recheck_landmarks_{_now().strftime('%Y%m%dT%H%M%SZ')}"

    channels = list(db["si_channels"].find({
        "platform": PLATFORM, "location_tags": LOCATION, "tracking_status": "active",
    }))
    print(f"=== Recheck relevance (landmarks): {len(channels)} tracked channels, run_id={run_id} ===")

    # quota.record_usage() does a plain update_one against si_runs, no
    # upsert -- silently no-ops if this doc doesn't exist first. Without
    # this, quota.can_use()'s daily-cap aggregation never sees any of the
    # YouTube quota this script spends (see run_full_sentiment_rescoring.py
    # for the same fix applied to the Sarvam re-scoring pass).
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

    collector = YouTubeCollector()
    total_recovered = 0
    per_channel = []
    for channel in channels:
        recovered = collector.recheck_relevance(channel, run_id, relevance_terms)
        if recovered:
            per_channel.append((channel.get("channel_title", channel["_id"]), len(recovered)))
        total_recovered += len(recovered)

    db["si_runs"].update_one(
        {"_id": run_id}, {"$set": {"status": "completed", "completed_at": _now()}},
    )

    print(f"\n=== Recheck complete: {total_recovered} videos recovered across {len(channels)} channels ===")
    if per_channel:
        print("By channel:")
        for title, count in sorted(per_channel, key=lambda x: -x[1]):
            print(f"  {title}: {count}")
    print("\nNOTE: recovered entities have platform_ext.duration_seconds/is_short = None until "
          "scripts/backfill_duration.py is re-run.")


if __name__ == "__main__":
    main()
