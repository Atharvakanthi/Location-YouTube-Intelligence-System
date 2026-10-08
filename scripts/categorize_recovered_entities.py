"""
One-off follow-up to Part A.2's recovery run: categorizes whichever
si_entities came from a recheck_landmarks recovery run and don't yet
have an si_analysis doc (recovered after Part G's full recategorization
pass already took its snapshot). Idempotent -- upsert-by-target_id,
safe to re-run.

Usage:
    python scripts/categorize_recovered_entities.py
"""

import sys

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import yaml
from dotenv import load_dotenv

load_dotenv()

from datetime import datetime, timezone

from social_intel.db import get_db
from social_intel.analysis.categorize import run_categorize_pass

LOCATION = "sakleshpur"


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
    recovered = [
        e for e in db["si_entities"].find({})
        if any("recheck_landmarks" in d.get("run_id", "") for d in e.get("discovered_by", []))
    ]
    needs_cat = []
    for e in recovered:
        doc = db["si_analysis"].find_one({"_id": f"{e['platform_id']}:themes"})
        if doc is None or doc.get("category") is None:
            needs_cat.append(e)
    print(f"Recovered entities: {len(recovered)}, needing categorization: {len(needs_cat)}")
    if not needs_cat:
        print("Nothing to do.")
        return

    categories = load_categories()
    run_id = f"si_{LOCATION}_youtube_recovery_categorize_{_now().strftime('%Y%m%dT%H%M%SZ')}"

    # quota.record_usage()/cost tracking does a plain update_one against
    # si_runs, no upsert -- silently no-ops if this doc doesn't exist
    # first. Kept consistent with run_full_recategorization.py and
    # recheck_relevance_landmarks.py even though this pass is harmless
    # today only by accident (Sarvam isn't in CATEGORIZE_FALLBACK_CASCADE).
    db["si_runs"].insert_one({
        "_id": run_id,
        "location": LOCATION,
        "platform": "youtube",
        "started_at": _now(),
        "completed_at": None,
        "status": "running",
        "stages_completed": [],
        "quota_used": {},
        "quota_cost_usd": 0.0,
        "failure_reason": None,
    })

    result = run_categorize_pass(run_id, categories, entities=needs_cat)
    print(result)

    db["si_runs"].update_one(
        {"_id": run_id}, {"$set": {"status": "completed", "completed_at": _now()}},
    )


if __name__ == "__main__":
    main()
