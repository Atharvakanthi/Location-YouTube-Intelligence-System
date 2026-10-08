"""
Re-categorize a location's entities that have no si_analysis doc yet or
whose doc is thin-flagged (LLM providers failed when they were first
categorized). Entities with a good (non-thin) category are left alone.
Overwrites in place (si_analysis is upsert-by-target_id). Fails fast if
no provider keys are loaded in this process.

Usage:
    python scripts/recategorize_thin_entities.py --location auroville
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

import yaml

from social_intel.db import get_db
from social_intel.analysis.categorize import run_categorize_pass
from social_intel.analysis.llm_clients import (
    assert_cascade_configured, SENTIMENT_CASCADE, CATEGORIZE_FALLBACK_CASCADE, ACCOUNTS,
)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--location", required=True)
    ap.add_argument("--platform", default="youtube")
    ap.add_argument("--run-id", default=None, help="provenance label written onto the analysis docs; "
                    "defaults to the location's most recent run")
    ap.add_argument("--only-missing-category", action="store_true",
                    help="skip entities that DO have a category but are thin-flagged -- e.g. off_topic "
                         "labels, which are thin by design (unconfirmed), not failures")
    args = ap.parse_args()

    assert_cascade_configured(SENTIMENT_CASCADE, "SENTIMENT_CASCADE")
    print(f"providers loaded: groq={len(ACCOUNTS.get('groq', []))} "
          f"fallback_cascade={len(CATEGORIZE_FALLBACK_CASCADE)}", flush=True)

    db = get_db()
    with open("config/locations.yaml", encoding="utf-8") as f:
        categories = next(e["categories"] for e in yaml.safe_load(f)["locations"] if e["slug"] == args.location)
    run_id = args.run_id or sorted(
        (r for r in db["si_runs"].find({"location": args.location, "platform": args.platform})),
        key=lambda r: str(r["started_at"]))[-1]["_id"]

    analysis = {a["target_id"]: a for a in db["si_analysis"].find({"analysis_target": "entity"})}
    todo = [e for e in db["si_entities"].find({"location_tags": args.location, "platform": args.platform})
            if (analysis.get(e["platform_id"]) is None
                or not analysis[e["platform_id"]].get("category")
                or (analysis[e["platform_id"]].get("thin_flag") and not args.only_missing_category))]
    print(f"re-categorizing {len(todo)} entities (run_id label {run_id})", flush=True)
    result = run_categorize_pass(run_id, categories, entities=todo)
    print(result)
    still = sum(1 for e in todo if (db["si_analysis"].find_one({"_id": f"{e['platform_id']}:themes"}) or {}).get("thin_flag", True))
    print(f"still thin/missing after pass: {still} of {len(todo)}")


if __name__ == "__main__":
    main()
