"""
One pipeline pass that advances channel-history backfill WITHOUT fetching
comments or scoring sentiment: discover -> enumerate -> snapshot_stats ->
theme (category only) -> package_output.

Why: a location's first run only walks part of each full-tier channel's
history, and generate_reports.py refuses to report until every full-tier
channel is history_complete (see pipeline/readiness.py). Each normal run
advances that backfill but also fetches comments and runs the sentiment
LLM cascade. For locations whose reports need only volume/engagement
metrics (e.g. --report-type timeseries), those stages are wasted quota
and LLM spend. This calls the same node functions as the real graph, so
behaviour (relevance filter, budget tiers, quota accounting) is
identical -- it just leaves three stages out. Entities enumerated here
therefore have NO comments; run the normal pipeline later if comments
are ever wanted for them.

Usage (repeat until the gate passes):
    python scripts/run_backfill_without_comments.py --location auroville

Finishing a few very large channels in one go (the normal per-channel,
per-run depth cap is 300 videos, a quota guard, not a YouTube limit --
walking costs ~1 quota unit per 50 videos):
    python scripts/run_backfill_without_comments.py --location pondicherry         --max-per-channel 20000 --skip-categorize
then categorize the new videos separately:
    python scripts/recategorize_thin_entities.py --location pondicherry --only-missing-category
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

from run_pipeline import load_location_config, make_run_id, _now
from social_intel.db import get_db
from social_intel.pipeline.graph import (
    discover_node, enumerate_node, snapshot_node, theme_node, package_output_node,
)
from social_intel.pipeline.readiness import check_full_tier_backfill_gate


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--location", required=True)
    parser.add_argument("--platform", default="youtube")
    parser.add_argument("--max-per-channel", type=int, default=None,
                        help="override the full-tier per-channel per-run depth cap (default: collector's 300)")
    parser.add_argument("--skip-categorize", action="store_true",
                        help="skip the theme/categorize stage (run recategorize_thin_entities.py afterwards)")
    args = parser.parse_args()
    if args.max_per_channel:
        from social_intel.collectors import youtube as _yt
        _yt.BUDGET_TIER_CAPS["full"] = args.max_per_channel
        print(f"full-tier per-channel depth cap raised to {args.max_per_channel}", flush=True)

    cfg = load_location_config(args.location, args.platform)
    db = get_db()
    run_id = make_run_id(f"{args.location}_nocomments", args.platform)
    db["si_runs"].insert_one({
        "_id": run_id, "location": args.location, "platform": args.platform,
        "started_at": _now(), "completed_at": None, "status": "running",
        "stages_completed": [], "quota_used": {}, "quota_cost_usd": 0.0, "failure_reason": None,
    })
    print(f"=== {run_id}: backfill without comments/sentiment ===", flush=True)

    state = {
        "run_id": run_id, "location": args.location, "platform": args.platform,
        "discovery_queries": cfg["discovery_queries"], "relevance_terms": cfg["relevance_terms"],
        "staleness_days": cfg["staleness_days"], "categories": cfg["categories"],
        "channels": [], "new_entities": [], "entity_platform_ids": [], "errors": [],
    }
    try:
        nodes = [discover_node, enumerate_node, snapshot_node]
        if not args.skip_categorize:
            nodes.append(theme_node)
        nodes.append(package_output_node)
        for node in nodes:
            state.update(node(state) or {})
    except Exception as e:
        db["si_runs"].update_one(
            {"_id": run_id},
            {"$set": {"status": "failed", "failure_reason": str(e), "completed_at": _now()}},
        )
        raise

    gate = check_full_tier_backfill_gate(db, args.location, args.platform)
    print(f"Backfill gate: {'PASSED' if gate['passed'] else 'not yet'} "
          f"({len(gate['incomplete_channels'])} full-tier channel(s) still incomplete)")


if __name__ == "__main__":
    main()
