"""
PART D recovery run: re-derives and re-scores the exact set of Coorg
records that came back thin-flagged from run si_coorg_youtube_
20260819T074614Z's manual completion pass (see llm_clients.
assert_cascade_configured()'s docstring for the incident writeup --
that process never had provider keys loaded, so 50,020 sentiment +
4,101 categorize records got thin-flagged with zero live API calls
ever attempted).

Set is re-derived FRESH from si_analysis (thin_flag=True, run_id=that
run, split by analysis_target), never hardcoded IDs, per PART D.1.
Only that run's thin-flagged records are touched -- si_coorg_youtube_
20260817T184521Z's 689 thin entities are a separate, unrelated, much
smaller set (legitimate cascade exhaustion under working providers,
not this incident) and are deliberately left alone.

Overwrites si_analysis docs in place (already upsert-by-target_id).
Categorize runs first (much smaller set, ~4,101 entities) so its
result is visible quickly; sentiment (~50,020 comments) runs after.

Usage:
    python scripts/recover_coorg_thin_flagged.py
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
from social_intel.analysis.sentiment import run_sentiment_pass
from social_intel.analysis.llm_clients import assert_cascade_configured, SENTIMENT_CASCADE, ACCOUNTS
from social_intel.analysis.llm_clients import CATEGORIZE_FALLBACK_CASCADE

AFFECTED_RUN_ID = "si_coorg_youtube_20260819T074614Z"
LOCATION = "coorg"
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
    # Fail fast (not silently thin-flag everything again) if this
    # process's environment doesn't actually have provider keys loaded --
    # exactly the guard that would have caught the original incident.
    assert_cascade_configured(SENTIMENT_CASCADE, "SENTIMENT_CASCADE")
    if not ACCOUNTS.get("groq") and not CATEGORIZE_FALLBACK_CASCADE:
        raise RuntimeError("No Groq account and empty CATEGORIZE_FALLBACK_CASCADE -- environment not loaded.")

    db = get_db()

    thin_entity_ids = {
        d["target_id"] for d in db["si_analysis"].find({
            "run_id": AFFECTED_RUN_ID, "thin_flag": True, "analysis_target": "entity",
        })
    }
    thin_comment_ids = {
        d["target_id"] for d in db["si_analysis"].find({
            "run_id": AFFECTED_RUN_ID, "thin_flag": True, "analysis_target": "comment",
        })
    }
    print(f"Re-derived from DB: {len(thin_entity_ids)} thin entities, "
          f"{len(thin_comment_ids)} thin comments for run {AFFECTED_RUN_ID}")

    all_run_entities = list(db["si_entities"].find({"discovered_by.run_id": AFFECTED_RUN_ID}))
    entities = [e for e in all_run_entities if e["platform_id"] in thin_entity_ids]
    print(f"Matched {len(entities)}/{len(thin_entity_ids)} thin entities to si_entities docs")

    all_run_comments = list(db["si_comments"].find({"run_id": AFFECTED_RUN_ID}))
    comments = [c for c in all_run_comments if c["comment_id"] in thin_comment_ids]
    print(f"Matched {len(comments)}/{len(thin_comment_ids)} thin comments to si_comments docs")

    categories = load_categories()

    if entities:
        print(f"\n=== Re-categorizing {len(entities)} entities (run_id={AFFECTED_RUN_ID}) ===")
        cat_result = run_categorize_pass(AFFECTED_RUN_ID, categories, entities=entities)
        print(f"=== Categorize done: {cat_result} ===")
    else:
        cat_result = {"written": 0, "thin_count": 0}

    if comments:
        print(f"\n=== Re-scoring sentiment for {len(comments)} comments (run_id={AFFECTED_RUN_ID}) ===")
        sent_result = run_sentiment_pass(AFFECTED_RUN_ID, comments=comments)
        print(f"=== Sentiment done: {sent_result} ===")
    else:
        sent_result = {"written": 0, "thin_count": 0}

    still_thin_entities = db["si_analysis"].count_documents({
        "run_id": AFFECTED_RUN_ID, "thin_flag": True, "analysis_target": "entity",
    })
    still_thin_comments = db["si_analysis"].count_documents({
        "run_id": AFFECTED_RUN_ID, "thin_flag": True, "analysis_target": "comment",
    })

    print("\n=== PART D recovery summary ===")
    print(f"Entities:  {len(thin_entity_ids)} thin before -> {still_thin_entities} thin after "
          f"({len(thin_entity_ids) - still_thin_entities} recovered)")
    print(f"Comments:  {len(thin_comment_ids)} thin before -> {still_thin_comments} thin after "
          f"({len(thin_comment_ids) - still_thin_comments} recovered)")


if __name__ == "__main__":
    main()
