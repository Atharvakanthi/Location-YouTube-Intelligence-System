"""
PART D one-time backfill: subscriber_count, subscriber_count_hidden,
channel_total_view_count, channel_total_video_count on every tracked
si_channels doc, via channels.list(part=statistics), batched 50 IDs/call
(general bucket -- cheap). Idempotent -- safe to re-run; each call just
overwrites with the current live value.

If statistics.hiddenSubscriberCount is true, subscriber_count is set to
None (never 0 -- 0 would misrepresent a hidden count as a real zero) and
subscriber_count_hidden is set to True.

Channels that no longer resolve (deleted/terminated -- absent from the
channels.list response) are logged and skipped, not crashed on.

Routes every channels.list call through YouTubeCollector's key_pool /
_call_with_key_rotation -- the same multi-key rotation + quota.can_use()
path the main pipeline collector uses. Previously this script built its
own client pinned to YOUTUBE_API_KEYS[0] with no rotation and no quota
check (see commit 5348887 "docs: flag backfill_channel_stats.py's
single-API-key quota bug"): with key 0 exhausted, nearly every batch
failed and was logged identically to a genuinely deleted channel ("SKIP
... no longer resolves ... (deleted/terminated)"), making the
"unresolved" count untrustworthy whenever any key was near its daily
cap. Now a batch only counts as genuinely unresolved if the channel is
absent from a real successful response, not because every key happened
to be exhausted.

Usage:
    python scripts/backfill_channel_stats.py
"""

import sys
from datetime import datetime, timezone

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from googleapiclient.errors import HttpError
from dotenv import load_dotenv

load_dotenv()

from social_intel.db import get_db
from social_intel.collectors.youtube import YouTubeCollector, GENERAL_BUCKET, GENERAL_DAILY_CAP


def _now() -> datetime:
    return datetime.now(timezone.utc)


def backfill_channel_stats(db, collector: YouTubeCollector, run_id: str) -> dict:
    """Core logic, decoupled from get_db()/YouTubeCollector() construction
    so it's testable against a fake collector/in-memory DB -- see main()
    for the real CLI entrypoint."""
    channels = list(db["si_channels"].find({"platform": "youtube", "tracking_status": "active"}))
    channel_ids = [c["platform_channel_id"] for c in channels]
    print(f"=== Channel stats backfill: {len(channel_ids)} tracked channels ===")

    resolved_ids = set()
    real_count = 0
    hidden_count = 0

    for i in range(0, len(channel_ids), 50):
        batch = channel_ids[i:i + 50]
        try:
            resp = collector._call_with_key_rotation(
                GENERAL_BUCKET, run_id, GENERAL_DAILY_CAP,
                lambda svc, b=batch: svc.channels().list(part="statistics", id=",".join(b)).execute(),
            )
        except HttpError as e:
            # A genuine non-quota API error on the call itself (as
            # opposed to a channel simply being absent from a
            # successful response) -- log and move on to the next
            # batch, same style as youtube.py's batch-loop handling.
            print(f"[backfill_channel_stats] channels.list error for batch starting at index {i} "
                  f"({len(batch)} channels): {e} -- skipping this batch, continuing.")
            continue

        if resp is None:
            # Every configured key is exhausted for the general bucket
            # today -- stop rather than let the remaining channels in
            # this and every subsequent batch get silently misreported
            # as "unresolved (deleted/terminated)".
            print(f"[backfill_channel_stats] general quota exhausted on all configured keys -- "
                  f"stopping at batch starting index {i} ({len(resolved_ids)} of {len(channel_ids)} "
                  "channels resolved so far this run.")
            break

        for item in resp.get("items", []):
            cid = item["id"]
            resolved_ids.add(cid)
            stats = item.get("statistics", {})
            hidden = stats.get("hiddenSubscriberCount", False)

            update = {
                "subscriber_count_hidden": hidden,
                "channel_total_view_count": int(stats["viewCount"]) if "viewCount" in stats else None,
                "channel_total_video_count": int(stats["videoCount"]) if "videoCount" in stats else None,
            }
            if hidden:
                update["subscriber_count"] = None
                hidden_count += 1
            else:
                update["subscriber_count"] = int(stats["subscriberCount"]) if "subscriberCount" in stats else None
                real_count += 1

            db["si_channels"].update_one({"_id": f"youtube:{cid}"}, {"$set": update})

    unresolved = [cid for cid in channel_ids if cid not in resolved_ids]
    for cid in unresolved:
        print(f"[backfill_channel_stats] SKIP {cid}: no longer resolves via channels.list "
              f"(deleted/terminated) -- left as-is, not crashing the batch.")

    print(f"\n=== Backfill complete ===")
    print(f"Real subscriber counts: {real_count}")
    print(f"Hidden subscriber counts: {hidden_count}")
    print(f"Unresolved (deleted/terminated): {len(unresolved)}")

    return {"real_count": real_count, "hidden_count": hidden_count, "unresolved": len(unresolved)}


def main():
    db = get_db()
    collector = YouTubeCollector()  # raises RuntimeError itself if no keys configured

    run_id = f"backfill_channel_stats_{_now().strftime('%Y%m%dT%H%M%SZ')}"
    db["si_runs"].insert_one({
        "_id": run_id,
        "location": "all",
        "platform": "youtube",
        "started_at": _now(),
        "completed_at": None,
        "status": "running",
        "stages_completed": [],
        "quota_used": {},
        "quota_cost_usd": 0.0,
        "failure_reason": None,
    })

    backfill_channel_stats(db, collector, run_id)

    db["si_runs"].update_one(
        {"_id": run_id},
        {"$set": {"status": "completed", "completed_at": _now(), "stages_completed": ["backfill_channel_stats"]}},
    )


if __name__ == "__main__":
    main()
