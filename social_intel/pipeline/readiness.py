"""
Pipeline readiness gates -- read-only checks over si_channels state,
used as a precondition before expensive/misleading downstream actions
(e.g. generating a report over data that's still mid-backfill).
"""


def check_full_tier_backfill_gate(db, location: str, platform: str = "youtube") -> dict:
    """Passes only when every channel currently at budget_tier="full"
    for this location/platform has history_complete=True. A full-tier
    channel is one the yield-based budget system has judged worth a
    complete walk (see compute_budget_update() in collectors/youtube.py)
    -- generating a report while any of them is still mid-backfill means
    every aggregate number in that report is a moving target, not the
    "current state" a report implicitly claims to be.

    Returns {"passed": bool, "incomplete_channels": [...]}. Each
    incomplete-channel entry carries enough to explain why it's
    incomplete and how far along it is: channel_id, channel_title,
    videos_checked_lifetime, channel_total_video_count (None if
    unknown -- see backfill_channel_stats.py's flagged single-API-key
    quota gap), and pct_complete (None when total is unknown, since a
    percentage can't be computed without a denominator)."""
    channels = list(db["si_channels"].find({"location_tags": location, "platform": platform}))
    full_tier = [c for c in channels if c.get("budget_tier", "full") == "full"]
    incomplete = [c for c in full_tier if c.get("history_complete") is not True]

    incomplete_channels = []
    for c in incomplete:
        checked = c.get("videos_checked_lifetime") or 0
        total = c.get("channel_total_video_count")
        pct_complete = round(100 * checked / total, 1) if total else None
        incomplete_channels.append({
            "channel_id": c["_id"],
            "channel_title": c.get("channel_title", "?"),
            "videos_checked_lifetime": checked,
            "channel_total_video_count": total,
            "pct_complete": pct_complete,
        })

    return {"passed": len(incomplete_channels) == 0, "incomplete_channels": incomplete_channels}
