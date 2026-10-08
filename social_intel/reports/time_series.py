"""
Monthly + yearly time-series aggregation for the opt-in "timeseries"
report (see time_series_report.py). Pure functions over the same dict
shape load_dataset() returns, so they are testable without a database.

Deliberately separate from excel_report.py/html_report.py: those modules
are year-based throughout and back four finished reports. This module
adds a parallel view instead of editing them.

Metric definitions:
  - videos/views/likes/video_comments are keyed by the video's PUBLISH
    period, using each video's latest stats snapshot -- i.e. "current
    totals of the videos uploaded in that period", NOT growth over time.
  - comments_posted is keyed by when each comment itself was posted.
  - engagement_rate = (likes + video_comments) / views * 100.
"""

from collections import Counter, defaultdict
from datetime import datetime, timezone

from social_intel.reports.data_loader import _parse_dt

DEFAULT_MONTHLY_FROM = 2020  # pre-2020 Auroville volume is a handful of videos per month at most


def period_key(dt: datetime, granularity: str) -> str:
    return f"{dt.year}" if granularity == "yearly" else f"{dt.year}-{dt.month:02d}"


def _all_periods(start: tuple[int, int], end: tuple[int, int], granularity: str) -> list[str]:
    (sy, sm), (ey, em) = start, end
    if granularity == "yearly":
        return [str(y) for y in range(sy, ey + 1)]
    out, y, m = [], sy, sm
    while (y, m) <= (ey, em):
        out.append(f"{y}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def aggregate_periods(data: dict, granularity: str, monthly_from: int = DEFAULT_MONTHLY_FROM,
                      as_of: datetime | None = None) -> list[dict]:
    """One row per period (zero-filled, continuous) from the first video's
    year (yearly) or `monthly_from` (monthly) up to `as_of`'s period."""
    if granularity not in ("yearly", "monthly"):
        raise ValueError(f"granularity must be 'yearly' or 'monthly', got {granularity!r}")
    as_of = as_of or datetime.now(timezone.utc)

    videos = []  # (dt, entity)
    for e in data["entities"].values():
        dt = _parse_dt(e.get("published_at"))
        if dt is not None:
            videos.append((dt, e))
    if not videos:
        return []

    first_dt = min(dt for dt, _ in videos)
    if granularity == "yearly":
        start = (first_dt.year, 1)
    else:
        start = (max(monthly_from, first_dt.year), 1)
    periods = _all_periods(start, (as_of.year, as_of.month), granularity)
    current = period_key(as_of, granularity)

    # channel -> period of its first upload (over the whole dataset, not
    # just the displayed range, so "new" isn't inflated by monthly_from)
    first_upload = {}
    for dt, e in videos:
        cid = e.get("channel_id")
        if cid is not None and (cid not in first_upload or dt < first_upload[cid]):
            first_upload[cid] = dt

    buckets = defaultdict(lambda: {
        "videos": 0, "views": 0, "likes": 0, "video_comments": 0,
        "channels": set(), "channel_views": Counter(), "categories": Counter(),
        "comments_posted": 0, "top_level_comments_posted": 0,
    })
    for dt, e in videos:
        b = buckets[period_key(dt, granularity)]
        snap = data["snapshots"].get(e["platform_id"]) or {}
        views = snap.get("view_count") or 0
        b["videos"] += 1
        b["views"] += views
        b["likes"] += snap.get("like_count") or 0
        b["video_comments"] += snap.get("comment_count") or 0
        cid = e.get("channel_id")
        b["channels"].add(cid)
        b["channel_views"][cid] += views
        cat = (data["entity_analysis"].get(e["platform_id"]) or {}).get("category")
        if cat:
            b["categories"][cat] += 1

    for c in data["comments"]:
        dt = _parse_dt(c.get("published_at"))
        if dt is None:
            continue
        b = buckets[period_key(dt, granularity)]
        b["comments_posted"] += 1
        if not c.get("is_reply"):
            b["top_level_comments_posted"] += 1

    new_by_period = Counter(period_key(dt, granularity) for dt in first_upload.values())

    rows = []
    for p in periods:
        b = buckets.get(p)
        videos_n = b["videos"] if b else 0
        views = b["views"] if b else 0
        top_cid = b["channel_views"].most_common(1)[0][0] if b and b["channel_views"] else None
        top_name = None
        if top_cid is not None:
            top_name = (data["channels"].get(top_cid) or {}).get("channel_title") or top_cid
        rows.append({
            "period": p,
            "videos": videos_n,
            "views": views,
            "likes": b["likes"] if b else 0,
            "video_comments": b["video_comments"] if b else 0,
            "engagement_rate": round((b["likes"] + b["video_comments"]) / views * 100, 2) if b and views else None,
            "avg_views": round(views / videos_n) if videos_n else None,
            "active_channels": len(b["channels"]) if b else 0,
            "new_channels": new_by_period.get(p, 0),
            "top_channel": top_name,
            "categories": dict(b["categories"]) if b else {},
            "comments_posted": b["comments_posted"] if b else 0,
            "top_level_comments_posted": b["top_level_comments_posted"] if b else 0,
            "is_partial": p == current,
        })
    return rows
