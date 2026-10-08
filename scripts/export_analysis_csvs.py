"""
Read-only CSV export of the current Sakleshpur/YouTube dataset for
external analysis -- row-level data, not the pre-aggregated tables
scripts/generate_sakleshpur_report.py produces. No API calls, no
pipeline/schema changes; this only reads si_entities/si_channels/
si_comments/si_stat_snapshots/si_analysis and writes CSVs.

Produces reports/csv_exports/videos.csv, comments.csv, channels.csv.
Idempotent -- each run overwrites the three files fresh from current
DB state, safe to re-run any time.

Usage:
    python scripts/export_analysis_csvs.py
"""

import csv
import sys
from datetime import datetime, timezone
from pathlib import Path

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv

load_dotenv()

from social_intel.db import get_db

LOCATION = "sakleshpur"
PLATFORM = "youtube"
OUTPUT_DIR = Path("reports/csv_exports")

VIDEOS_FIELDS = [
    "platform_id", "title", "description", "published_at", "channel_id",
    "channel_title", "channel_subscriber_count", "channel_subscriber_hidden",
    "channel_total_video_count", "channel_total_view_count",
    "duration_seconds", "is_short", "category", "category_confirmed",
    "themes", "keywords",
    "sentiment_note",
    "thin_flag", "thin_reasons", "model_version",
    "view_count", "like_count", "comment_count", "has_stats_snapshot",
    "location_tags", "discovered_by_method",
    "channel_budget_tier", "channel_history_complete",
]

COMMENTS_FIELDS = [
    "comment_id", "platform_id", "video_title", "video_category",
    "video_channel_title", "text_original", "published_at", "like_count",
    "is_reply", "lang_detected", "sentiment_label", "sentiment_confidence",
    "sentiment_method", "thin_flag", "thin_reasons", "model_version",
]

CHANNELS_FIELDS = [
    "channel_id", "channel_title", "subscriber_count", "subscriber_count_hidden",
    "channel_total_view_count", "channel_total_video_count",
    "videos_in_scope", "videos_checked_lifetime", "relevant_videos_written",
    "yield_ratio", "budget_tier", "history_complete", "discovered_by_method",
    "first_discovered_at",
]


def _pipe(values) -> str:
    return "|".join(str(v) for v in values) if values else ""


def _bool_str(v) -> str:
    if v is None:
        return ""
    return "true" if v else "false"


def _parse_dt(v):
    if isinstance(v, datetime):
        return v
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _iso(v) -> str:
    dt = _parse_dt(v)
    return dt.isoformat() if dt else (v or "")


def load_all(db):
    channels = {c["_id"]: c for c in db["si_channels"].find(
        {"location_tags": LOCATION, "platform": PLATFORM}
    )}
    entities = {e["platform_id"]: e for e in db["si_entities"].find(
        {"location_tags": LOCATION, "platform": PLATFORM}
    )}
    comments = [c for c in db["si_comments"].find({}) if c.get("platform_id") in entities]

    entity_analysis = {a["target_id"]: a for a in db["si_analysis"].find(
        {"analysis_target": "entity"}
    ) if a["target_id"] in entities}

    comment_ids = {c["comment_id"] for c in comments}
    comment_analysis = {a["target_id"]: a for a in db["si_analysis"].find(
        {"analysis_target": "comment"}
    ) if a["target_id"] in comment_ids}

    # Latest stat snapshot per video (si_stat_snapshots is append-only).
    snapshots = {}
    for s in db["si_stat_snapshots"].find({}):
        pid = s["platform_id"]
        if pid not in entities:
            continue
        existing = snapshots.get(pid)
        if existing is None or (_parse_dt(s.get("scraped_at")) or datetime.min.replace(tzinfo=timezone.utc)) > \
                (_parse_dt(existing.get("scraped_at")) or datetime.min.replace(tzinfo=timezone.utc)):
            snapshots[pid] = s

    return channels, entities, comments, entity_analysis, comment_analysis, snapshots


