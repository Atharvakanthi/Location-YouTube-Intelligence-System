"""
Entrypoint. This is what the Windows Scheduled Task persistent worker
calls -- one invocation per (location, platform) pair, per schedule.

Usage:
    python run_pipeline.py --location sakleshpur --platform youtube
    python run_pipeline.py --location sakleshpur --platform youtube \
        --queries "Sakleshpur" "Sakaleshpura" "Sakleshpur homestay"

Reads location config from config/locations.yaml if --queries isn't
passed explicitly. Config supports per-platform query lists -- see
config/locations.yaml for the current shape.

"""

import sys

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import argparse
from datetime import datetime, timezone

import yaml
from dotenv import load_dotenv

load_dotenv()

from social_intel.db import get_db
from social_intel.pipeline.graph import build_graph
from social_intel.collectors.registry import SUPPORTED_PLATFORMS


def _now():
    return datetime.now(timezone.utc)


def make_run_id(location_slug: str, platform: str) -> str:
    ts = _now().strftime("%Y%m%dT%H%M%SZ")
    return f"si_{location_slug}_{platform}_{ts}"


def load_location_config(location_slug: str, platform: str) -> dict:
    with open("config/locations.yaml", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    for entry in config.get("locations", []):
        if entry["slug"] == location_slug:
            platform_config = entry.get("platforms", {}).get(platform, {})
            return {
                "discovery_queries": platform_config.get(
                    "discovery_queries", entry.get("discovery_queries", [location_slug])
                ),
                "relevance_terms": platform_config.get("relevance_terms", []),
                "staleness_days": platform_config.get(
                    "staleness_days", entry.get("staleness_days", 30)
                ),
                "categories": entry.get("categories", []),
            }
    raise ValueError(f"Location '{location_slug}' not found in config/locations.yaml")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--location", required=True, help="Location slug, e.g. 'sakleshpur'")
    parser.add_argument("--platform", default="youtube", choices=SUPPORTED_PLATFORMS)
    parser.add_argument("--queries", nargs="*", default=None,
                         help="Override discovery queries; otherwise pulled from config/locations.yaml")
    args = parser.parse_args()

    try:
        loc_config = load_location_config(args.location, args.platform)
    except ValueError as e:
        print(f"ERROR: {e}")
        sys.exit(1)

    queries = args.queries if args.queries else loc_config["discovery_queries"]
    relevance_terms = loc_config["relevance_terms"]
    staleness_days = loc_config["staleness_days"]
    categories = loc_config["categories"]

    run_id = make_run_id(args.location, args.platform)
    db = get_db()
    db["si_runs"].insert_one({
        "_id": run_id,
        "location": args.location,
        "platform": args.platform,
        "started_at": _now(),
        "completed_at": None,
        "status": "running",
        "stages_completed": [],
        "quota_used": {},
        "quota_cost_usd": 0.0,
        "failure_reason": None,
    })

    print(f"=== Starting run {run_id} for '{args.location}' on {args.platform} ===")

    graph = build_graph()
    initial_state = {
        "run_id": run_id,
        "location": args.location,
        "platform": args.platform,
        "discovery_queries": queries,
        "relevance_terms": relevance_terms,
        "staleness_days": staleness_days,
        "categories": categories,
        "channels": [],
        "new_entities": [],
        "entity_platform_ids": [],
        "errors": [],
    }

    try:
        graph.invoke(initial_state)
    except Exception as e:
        print(f"FATAL: pipeline failed: {e}")
        db["si_runs"].update_one(
            {"_id": run_id},
            {"$set": {"status": "failed", "failure_reason": str(e), "completed_at": _now()}},
        )
        raise


if __name__ == "__main__":
    main()
