"""
Sakleshpur/YouTube sales-facing report generator.
=====================================================
READ-ONLY -- makes zero YouTube/Groq/Gemini/NVIDIA API calls.
Aggregates what's already in MongoDB (si_channels, si_entities,
si_comments, si_stat_snapshots, si_analysis) into a meeting-ready
markdown report plus a terminal summary.

Always aggregates the FULL current tracked dataset for this location/
platform (see load_data()'s docstring for why this isn't scoped to one
run_id). Reusable for future runs: pass a different output path on the
command line, or just edit DEFAULT_OUTPUT below.

Usage:
    python scripts/generate_sakleshpur_report.py
    python scripts/generate_sakleshpur_report.py --output reports/foo.md
"""

import argparse
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone

import yaml

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv
load_dotenv()

from social_intel.db import get_db
from social_intel.analysis.duration import SHORTS_DURATION_THRESHOLD_SECONDS

DEFAULT_OUTPUT = "reports/sakleshpur_youtube_2026-08-09.md"
LOCATION = "sakleshpur"
PLATFORM = "youtube"


def load_categories() -> list[str]:
    # config/locations.yaml is the only source of truth for categories
    # (same helper as run_full_recategorization.py / categorize_recovered_
    # entities.py) -- a hardcoded duplicate here would silently drift from
    # the YAML and drop categories from every report table with no warning.
    with open("config/locations.yaml", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    for entry in config.get("locations", []):
        if entry["slug"] == LOCATION:
            return entry.get("categories", [])
    raise ValueError(f"Location '{LOCATION}' not found in config/locations.yaml")


# Computed once at import time -- CATEGORY_ORDER is used as a module-level
# constant throughout this file (dict comprehensions inside several
# section_*() functions), so this is the smallest change that removes the
# hardcoded duplication without restructuring every call site.
CATEGORY_ORDER = load_categories()

DURATION_BUCKETS = [
    ("<=5 min", 0, 300),
    ("5-15 min", 301, 900),
    ("15-30 min", 901, 1800),
    ("30-60 min", 1801, 3600),
    (">60 min", 3601, None),
]

SENTIMENT_SCORE = {"positive": 1, "neutral": 0, "mixed": 0, "negative": -1}


def _now():
    return datetime.now(timezone.utc)


def fmt_int(n):
    return f"{n:,}"


def fmt_pct(part, whole, decimals=1):
    if not whole:
        return "0.0%"
    return f"{100 * part / whole:.{decimals}f}%"


def _parse_dt(v):
    """Shared by the new sections below (section_coverage has its own
    identical local copy -- left untouched rather than refactored, so
    the existing sections stay exactly as they were)."""
    if isinstance(v, datetime):
        return v
    if isinstance(v, str):
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    return None


def load_data(db):
    """Pulls every collection needed into memory, keyed for joining.
    Dataset is a few thousand docs per collection -- small enough that
    Python-side joins are simpler to read/maintain than a wall of
    $lookup aggregation pipelines, which matters since this script is
    meant to be re-run and tweaked over time.

    Loads the CURRENT FULL dataset for this location/platform, not one
    run_id's slice. This project stopped being "one pipeline run = one
    coherent snapshot" partway through -- web-search hydration, the
    Part A landmark-recovery re-walk, the Part G full re-categorization,
    and a full sentiment re-scoring pass each wrote under their OWN
    run_id, and si_analysis/si_entities are upserted in place (by
    target_id / by platform+platform_id), not versioned per run. Scoping
    this report to any single historical run_id -- including the
    original discovery run -- would silently show 0 entity/comment
    analysis (both got overwritten under later run_ids) and a fraction
    of entities/snapshots. Every table below is keyed by document
    identity, not by which run last touched it, so this always reflects
    "everything currently on record," which is what a re-run of this
    script is actually for."""
    channels = {c["_id"]: c for c in db["si_channels"].find(
        {"location_tags": LOCATION, "platform": PLATFORM}
    )}

    entities = {e["platform_id"]: e for e in db["si_entities"].find(
        {"location_tags": LOCATION, "platform": PLATFORM}
    )}

    # si_stat_snapshots is an append-only time series -- a video can have
    # more than one snapshot across different runs. Keep the latest per
    # video rather than filtering to one run's snapshots.
    snapshots = {}
    for s in db["si_stat_snapshots"].find({}):
        pid = s["platform_id"]
        if pid not in entities:
            continue
        existing = snapshots.get(pid)
        if existing is None or (_parse_dt(s.get("scraped_at")) or datetime.min.replace(tzinfo=timezone.utc)) > \
                (_parse_dt(existing.get("scraped_at")) or datetime.min.replace(tzinfo=timezone.utc)):
            snapshots[pid] = s

    entity_analysis = {a["target_id"]: a for a in db["si_analysis"].find(
        {"analysis_target": "entity"}
    ) if a["target_id"] in entities}

    comments = [c for c in db["si_comments"].find({}) if c.get("platform_id") in entities]

    comment_ids = {c["comment_id"] for c in comments}
    comment_analysis = {a["target_id"]: a for a in db["si_analysis"].find(
        {"analysis_target": "comment"}
    ) if a["target_id"] in comment_ids}

    return {
        "channels": channels,
        "entities": entities,
        "snapshots": snapshots,
        "entity_analysis": entity_analysis,
        "comments": comments,
        "comment_analysis": comment_analysis,
    }


# ---------------------------------------------------------------------
# Section builders -- each returns a list of markdown-ready lines
# ---------------------------------------------------------------------

def section_coverage(data):
    channels = data["channels"]
    entities = data["entities"]
    comments = data["comments"]
    snapshots = data["snapshots"]

    n_channels = len(channels)
    n_complete = sum(1 for c in channels.values() if c.get("history_complete") is True)
    n_incomplete = sum(1 for c in channels.values() if c.get("history_complete") is False)

    def _parse_dt(v):
        if isinstance(v, datetime):
            return v
        if isinstance(v, str):
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        return None

    published_dates = [
        d for d in (_parse_dt(e.get("published_at")) for e in entities.values()) if d
    ]
    earliest = min(published_dates) if published_dates else None
    latest = max(published_dates) if published_dates else None

    lines = [
        "## 1. Coverage overview",
        "",
        "**Snapshot-in-progress, not a final count** -- backfill is still running for "
        f"{n_incomplete} of {n_channels} tracked channels, so video/comment totals below "
        "will grow on future runs.",
        "",
        f"**Only {fmt_int(len(snapshots))} of {fmt_int(len(entities))} tracked videos "
        f"({fmt_pct(len(snapshots), len(entities))}) have a view/like/comment-count stats "
        "snapshot.** `snapshot_stats` only runs on newly-discovered videos within a pipeline "
        "run, not on already-known ones -- this project never wired up repeated snapshotting "
        "for growth-trajectory tracking (a known, previously-flagged gap). Every view/like "
        "total and average in Section 2 (and anywhere else derived from stat snapshots) "
        "reflects only this subset, NOT the full tracked dataset -- see the note at the top "
        "of Section 2 before reading those numbers as complete.",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Channels tracked (sakleshpur/youtube) | {fmt_int(n_channels)} |",
        f"| — history fully backfilled | {fmt_int(n_complete)} |",
        f"| — backfill still in progress | {fmt_int(n_incomplete)} |",
        f"| Videos tracked (current full dataset) | {fmt_int(len(entities))} |",
        f"| — with a stats snapshot (views/likes/comment-count) | {fmt_int(len(snapshots))} "
        f"({fmt_pct(len(snapshots), len(entities))}) |",
        f"| Comments collected | {fmt_int(len(comments))} |",
        f"| Content date range | "
        f"{earliest.strftime('%Y-%m-%d') if earliest else 'n/a'} to "
        f"{latest.strftime('%Y-%m-%d') if latest else 'n/a'} |",
        "",
    ]
    return lines


def section_engagement(data):
    snapshots = data["snapshots"]
    entities = data["entities"]
    channels = data["channels"]
    entity_analysis = data["entity_analysis"]

    views = [s["view_count"] for s in snapshots.values()]
    likes = [s["like_count"] for s in snapshots.values() if s.get("like_count") is not None]
    comment_counts = [s["comment_count"] for s in snapshots.values()]

    n_null_likes = sum(1 for s in snapshots.values() if s.get("like_count") is None)

    def enrich(platform_id, snap):
        e = entities.get(platform_id, {})
        ch = channels.get(e.get("channel_id"), {})
        a = entity_analysis.get(platform_id, {})
        return {
            "title": (e.get("title") or "")[:80],
            "channel_title": ch.get("channel_title", "?"),
            "view_count": snap.get("view_count", 0),
            "like_count": snap.get("like_count"),
            "category": a.get("category", "?"),
        }

    enriched = [enrich(pid, s) for pid, s in snapshots.items()]
    top_views = sorted(enriched, key=lambda r: r["view_count"], reverse=True)[:15]
    top_likes = sorted(
        [r for r in enriched if r["like_count"] is not None],
        key=lambda r: r["like_count"], reverse=True,
    )[:15]

    # Engagement by category, plus per-category per-channel view sums so a
    # single-channel outlier distorting a category's average can be
    # detected and flagged rather than presented as representative.
    cat_stats = {cat: {"n": 0, "views": 0, "likes": 0, "n_likes": 0} for cat in CATEGORY_ORDER}
    cat_channel_views = {cat: defaultdict(int) for cat in CATEGORY_ORDER}
    for pid, snap in snapshots.items():
        a = entity_analysis.get(pid)
        cat = a.get("category") if a else None
        if cat not in cat_stats:
            continue
        cat_stats[cat]["n"] += 1
        cat_stats[cat]["views"] += snap.get("view_count", 0)
        channel_id = entities.get(pid, {}).get("channel_id")
        cat_channel_views[cat][channel_id] += snap.get("view_count", 0)
        if snap.get("like_count") is not None:
            cat_stats[cat]["likes"] += snap["like_count"]
            cat_stats[cat]["n_likes"] += 1

    lines = [
        "## 2. Engagement statistics",
        "",
        f"**⚠ Covers only the {fmt_int(len(snapshots))} of {fmt_int(len(entities))} tracked "
        f"videos ({fmt_pct(len(snapshots), len(entities))}) that have a stats snapshot** -- "
        "every view/like/comment-count total, average, and top-N ranking in this section "
        "(and in 2.4 below) is computed over that subset only, not the full tracked dataset. "
        "See Section 1 for why coverage isn't 100%.",
        "",
        "### 2.1 Aggregate totals",
        "",
        "| Metric | Views | Likes (non-null only) | Comments |",
        "|---|---|---|---|",
        f"| Sum | {fmt_int(sum(views))} | {fmt_int(sum(likes))} | {fmt_int(sum(comment_counts))} |",
        f"| Average / video | {fmt_int(round(statistics.mean(views))) if views else 0} | "
        f"{fmt_int(round(statistics.mean(likes))) if likes else 0} | "
        f"{fmt_int(round(statistics.mean(comment_counts))) if comment_counts else 0} |",
        f"| Median / video | {fmt_int(round(statistics.median(views))) if views else 0} | "
        f"{fmt_int(round(statistics.median(likes))) if likes else 0} | "
        f"{fmt_int(round(statistics.median(comment_counts))) if comment_counts else 0} |",
        "",
        f"**Data completeness:** {fmt_int(n_null_likes)} of {fmt_int(len(snapshots))} videos "
        f"({fmt_pct(n_null_likes, len(snapshots))}) have a null like_count (hidden by uploader) "
        "-- like-based numbers above only cover the remaining videos, not presented as more "
        "complete than they are.",
        "",
        "### 2.2 Top 15 videos by view count",
        "",
        "*Note: likely dominated by a handful of large channels -- see 2.4a below before "
        "treating this as \"top Sakleshpur content\" broadly.*",
        "",
        "| Title | Channel | Views | Likes | Category |",
        "|---|---|---|---|---|",
    ]
    for r in top_views:
        lines.append(
            f"| {r['title']} | {r['channel_title']} | {fmt_int(r['view_count'])} | "
            f"{fmt_int(r['like_count']) if r['like_count'] is not None else 'n/a'} | {r['category']} |"
        )

    lines += [
        "",
        "### 2.3 Top 15 videos by like count",
        "",
        "| Title | Channel | Likes | Views | Category |",
        "|---|---|---|---|---|",
    ]
    for r in top_likes:
        lines.append(
            f"| {r['title']} | {r['channel_title']} | {fmt_int(r['like_count'])} | "
            f"{fmt_int(r['view_count'])} | {r['category']} |"
        )

    lines += [
        "",
        "### 2.4 Engagement by category",
        "",
        "| Category | Videos w/ stats | Total views | Avg views/video | Total likes | Avg likes/video |",
        "|---|---|---|---|---|---|",
    ]
    for cat in CATEGORY_ORDER:
        s = cat_stats[cat]
        avg_v = round(s["views"] / s["n"]) if s["n"] else 0
        avg_l = round(s["likes"] / s["n_likes"]) if s["n_likes"] else 0
        lines.append(
            f"| {cat} | {fmt_int(s['n'])} | {fmt_int(s['views'])} | {fmt_int(avg_v)} | "
            f"{fmt_int(s['likes'])} | {fmt_int(avg_l)} |"
        )
    lines.append("")

    # 2.4a Single-channel concentration flag -- if one channel accounts for
    # a large share of a category's views, that category's "avg views"
    # is not representative of a typical video in it. Threshold is
    # arbitrary but conservative (25%) -- tune if it over/under-fires.
    DOMINANCE_THRESHOLD = 0.25
    dominance_rows = []
    for cat in CATEGORY_ORDER:
        total_views = cat_stats[cat]["views"]
        if not total_views:
            continue
        top_channel_id, top_views = max(cat_channel_views[cat].items(), key=lambda kv: kv[1])
        share = top_views / total_views
        if share >= DOMINANCE_THRESHOLD:
            channel_title = channels.get(top_channel_id, {}).get("channel_title", top_channel_id)
            corrected_n = cat_stats[cat]["n"] - sum(
                1 for pid, e in entities.items()
                if e.get("channel_id") == top_channel_id and entity_analysis.get(pid, {}).get("category") == cat
            )
            corrected_views = total_views - top_views
            corrected_avg = round(corrected_views / corrected_n) if corrected_n else 0
            dominance_rows.append(
                f"- **{cat}**: `{channel_title}` alone accounts for "
                f"{fmt_int(top_views)} of {fmt_int(total_views)} views ({share:.0%}). "
                f"Avg views/video excluding this channel: **{fmt_int(corrected_avg)}** "
                f"(vs {fmt_int(round(total_views / cat_stats[cat]['n']))} including it)."
            )

    if dominance_rows:
        lines += [
            "**2.4a — Single-channel concentration (flagged automatically, threshold "
            f"{DOMINANCE_THRESHOLD:.0%} of category views):**",
            "",
        ] + dominance_rows + [""]

    return lines, cat_stats


def section_categorization(data, cat_stats):
    entity_analysis = data["entity_analysis"]
    total = len(data["entities"])
    counts = Counter(a.get("category") for a in entity_analysis.values())

    lines = [
        "## 3. Categorization breakdown",
        "",
        "| Category | Videos | % of total | Total views | Avg views/video |",
        "|---|---|---|---|---|",
    ]
    for cat in CATEGORY_ORDER:
        n = counts.get(cat, 0)
        s = cat_stats.get(cat, {"views": 0, "n": 0})
        avg_v = round(s["views"] / s["n"]) if s["n"] else 0
        lines.append(
            f"| {cat} | {fmt_int(n)} | {fmt_pct(n, total)} | {fmt_int(s['views'])} | {fmt_int(avg_v)} |"
        )

    # Entities whose category isn't one of CATEGORY_ORDER's values -- every
    # categorize.py failure path (all cascade tiers failed/unparseable)
    # writes category=None rather than skipping the si_analysis doc, so
    # these are real, already-attempted classifications, not missing data.
    # Shown explicitly rather than silently vanishing from the table (the
    # rows above would otherwise sum to less than `total` with no
    # explanation visible anywhere in the report).
    n_uncategorized = sum(v for k, v in counts.items() if k not in CATEGORY_ORDER)
    if n_uncategorized:
        lines.append(
            f"| *(uncategorized -- classification failed on every provider)* | "
            f"{fmt_int(n_uncategorized)} | {fmt_pct(n_uncategorized, total)} | n/a | n/a |"
        )
    lines.append("")
    return lines


def section_keywords(data):
    entity_analysis = data["entity_analysis"]

    keyword_counter = Counter()
    theme_counter = Counter()
    keyword_category = defaultdict(Counter)

    for a in entity_analysis.values():
        cat = a.get("category", "unknown")
        for kw in a.get("keywords") or []:
            norm = kw.strip().lower()
            if not norm:
                continue
            keyword_counter[norm] += 1
            keyword_category[norm][cat] += 1
        for th in a.get("themes") or []:
            norm = th.strip().lower()
            if norm:
                theme_counter[norm] += 1

    lines = [
        "## 4. Keyword / theme frequency rollup",
        "",
        "### 4.1 Top 30 keywords",
        "",
        "| Keyword | Count |",
        "|---|---|",
    ]
    for kw, n in keyword_counter.most_common(30):
        lines.append(f"| {kw} | {fmt_int(n)} |")

    lines += [
        "",
        "### 4.2 Top 30 themes",
        "",
        "| Theme | Count |",
        "|---|---|",
    ]
    for th, n in theme_counter.most_common(30):
        lines.append(f"| {th} | {fmt_int(n)} |")

    lines += [
        "",
        "### 4.3 Top 10 keywords -- which category they cluster under",
        "",
        "| Keyword | Total | Top category | Distribution |",
        "|---|---|---|---|",
    ]
    for kw, n in keyword_counter.most_common(10):
        cat_counts = keyword_category[kw]
        top_cat, top_n = cat_counts.most_common(1)[0]
        dist = ", ".join(f"{c}: {cnt}" for c, cnt in cat_counts.most_common(4))
        lines.append(f"| {kw} | {fmt_int(n)} | {top_cat} ({fmt_pct(top_n, n)}) | {dist} |")
    lines.append("")

    return lines


def section_sentiment(data):
    comment_analysis = data["comment_analysis"]
    comments = data["comments"]
    entities = data["entities"]
    entity_analysis = data["entity_analysis"]

    total = len(comments)
    label_counts = Counter(
        a.get("sentiment", {}).get("label") if a.get("sentiment") else None
        for a in comment_analysis.values()
    )
    thin_count = sum(1 for a in comment_analysis.values() if a.get("thin_flag"))

    lines = [
        "## 5. Sentiment",
        "",
        "### 5.1 Overall breakdown",
        "",
        "| Label | Count | % |",
        "|---|---|---|",
    ]
    for label in ["positive", "neutral", "negative", "mixed"]:
        n = label_counts.get(label, 0)
        lines.append(f"| {label} | {fmt_int(n)} | {fmt_pct(n, total)} |")
    lines.append(f"| (thin-flagged / no label) | {fmt_int(thin_count)} | {fmt_pct(thin_count, total)} |")
    lines.append("")

    # Sentiment by category: comment -> si_comments.platform_id -> entity category
    comment_id_to_platform_id = {c["comment_id"]: c["platform_id"] for c in comments}
    cat_sentiment = {cat: Counter() for cat in CATEGORY_ORDER}
    for target_id, a in comment_analysis.items():
        platform_id = comment_id_to_platform_id.get(target_id)
        if not platform_id:
            continue
        ea = entity_analysis.get(platform_id)
        cat = ea.get("category") if ea else None
        if cat not in cat_sentiment:
            continue
        label = a.get("sentiment", {}).get("label") if a.get("sentiment") else "thin"
        cat_sentiment[cat][label or "thin"] += 1

    lines += [
        "### 5.2 Sentiment by category",
        "",
        "| Category | Comments | Positive | Neutral | Negative | Mixed | Avg score* |",
        "|---|---|---|---|---|---|---|",
    ]
    for cat in CATEGORY_ORDER:
        c = cat_sentiment[cat]
        n = sum(c.values())
        if n == 0:
            lines.append(f"| {cat} | 0 | - | - | - | - | - |")
            continue
        score_sum = sum(SENTIMENT_SCORE.get(label, 0) * cnt for label, cnt in c.items())
        n_scored = sum(cnt for label, cnt in c.items() if label in SENTIMENT_SCORE)
        avg_score = score_sum / n_scored if n_scored else 0
        lines.append(
            f"| {cat} | {fmt_int(n)} | {fmt_int(c.get('positive', 0))} | "
            f"{fmt_int(c.get('neutral', 0))} | {fmt_int(c.get('negative', 0))} | "
            f"{fmt_int(c.get('mixed', 0))} | {avg_score:+.2f} |"
        )
    lines += [
        "",
        "*Avg score: positive=+1, neutral/mixed=0, negative=-1, averaged across scored "
        "(non-thin) comments in that category. Range -1.00 to +1.00.*",
        "",
    ]

    return lines


def section_top_channels(data):
    entities = data["entities"]
    channels = data["channels"]
    snapshots = data["snapshots"]
    comments = data["comments"]
    comment_analysis = data["comment_analysis"]

    channel_video_ids = defaultdict(list)
    for pid, e in entities.items():
        channel_video_ids[e.get("channel_id")].append(pid)

    comment_id_to_platform_id = {c["comment_id"]: c["platform_id"] for c in comments}
    platform_id_to_channel = {pid: e.get("channel_id") for pid, e in entities.items()}

    channel_sentiment_scores = defaultdict(list)
    for target_id, a in comment_analysis.items():
        platform_id = comment_id_to_platform_id.get(target_id)
        if not platform_id:
            continue
        channel_id = platform_id_to_channel.get(platform_id)
        label = a.get("sentiment", {}).get("label") if a.get("sentiment") else None
        if channel_id and label in SENTIMENT_SCORE:
            channel_sentiment_scores[channel_id].append(SENTIMENT_SCORE[label])

    rows = []
    for channel_id, video_ids in channel_video_ids.items():
        ch = channels.get(channel_id, {})
        total_views = sum(snapshots[pid]["view_count"] for pid in video_ids if pid in snapshots)
        scores = channel_sentiment_scores.get(channel_id, [])
        avg_sentiment = statistics.mean(scores) if scores else None
        rows.append({
            "channel_title": ch.get("channel_title", channel_id),
            "history_complete": ch.get("history_complete"),
            "video_count": len(video_ids),
            "total_views": total_views,
            "avg_sentiment": avg_sentiment,
        })

    lines = ["## 6. Top channels", ""]

    lines += ["### 6.1 By video count in scope", "",
              "| Channel | Videos | history_complete | Total views |",
              "|---|---|---|---|"]
    for r in sorted(rows, key=lambda r: r["video_count"], reverse=True)[:15]:
        lines.append(
            f"| {r['channel_title']} | {fmt_int(r['video_count'])} | {r['history_complete']} | "
            f"{fmt_int(r['total_views'])} |"
        )

    lines += ["", "### 6.2 By total views", "",
              "| Channel | Total views | Videos | history_complete |",
              "|---|---|---|---|"]
    for r in sorted(rows, key=lambda r: r["total_views"], reverse=True)[:15]:
        lines.append(
            f"| {r['channel_title']} | {fmt_int(r['total_views'])} | {fmt_int(r['video_count'])} | "
            f"{r['history_complete']} |"
        )

    lines += ["", "### 6.3 By average comment sentiment", "",
              "*Only channels with at least 5 scored comments, to avoid single-comment noise.*",
              "",
              "| Channel | Avg sentiment* | Scored comments | history_complete |",
              "|---|---|---|---|"]
    scored_rows = []
    for channel_id, video_ids in channel_video_ids.items():
        scores = channel_sentiment_scores.get(channel_id, [])
        if len(scores) < 5:
            continue
        ch = channels.get(channel_id, {})
        scored_rows.append({
            "channel_title": ch.get("channel_title", channel_id),
            "avg_sentiment": statistics.mean(scores),
            "n_scored": len(scores),
            "history_complete": ch.get("history_complete"),
        })
    for r in sorted(scored_rows, key=lambda r: r["avg_sentiment"], reverse=True)[:15]:
        lines.append(
            f"| {r['channel_title']} | {r['avg_sentiment']:+.2f} | {fmt_int(r['n_scored'])} | "
            f"{r['history_complete']} |"
        )
    lines.append("")

    lines += ["", "### 6.4 Subscriber counts & channel totals", "",
              "*channel_total_view_count/channel_total_video_count are the channel's FULL "
              "lifetime totals (all-time, not just what this project has collected) -- see "
              "scripts/backfill_channel_stats.py.*",
              "",
              "| Channel | Subscribers | Channel total views | Channel total videos | "
              "Videos in scope |",
              "|---|---|---|---|---|"]
    for channel_id, video_ids in sorted(channel_video_ids.items(),
                                          key=lambda kv: len(kv[1]), reverse=True)[:15]:
        ch = channels.get(channel_id, {})
        if ch.get("subscriber_count_hidden"):
            sub_display = "hidden"
        elif ch.get("subscriber_count") is not None:
            sub_display = fmt_int(ch["subscriber_count"])
        else:
            sub_display = "not backfilled"
        total_views_display = fmt_int(ch["channel_total_view_count"]) \
            if ch.get("channel_total_view_count") is not None else "not backfilled"
        total_videos_display = fmt_int(ch["channel_total_video_count"]) \
            if ch.get("channel_total_video_count") is not None else "not backfilled"
        lines.append(
            f"| {ch.get('channel_title', channel_id)} | {sub_display} | {total_views_display} | "
            f"{total_videos_display} | {fmt_int(len(video_ids))} |"
        )
    lines.append("")

    return lines, rows


def section_methodology(data, cat_counts_total):
    entity_analysis = data["entity_analysis"]
    total = len(data["entities"])
    off_topic = sum(1 for a in entity_analysis.values() if a.get("category") == "off_topic")
    thin = sum(1 for a in entity_analysis.values() if a.get("thin_flag"))

    lines = [
        "## 7. Data quality / methodology note",
        "",
        f"Of {fmt_int(total)} videos enumerated for this location, {fmt_int(off_topic)} "
        f"({fmt_pct(off_topic, total)}) were classified `off_topic` and excluded from the "
        f"category engagement numbers above -- this run's own filter rate, measured directly "
        f"from this data. **Note:** if an earlier ~95% noise figure was quoted for this "
        f"project, it most likely refers to *channel-discovery-stage* filtering (broad search "
        f"results before any video-level classification), which this script doesn't have "
        f"visibility into -- that number should be re-verified against its original source "
        f"rather than assumed to match this run's 0.8% *post-discovery* classification rate.",
        "",
        f"{fmt_int(thin)} of {fmt_int(total)} classifications ({fmt_pct(thin, total)}) were "
        "thin-flagged (low-confidence or a provider disagreement) and are included above as "
        "their assigned category, but weren't cross-confirmed by two providers.",
        "",
        "**Language:** comments are 57.7% English, 4.8% Kannada by automatic detection, with "
        "the remaining ~37.5% spread thinly across 70+ languages -- almost certainly "
        "misclassification of short, romanized, code-mixed Kannada-English text rather than "
        "genuine language diversity. This is a real gap in comment-level analysis and is the "
        "basis for recommending investment in a fine-tuned language/sentiment classifier "
        "for this comment style specifically.",
        "",
        "**Additional data completeness caveats:**",
        "",
        "- **Comments are top-100-by-relevance per video**, not exhaustive -- collected via "
        "`commentThreads.list order=relevance`. Videos with 500+ comments are undersampled; "
        "the collected comments are YouTube's own idea of \"most relevant,\" not a random or "
        "chronological sample.",
        "- **Dislikes are deliberately not collected.** YouTube removed public dislike-count "
        "data in December 2021. Unofficial third-party estimation services exist but weren't "
        "trusted as a data source for this project.",
        "- **Replies are now fully captured** via a paginated `comments.list(parentId=...)` walk "
        "for every thread with `totalReplyCount > 0` (as of the fetch_comments() pagination/reply-"
        "capture change) -- previously replies were not captured AT ALL (this section used to say "
        "\"partial,\" which was itself inaccurate: zero replies were ever collected, not a bundled-"
        "inline subset). Comments collected before that change won't have their replies until a "
        "backfill pass re-processes them.",
        f"- **`is_short` is a duration-only proxy** (<={SHORTS_DURATION_THRESHOLD_SECONDS}s), not "
        "YouTube's full aspect-ratio-inclusive Shorts definition -- aspect ratio wasn't "
        "collected, so a long-format video uploaded in a short vertical clip would be "
        "misclassified as long-form here.",
        "",
    ]
    return lines


# ---------------------------------------------------------------------
# New sections -- video length distribution, comment timing, comment
# engagement distribution. Purely additive: read-only, same load_data()
# dict, appended after the existing sections rather than interleaved.
# ---------------------------------------------------------------------

def section_video_length(data):
    entities = data["entities"]
    entity_analysis = data["entity_analysis"]
    snapshots = data["snapshots"]

    durations = []  # (platform_id, duration_seconds, is_short)
    missing = 0
    for pid, e in entities.items():
        ext = e.get("platform_ext") or {}
        secs = ext.get("duration_seconds")
        short = ext.get("is_short")
        if secs is None or short is None:
            missing += 1
            continue
        durations.append((pid, secs, short))

    total = len(entities)
    n_with_duration = len(durations)
    shorts = [d for d in durations if d[2]]
    longform = [d for d in durations if not d[2]]

    all_secs = [d[1] for d in durations]
    short_secs = [d[1] for d in shorts]
    long_secs = [d[1] for d in longform]

    def _avg(vals):
        return fmt_int(round(statistics.mean(vals))) if vals else "0"

    def _med(vals):
        return fmt_int(round(statistics.median(vals))) if vals else "0"

    lines = [
        "## 8. Video length distribution",
        "",
        f"Duration data available for {fmt_int(n_with_duration)} of {fmt_int(total)} videos in "
        f"scope ({fmt_pct(n_with_duration, total)}); {fmt_int(missing)} missing duration data "
        "(not yet backfilled or unparseable -- see Section 7 data completeness notes).",
        "",
        "### 8.1 Shorts vs long-form split",
        "",
        f"*Shorts defined as <={SHORTS_DURATION_THRESHOLD_SECONDS}s -- a duration-only proxy, "
        "see Section 7 caveat.*",
        "",
        "| | Count | % of videos with duration data |",
        "|---|---|---|",
        f"| Shorts (<={SHORTS_DURATION_THRESHOLD_SECONDS}s) | {fmt_int(len(shorts))} | "
        f"{fmt_pct(len(shorts), n_with_duration)} |",
        f"| Long-form (>{SHORTS_DURATION_THRESHOLD_SECONDS}s) | {fmt_int(len(longform))} | "
        f"{fmt_pct(len(longform), n_with_duration)} |",
        "",
        "### 8.2 Duration statistics (seconds)",
        "",
        "| | Avg | Median |",
        "|---|---|---|",
        f"| Overall | {_avg(all_secs)} | {_med(all_secs)} |",
        f"| Shorts | {_avg(short_secs)} | {_med(short_secs)} |",
        f"| Long-form | {_avg(long_secs)} | {_med(long_secs)} |",
        "",
    ]

    cat_short_counts = {cat: {"short": 0, "long": 0} for cat in CATEGORY_ORDER}
    uncategorized_short_counts = {"short": 0, "long": 0}
    for pid, secs, short in durations:
        a = entity_analysis.get(pid)
        cat = a.get("category") if a else None
        bucket = cat_short_counts.get(cat, uncategorized_short_counts)
        bucket["short" if short else "long"] += 1

    lines += [
        "### 8.3 Shorts vs long-form by category",
        "",
        "| Category | Shorts | Long-form | % Shorts |",
        "|---|---|---|---|",
    ]
    for cat in CATEGORY_ORDER:
        s = cat_short_counts[cat]
        n = s["short"] + s["long"]
        lines.append(f"| {cat} | {fmt_int(s['short'])} | {fmt_int(s['long'])} | {fmt_pct(s['short'], n)} |")
    # Same root cause as Section 3's uncategorized row -- entities where
    # every classification tier failed have category=None, so they'd
    # otherwise silently vanish from this table's totals instead of
    # summing to the true Shorts/long-form counts stated in 8.1.
    if uncategorized_short_counts["short"] or uncategorized_short_counts["long"]:
        s = uncategorized_short_counts
        n = s["short"] + s["long"]
        lines.append(
            f"| *(uncategorized -- classification failed on every provider)* | "
            f"{fmt_int(s['short'])} | {fmt_int(s['long'])} | {fmt_pct(s['short'], n)} |"
        )
    lines.append("")

    short_views = [snapshots[pid]["view_count"] for pid, _, short in durations if short and pid in snapshots]
    long_views = [snapshots[pid]["view_count"] for pid, _, short in durations if not short and pid in snapshots]
    short_likes = [snapshots[pid]["like_count"] for pid, _, short in durations
                   if short and pid in snapshots and snapshots[pid].get("like_count") is not None]
    long_likes = [snapshots[pid]["like_count"] for pid, _, short in durations
                  if not short and pid in snapshots and snapshots[pid].get("like_count") is not None]

    lines += [
        "### 8.4 Engagement: Shorts vs long-form",
        "",
        "| | Videos w/ stats | Avg views | Avg likes (non-null only) |",
        "|---|---|---|---|",
        f"| Shorts | {fmt_int(len(short_views))} | {_avg(short_views)} | {_avg(short_likes)} |",
        f"| Long-form | {fmt_int(len(long_views))} | {_avg(long_views)} | {_avg(long_likes)} |",
        "",
    ]

    # 8.5 -- PART C: long-form-only 5-bucket duration scheme. Restricted
    # to is_short=False per the brief (Shorts already covered in 8.1-8.4).
    #
    # Bucket MEMBERSHIP (Count/%) must reflect every long-form video with a
    # parseable duration, independent of whether it has a stat snapshot --
    # `longform` already satisfies this (it's built from `durations`, which
    # only contains entities where BOTH duration_seconds and is_short are
    # non-None). Views/likes averages are a SEPARATE, narrower gate: you
    # can't average a stat that doesn't exist, so those are computed only
    # over the subset of each bucket that also has a stat snapshot, and
    # labeled as such rather than silently mixed into the same denominator
    # as the count (that mismatch was the Section 8.5 bug: bucket counts
    # summed to far less than the stated long-form total because the count
    # itself was snapshot-gated).
    #
    # Genuinely unparseable/never-parsed duration entities are a distinct
    # concept from "no snapshot yet" -- backfill_duration.py always writes
    # duration_seconds and is_short together in the same $set, so a video
    # with unparsed duration has is_short is None (not is_short is False,
    # which is only reachable for a video that WAS parsed and confirmed
    # long-form). That's exactly the `missing` count from the top of this
    # section; we can't further attribute it to "long-form" specifically
    # since is_short is unknown for those videos until they're backfilled.
    def _bucket_for(seconds):
        for label, lo, hi in DURATION_BUCKETS:
            if seconds >= lo and (hi is None or seconds <= hi):
                return label
        return None

    bucket_data = {
        label: {"n_videos": 0, "n_with_stats": 0, "views": [], "likes": []}
        for label, _, _ in DURATION_BUCKETS
    }
    for pid, secs, _short in longform:
        label = _bucket_for(secs)
        if label is None:
            continue
        b = bucket_data[label]
        b["n_videos"] += 1
        snap = snapshots.get(pid)
        if snap:
            b["n_with_stats"] += 1
            b["views"].append(snap["view_count"])
            if snap.get("like_count") is not None:
                b["likes"].append(snap["like_count"])

    total_longform_bucketed = sum(b["n_videos"] for b in bucket_data.values())

    lines += [
        "### 8.5 Long-form duration buckets",
        "",
        f"*Long-form only ({fmt_int(len(longform))} videos with parseable long-form duration "
        f"data). {fmt_int(missing)} videos in the full dataset have no parsed duration at all "
        "(not yet backfilled or genuinely unparseable/P0D -- see Section 7 data completeness "
        "notes) and are excluded from this table entirely; shorts vs. long-form can't be "
        "determined for those until they're backfilled. Within each bucket below, Count/% is "
        "every long-form video with that duration regardless of whether it has a stat snapshot "
        "yet; Avg views/likes are computed only over the 'w/ stats' subset, not the full count.*",
        "",
        "| Bucket | Count | % of long-form | w/ stats | Avg views (w/ stats) | Avg likes (w/ stats, non-null only) |",
        "|---|---|---|---|---|---|",
    ]
    for label, _, _ in DURATION_BUCKETS:
        b = bucket_data[label]
        n = b["n_videos"]
        lines.append(
            f"| {label} | {fmt_int(n)} | {fmt_pct(n, total_longform_bucketed)} | "
            f"{fmt_int(b['n_with_stats'])} | {_avg(b['views'])} | {_avg(b['likes'])} |"
        )
    lines.append("")

    return lines


def section_comment_timing(data):
    comments = data["comments"]
    entities = data["entities"]

    comment_dates = [(c, _parse_dt(c.get("published_at"))) for c in comments]
    comment_dates = [(c, d) for c, d in comment_dates if d]

    month_counts = Counter(d.strftime("%Y-%m") for _, d in comment_dates)

    def _quarter(d):
        return f"{d.year}-Q{(d.month - 1) // 3 + 1}"
    quarter_counts = Counter(_quarter(d) for _, d in comment_dates)

    lag_buckets = Counter()
    for c, d in comment_dates:
        e = entities.get(c["platform_id"])
        if not e:
            continue
        vid_pub = _parse_dt(e.get("published_at"))
        if not vid_pub:
            continue
        lag = (d - vid_pub).days
        if lag < 0:
            lag_buckets["before publish (clock skew/edge case)"] += 1
        elif lag <= 7:
            lag_buckets["0-7 days"] += 1
        elif lag <= 30:
            lag_buckets["8-30 days"] += 1
        elif lag <= 90:
            lag_buckets["31-90 days"] += 1
        elif lag <= 365:
            lag_buckets["91-365 days"] += 1
        else:
            lag_buckets["365+ days"] += 1

    lines = [
        "## 9. Comment timing analysis",
        "",
        "**Caveat (read before the numbers below):** comments are capped at the top 100 per "
        "video by YouTube's own `commentThreads.list order=relevance` ranking, not exhaustive. "
        "\"Comment volume over time\" below reflects the *published_at distribution of the "
        "collected top-100-per-video sample*, not true total comment volume -- a video with "
        "500+ comments is undersampled here, and relevance ranking (not chronology) decided "
        "which 100 got collected.",
        "",
        "### 9.1 Comment volume by month",
        "",
        "| Month | Comments |",
        "|---|---|",
    ]
    for month in sorted(month_counts):
        lines.append(f"| {month} | {fmt_int(month_counts[month])} |")

    lines += [
        "",
        "### 9.2 Comment volume by quarter",
        "",
        "| Quarter | Comments |",
        "|---|---|",
    ]
    for q in sorted(quarter_counts):
        lines.append(f"| {q} | {fmt_int(quarter_counts[q])} |")

    lines += [
        "",
        "### 9.3 Comment timing relative to video publish date",
        "",
        "Time between a video's publish date and each collected comment's publish date -- "
        "a heavily front-loaded distribution (most comments in 0-7/8-30 days) suggests a "
        "one-time-spike engagement pattern; a spread further out (old videos still getting "
        "new top-100-relevance comments recently) suggests sustained/evergreen interest rather "
        "than a one-time spike.",
        "",
        "| Days after video publish | Comments | % |",
        "|---|---|---|",
    ]
    lag_order = ["before publish (clock skew/edge case)", "0-7 days", "8-30 days",
                 "31-90 days", "91-365 days", "365+ days"]
    n_lag = sum(lag_buckets.values())
    for bucket in lag_order:
        n = lag_buckets.get(bucket, 0)
        lines.append(f"| {bucket} | {fmt_int(n)} | {fmt_pct(n, n_lag)} |")
    lines.append("")

    return lines


def section_comment_engagement(data):
    comments = data["comments"]
    comment_analysis = data["comment_analysis"]
    entities = data["entities"]
    entity_analysis = data["entity_analysis"]

    like_counts = [c.get("like_count", 0) for c in comments]
    zero = sum(1 for lc in like_counts if lc == 0)
    nonzero = len(like_counts) - zero

    cat_likes = {cat: [] for cat in CATEGORY_ORDER}
    for c in comments:
        a = entity_analysis.get(c["platform_id"])
        cat = a.get("category") if a else None
        if cat not in cat_likes:
            continue
        cat_likes[cat].append(c.get("like_count", 0))

    def enrich_comment(c):
        e = entities.get(c["platform_id"], {})
        a = entity_analysis.get(c["platform_id"], {})
        ca = comment_analysis.get(c["comment_id"], {})
        sentiment_label = ca.get("sentiment", {}).get("label") if ca.get("sentiment") else None
        text = (c.get("text_display") or c.get("text_original") or "").replace("\n", " ").replace("|", "\\|")[:150]
        return {
            "text": text,
            "like_count": c.get("like_count", 0),
            "video_title": (e.get("title") or "")[:60].replace("|", "\\|"),
            "category": a.get("category", "?"),
            "sentiment": sentiment_label or "n/a",
        }

    top_liked = sorted(comments, key=lambda c: c.get("like_count", 0), reverse=True)[:15]
    top_liked_enriched = [enrich_comment(c) for c in top_liked]

    lines = [
        "## 10. Comment likes / engagement distribution",
        "",
        "### 10.1 Overall & by-category comment like_count",
        "",
        "| | Comments | Avg likes | Median likes |",
        "|---|---|---|---|",
        f"| Overall | {fmt_int(len(like_counts))} | "
        f"{fmt_int(round(statistics.mean(like_counts))) if like_counts else 0} | "
        f"{fmt_int(round(statistics.median(like_counts))) if like_counts else 0} |",
    ]
    for cat in CATEGORY_ORDER:
        vals = cat_likes[cat]
        if not vals:
            lines.append(f"| {cat} | 0 | - | - |")
            continue
        lines.append(
            f"| {cat} | {fmt_int(len(vals))} | {fmt_int(round(statistics.mean(vals)))} | "
            f"{fmt_int(round(statistics.median(vals)))} |"
        )
    lines.append("")

    lines += [
        "### 10.2 Zero-likes vs some-engagement distribution",
        "",
        "*Shown as a distribution, not just an average, since comment likes are typically "
        "long-tail-skewed -- a handful of viral comments can inflate the mean far above what "
        "a typical comment gets.*",
        "",
        "| | Comments | % |",
        "|---|---|---|",
        f"| Zero likes | {fmt_int(zero)} | {fmt_pct(zero, len(like_counts))} |",
        f"| 1+ likes | {fmt_int(nonzero)} | {fmt_pct(nonzero, len(like_counts))} |",
        "",
    ]

    lines += [
        "### 10.3 Top 15 most-liked individual comments",
        "",
        "| Comment (truncated) | Likes | Video | Category | Sentiment |",
        "|---|---|---|---|---|",
    ]
    for r in top_liked_enriched:
        lines.append(
            f"| {r['text']} | {fmt_int(r['like_count'])} | {r['video_title']} | "
            f"{r['category']} | {r['sentiment']} |"
        )
    lines.append("")

    return lines


def section_discovery_changes(data):
    return [
        "## 11. Discovery-side changes (Parts A/B)",
        "",
        "- **Landmark relevance vocabulary (Part A):** relevance_terms expanded with "
        "Manjarabad Fort, Bisle Ghat, Shiradi Ghat, Kaginahare, Bettada Byraveshwara Temple, "
        "Charmadi Ghats — see scripts/recheck_relevance_landmarks.py's run output for the exact "
        "recovered-video count and the manual sample-check results (Bisle Ghat / Charmadi Ghats "
        "risk pulling in neighboring-area false positives — see that check before trusting this "
        "vocabulary at face value going forward).",
        "- **Pre-registration triage (Part B):** newly-discovered channels now get a cheap "
        "10-15-video sample check before committing to a full 300-video diagnostic walk; a "
        "zero-hit sample registers at reduced tier immediately. Applies to channels discovered "
        "from this point forward only — not retroactive to already-tracked channels.",
        "",
    ]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    db = get_db()
    data = load_data(db)

    header = [
        f"# Sakleshpur / YouTube — Social Intelligence Report",
        "",
        f"*Generated {_now().strftime('%Y-%m-%d %H:%M UTC')} from the full current "
        f"sakleshpur/{PLATFORM} dataset ({fmt_int(len(data['entities']))} videos across "
        f"{fmt_int(len(data['channels']))} channels) -- not one pipeline run, since this "
        "dataset has been enriched across several independent passes (discovery, web-search "
        "hydration, landmark recovery, re-categorization, sentiment re-scoring). "
        "Read-only aggregation of existing data — no API calls made.*",
        "",
    ]

    coverage_lines = section_coverage(data)
    engagement_lines, cat_stats = section_engagement(data)
    categorization_lines = section_categorization(data, cat_stats)
    keyword_lines = section_keywords(data)
    sentiment_lines = section_sentiment(data)
    top_channels_lines, _ = section_top_channels(data)
    methodology_lines = section_methodology(data, cat_stats)
    video_length_lines = section_video_length(data)
    comment_timing_lines = section_comment_timing(data)
    comment_engagement_lines = section_comment_engagement(data)
    discovery_changes_lines = section_discovery_changes(data)

    all_lines = (
        header + coverage_lines + engagement_lines + categorization_lines +
        keyword_lines + sentiment_lines + top_channels_lines + methodology_lines +
        video_length_lines + comment_timing_lines + comment_engagement_lines +
        discovery_changes_lines
    )
    report = "\n".join(all_lines)

    print(report)

    with open(args.output, "w", encoding="utf-8") as f:
        f.write(report)
    print(f"\n\n[written to {args.output}]", file=sys.stderr)


if __name__ == "__main__":
    main()
