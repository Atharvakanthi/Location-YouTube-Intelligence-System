"""
One-time backfill of videos_checked_lifetime/relevant_videos_written/
yield_ratio/budget_tier for channels with real pre-migration history that
predates the three-tier budget system (see PART C of the budget-tier brief).

Checked counts come from the actual run logs (.remember/logs/runs/
sakleshpur_youtube_20260809T074600Z.log) -- the only place per-channel
checked counts existed before this migration, since si_channels never
stored them. Relevant counts are cross-checked against si_entities counts
by channel_id (authoritative -- si_entities only ever contains videos
that passed the relevance filter).

Only touches channels where BOTH the log evidence and the DB state agree.
"""

import sys

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv

load_dotenv()

from social_intel.db import get_db
from social_intel.collectors.youtube import compute_budget_update

# (channel_title, channel_id, checked_this_run) -- from the real log line,
# cross-checked against si_entities count below before writing anything.
KNOWN_CHANNELS = [
    ("News18 Kannada", "UCa-vioGhe2btBcZneaPonKA", 301),
    ("Holidays In India", "UCHUklhKClq2WQkYAb0WD0Ow", 301),
]


def main():
    db = get_db()
    for title, cid, checked_this_run in KNOWN_CHANNELS:
        channel_key = f"youtube:{cid}"
        doc = db["si_channels"].find_one({"_id": channel_key})
        if not doc:
            print(f"SKIP {title}: no si_channels doc for {channel_key}")
            continue

        relevant_count = db["si_entities"].count_documents({"channel_id": channel_key})
        if relevant_count != 0:
            print(f"SKIP {title}: expected 0 relevant videos in si_entities, found {relevant_count} "
                  f"-- does not match the '0 written' log evidence, not backfilling automatically.")
            continue

        budget = compute_budget_update(
            prior_checked=doc.get("videos_checked_lifetime", 0),
            prior_relevant=doc.get("relevant_videos_written", 0),
            checked_this_run=checked_this_run,
            relevant_this_run=0,
        )

        db["si_channels"].update_one(
            {"_id": channel_key},
            {"$set": {
                "videos_checked_lifetime": budget.videos_checked_lifetime,
                "relevant_videos_written": budget.relevant_videos_written,
                "yield_ratio": budget.yield_ratio,
                "budget_tier": budget.budget_tier,
            }},
        )
        print(f"{title} ({channel_key}): checked={budget.videos_checked_lifetime}, "
              f"relevant={budget.relevant_videos_written}, yield_ratio={budget.yield_ratio}, "
              f"tier={budget.budget_tier}")


if __name__ == "__main__":
    main()
