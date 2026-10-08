"""
PART G live run: full re-categorization pass against ALL current
si_entities in scope, under the expanded 10-category taxonomy. Gated on
PART F's batching tests passing -- see plan Task 6/7. Overwrites every
entity's si_analysis doc in place (already upsert-by-target_id, so this
is safe to interrupt/resume -- re-running just re-overwrites).

Does NOT wait for backfill_channel_stats.py/recheck_relevance_landmarks.py
to finish -- runs against whatever si_entities currently holds, same
one-time-capture scoping as everything else in this brief.

Usage:
    python scripts/run_full_recategorization.py
"""

import sys

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from datetime import datetime, timezone

import yaml
from dotenv import load_dotenv

load_dotenv()

from social_intel.db import get_db
from social_intel.analysis.categorize import run_categorize_pass

LOCATION = "sakleshpur"
PLATFORM = "youtube"


def _now():
    return datetime.now(timezone.utc)


def load_categories() -> list[str]:
    with open("config/locations.yaml", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    for entry in config.get("locations", []):
        if entry["slug"] == LOCATION:
            return entry.get("categories", [])
    raise ValueError(f"Location '{LOCATION}' not found in config/locations.yaml")


def main():
    db = get_db()
    categories = load_categories()
    entities = list(db["si_entities"].find({"platform": PLATFORM, "location_tags": LOCATION}))
    run_id = f"si_{LOCATION}_{PLATFORM}_recategorize_{_now().strftime('%Y%m%dT%H%M%SZ')}"

    # quota.record_usage()/cost tracking does a plain update_one against
    # si_runs, no upsert -- silently no-ops if this doc doesn't exist
    # first. Kept consistent with recheck_relevance_landmarks.py and
    # run_full_sentiment_rescoring.py even though this pass is harmless
    # today only by accident (Sarvam isn't in CATEGORIZE_FALLBACK_CASCADE).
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

    print(f"=== Full re-categorization: {len(entities)} entities, categories={categories}, run_id={run_id} ===")
    result = run_categorize_pass(run_id, categories, entities=entities)
    print(f"\n=== Done: {result} ===")

    db["si_runs"].update_one(
        {"_id": run_id}, {"$set": {"status": "completed", "completed_at": _now()}},
    )

    counts = {}
    for doc in db["si_analysis"].find({"run_id": run_id, "analysis_target": "entity"}):
        cat = doc.get("category") or "(none/failed)"
        counts[cat] = counts.get(cat, 0) + 1
    print("\nCategory breakdown:")
    for cat in categories:
        print(f"  {cat}: {counts.get(cat, 0)}")
    if "(none/failed)" in counts:
        print(f"  (none/failed): {counts['(none/failed)']}")


if __name__ == "__main__":
    main()