def export_videos(channels, entities, entity_analysis, snapshots) -> tuple[int, dict]:
    missing_channel = 0
    missing_analysis = 0
    no_snapshot = 0

    with open(OUTPUT_DIR / "videos.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=VIDEOS_FIELDS)
        writer.writeheader()
        written = 0
        for pid, e in entities.items():
            ch = channels.get(e.get("channel_id"))
            if ch is None:
                missing_channel += 1
            a = entity_analysis.get(pid)
            if a is None:
                missing_analysis += 1
            snap = snapshots.get(pid)
            if snap is None:
                no_snapshot += 1
            ext = e.get("platform_ext") or {}
            discovered_by = e.get("discovered_by") or []

            row = {
                "platform_id": pid,
                "title": e.get("title", ""),
                "description": e.get("description", ""),
                "published_at": _iso(e.get("published_at")),
                "channel_id": e.get("channel_id", ""),
                "channel_title": ch.get("channel_title", "") if ch else "",
                "channel_subscriber_count": ch.get("subscriber_count", "") if ch and ch.get("subscriber_count") is not None else "",
                "channel_subscriber_hidden": _bool_str(ch.get("subscriber_count_hidden")) if ch else "",
                "channel_total_video_count": ch.get("channel_total_video_count", "") if ch and ch.get("channel_total_video_count") is not None else "",
                "channel_total_view_count": ch.get("channel_total_view_count", "") if ch and ch.get("channel_total_view_count") is not None else "",
                "duration_seconds": ext.get("duration_seconds", "") if ext.get("duration_seconds") is not None else "",
                "is_short": _bool_str(ext.get("is_short")),
                "category": a.get("category") if a and a.get("category") is not None else "",
                "category_confirmed": _bool_str(a.get("category_confirmed")) if a else "",
                "themes": _pipe(a.get("themes")) if a else "",
                "keywords": _pipe(a.get("keywords")) if a else "",
                "sentiment_note": "",  # sentiment is comment-level only -- never fabricate a video-level value here
                "thin_flag": _bool_str(a.get("thin_flag")) if a else "",
                "thin_reasons": _pipe(a.get("thin_reasons")) if a else "",
                "model_version": a.get("model_version", "") if a else "",
                "view_count": snap.get("view_count", "") if snap and snap.get("view_count") is not None else "",
                "like_count": snap.get("like_count", "") if snap and snap.get("like_count") is not None else "",
                "comment_count": snap.get("comment_count", "") if snap and snap.get("comment_count") is not None else "",
                "has_stats_snapshot": _bool_str(snap is not None),
                "location_tags": _pipe(e.get("location_tags")),
                "discovered_by_method": discovered_by[0].get("method", "") if discovered_by else "",
                "channel_budget_tier": ch.get("budget_tier", "") if ch else "",
                "channel_history_complete": _bool_str(ch.get("history_complete")) if ch else "",
            }
            writer.writerow(row)
            written += 1

    return written, {
        "missing_channel": missing_channel,
        "missing_analysis": missing_analysis,
        "no_snapshot": no_snapshot,
    }


def export_comments(channels, entities, comments, comment_analysis, entity_analysis) -> tuple[int, dict]:
    missing_video = 0
    missing_analysis = 0

    with open(OUTPUT_DIR / "comments.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COMMENTS_FIELDS)
        writer.writeheader()
        written = 0
        for c in comments:
            pid = c.get("platform_id")
            video = entities.get(pid)
            if video is None:
                missing_video += 1
            ch = channels.get(video.get("channel_id")) if video else None
            video_analysis = entity_analysis.get(pid) if video else None

            a = comment_analysis.get(c.get("comment_id"))
            if a is None:
                missing_analysis += 1
            sentiment = a.get("sentiment") if a else None

            row = {
                "comment_id": c.get("comment_id", ""),
                "platform_id": pid or "",
                "video_title": video.get("title", "") if video else "",
                "video_category": (video_analysis.get("category") or "") if video_analysis else "",
                "video_channel_title": ch.get("channel_title", "") if ch else "",
                "text_original": c.get("text_original", ""),
                "published_at": _iso(c.get("published_at")),
                "like_count": c.get("like_count", "") if c.get("like_count") is not None else "",
                "is_reply": _bool_str(c.get("is_reply")),
                "lang_detected": c.get("lang_detected") or "",
                "sentiment_label": sentiment.get("label", "") if sentiment else "",
                "sentiment_confidence": sentiment.get("confidence", "") if sentiment and sentiment.get("confidence") is not None else "",
                "sentiment_method": sentiment.get("method", "") if sentiment else "",
                "thin_flag": _bool_str(a.get("thin_flag")) if a else "",
                "thin_reasons": _pipe(a.get("thin_reasons")) if a else "",
                "model_version": a.get("model_version", "") if a else "",
            }
            writer.writerow(row)
            written += 1

    return written, {
        "missing_video": missing_video,
        "missing_analysis": missing_analysis,
    }


def export_channels(db, channels, entities) -> tuple[int, dict]:
    videos_per_channel: dict[str, int] = {}
    for e in entities.values():
        cid = e.get("channel_id")
        if cid:
            videos_per_channel[cid] = videos_per_channel.get(cid, 0) + 1

    no_discovery = 0

    with open(OUTPUT_DIR / "channels.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CHANNELS_FIELDS)
        writer.writeheader()
        written = 0
        for cid, ch in channels.items():
            discovered_by = ch.get("discovered_by") or []
            if not discovered_by:
                no_discovery += 1
            discovered_dates = [
                d for d in (_parse_dt(ev.get("discovered_at")) for ev in discovered_by) if d
            ]
            first_discovered_at = min(discovered_dates) if discovered_dates else None

            row = {
                "channel_id": cid,
                "channel_title": ch.get("channel_title", ""),
                "subscriber_count": ch.get("subscriber_count", "") if ch.get("subscriber_count") is not None else "",
                "subscriber_count_hidden": _bool_str(ch.get("subscriber_count_hidden")),
                "channel_total_view_count": ch.get("channel_total_view_count", "") if ch.get("channel_total_view_count") is not None else "",
                "channel_total_video_count": ch.get("channel_total_video_count", "") if ch.get("channel_total_video_count") is not None else "",
                "videos_in_scope": videos_per_channel.get(cid, 0),
                "videos_checked_lifetime": ch.get("videos_checked_lifetime", ""),
                "relevant_videos_written": ch.get("relevant_videos_written", ""),
                "yield_ratio": ch.get("yield_ratio", "") if ch.get("yield_ratio") is not None else "",
                "budget_tier": ch.get("budget_tier", ""),
                "history_complete": _bool_str(ch.get("history_complete")),
                "discovered_by_method": discovered_by[0].get("method", "") if discovered_by else "",
                "first_discovered_at": _iso(first_discovered_at) if first_discovered_at else "",
            }
            writer.writerow(row)
            written += 1

    return written, {"no_discovery_record": no_discovery}


def main():
    db = get_db()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    channels, entities, comments, entity_analysis, comment_analysis, snapshots = load_all(db)

    videos_written, videos_join_gaps = export_videos(channels, entities, entity_analysis, snapshots)
    comments_written, comments_join_gaps = export_comments(
        channels, entities, comments, comment_analysis, entity_analysis,
    )
    channels_written, channels_join_gaps = export_channels(db, channels, entities)

    # Cross-check against live collection counts, not just len(dict) of
    # what we already filtered -- catches a filter/query bug, not just a
    # write bug.
    expected_entities = db["si_entities"].count_documents({"location_tags": LOCATION, "platform": PLATFORM})
    expected_comments = len(comments)  # comments are already filtered to this location's videos above
    expected_channels = db["si_channels"].count_documents({"location_tags": LOCATION, "platform": PLATFORM})

    print(f"=== CSV export complete: {OUTPUT_DIR}/ ===\n")

    print(f"videos.csv: {videos_written} rows (expected {expected_entities})"
          f"{'  [MISMATCH]' if videos_written != expected_entities else '  [OK]'}")
    print(f"  join gaps -- no matching channel: {videos_join_gaps['missing_channel']}, "
          f"no si_analysis entity doc: {videos_join_gaps['missing_analysis']}, "
          f"no stats snapshot: {videos_join_gaps['no_snapshot']}")

    print(f"comments.csv: {comments_written} rows (expected {expected_comments})"
          f"{'  [MISMATCH]' if comments_written != expected_comments else '  [OK]'}")
    print(f"  join gaps -- no matching video: {comments_join_gaps['missing_video']}, "
          f"no si_analysis comment doc: {comments_join_gaps['missing_analysis']}")

    print(f"channels.csv: {channels_written} rows (expected {expected_channels})"
          f"{'  [MISMATCH]' if channels_written != expected_channels else '  [OK]'}")
    print(f"  join gaps -- no discovered_by record: {channels_join_gaps['no_discovery_record']}")


if __name__ == "__main__":
    main()
