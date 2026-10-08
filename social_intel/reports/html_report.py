"""
HTML dashboard generation for the sakleshpur/youtube dataset. Read-only,
idempotent -- reads via social_intel.reports.data_loader, renders a
self-contained single-file HTML report (inline CSS/JS, Chart.js from CDN
only) every call. Ported from a one-off manually-built dashboard
(reports/sakleshpur_dashboard.html) -- that file is the literal template
for every section's structure, every chart, and every prose paragraph in
this module; only the embedded numbers become computed placeholders.
"""

import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from itertools import combinations
from string import Template

from social_intel.reports.data_loader import (
    load_dataset, load_categories, load_report_meta, find_surge_year,
    dominant_channel_in_category, sentiment_shift_narrative, compute_language_summary,
    comment_coverage_summary, reply_capture_summary, _parse_dt,
)
from social_intel.pipeline.readiness import check_full_tier_backfill_gate
from social_intel.reports.youtube_links import channel_url, video_url

CATEGORY_TABLE_LABELS = {
    "homestay_hospitality": "Homestay",
    "general_travel_vlog": "General travel",
    "trekking_outdoor": "Trekking",
    "coffee_estate_agriculture": "Coffee estate",
    "real_estate_land": "Real estate",
    "nature_wildlife": "Nature",
    "festivals_culture": "Festivals",
    "food_dining": "Food",
    "news_current_events": "News",
    "off_topic": "Off topic",
}

CATEGORY_CHART_LABELS = {
    "homestay_hospitality": "Homestay",
    "general_travel_vlog": "Gen. travel",
    "trekking_outdoor": "Trekking",
    "coffee_estate_agriculture": "Coffee est.",
    "real_estate_land": "Real estate",
    "nature_wildlife": "Nature",
    "festivals_culture": "Festivals",
    "food_dining": "Food",
    "news_current_events": "News",
    "off_topic": "Off topic",
}

SUBSCRIBER_TIERS_5 = [
    ("<100", 0, 100), ("100 to 1K", 100, 1000), ("1K to 10K", 1000, 10000),
    ("10K to 100K", 10000, 100000), ("100K+", 100000, None),
]

DURATION_BUCKETS = [
    ("Up to 5m", 0, 300), ("5 to 15m", 301, 900), ("15 to 30m", 901, 1800), ("30 to 60m", 1801, 3600),
]

GENERIC_LOCATION_TERMS = {
    "sakleshpur", "sakaleshpur", "sakleshpura", "karnataka", "hassan",
    "coorg", "chikmagalur", "western ghats",
}

SENTIMENT_TREND_QUARTERS = ["2021 Q1", "2022 Q3", "2023 Q3", "2024 Q3", "2025 Q3", "2026 Q3"]
COMMENT_VOL_QUARTERS = ["2024 Q4", "2025 Q1", "2025 Q2", "2025 Q3", "2025 Q4", "2026 Q2"]

# The narrative sections (Growth surge, Gaps) deliberately exclude these
# two categories -- off_topic is by definition not substantive content,
# and news_current_events has too few videos to be a meaningful supply/
# demand or growth signal. Matches the reference dashboard's own choice.
NARRATIVE_EXCLUDED_CATEGORIES = {"off_topic", "news_current_events"}

# Used by the Growth narrative to describe WHICH KIND of category is
# accelerating/plateauing without hardcoding specific category names or
# a specific location's outcome -- both tracked locations share this
# exact category taxonomy (config/locations.yaml), so the grouping
# itself is stable even though which group is actually growing varies
# per location/year and must be computed live.
COMMERCIAL_CATEGORIES = {"real_estate_land", "coffee_estate_agriculture"}
TOURISM_CATEGORIES = {"homestay_hospitality", "trekking_outdoor", "general_travel_vlog", "nature_wildlife"}

# Sentiment-by-category and Evergreen-by-category both spotlight this
# fixed set of six substantive categories, sorted by their own metric,
# rather than a generic top-N-by-volume cut -- matches the reference
# dashboard's curated selection for these two charts specifically.
SIX_TRACKED_CATEGORIES = {
    "homestay_hospitality", "general_travel_vlog", "trekking_outdoor",
    "coffee_estate_agriculture", "real_estate_land", "food_dining",
}


def _fmt_num(n) -> str:
    return f"{n:,}"


def _fmt_compact(n: float) -> str:
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n/1_000:.1f}K"
    return str(round(n))


def _median_lv_ratio(pairs: list[tuple[int, int]]):
    ratios = [100 * l / v for l, v in pairs if v > 0]
    if not ratios:
        return 0.0
    return round(statistics.median(ratios), 2)


def _tier_channels(data, tiers):
    videos_per_channel = defaultdict(int)
    for e in data["entities"].values():
        cid = e.get("channel_id")
        if cid:
            videos_per_channel[cid] += 1
    rows = []
    for label, lo, hi in tiers:
        tier_channels = [
            cid for cid, ch in data["channels"].items()
            if ch.get("subscriber_count") is not None and not ch.get("subscriber_count_hidden")
            and lo <= ch["subscriber_count"] < (hi if hi is not None else float("inf"))
        ]
        n = len(tier_channels)
        total_videos = sum(videos_per_channel.get(cid, 0) for cid in tier_channels)
        rows.append((label, n, total_videos))
    return rows


def _category_counts_and_views(data):
    cat_counts = Counter()
    cat_views = defaultdict(list)
    cat_channel_views = defaultdict(lambda: defaultdict(int))
    for pid, e in data["entities"].items():
        a = data["entity_analysis"].get(pid)
        cat = a.get("category") if a else None
        if cat:
            cat_counts[cat] += 1
        snap = data["snapshots"].get(pid)
        if cat and snap:
            cat_views[cat].append(snap["view_count"])
            cat_channel_views[cat][e.get("channel_id")] += snap["view_count"]
    return cat_counts, cat_views, cat_channel_views


def _yearly_upload_counts(entities, category=None, entity_analysis=None):
    yearly = Counter()
    for pid, e in entities.items():
        if category is not None:
            a = entity_analysis.get(pid) if entity_analysis else None
            if not a or a.get("category") != category:
                continue
        parsed = _parse_dt(e.get("published_at"))
        if parsed:
            yearly[parsed.year] += 1
    return yearly


def _quarterly_sentiment(data, quarters=None):
    quarter_comments = defaultdict(list)
    for c in data["comments"]:
        parsed = _parse_dt(c.get("published_at"))
        if parsed:
            q = f"{parsed.year} Q{(parsed.month-1)//3 + 1}"
            quarter_comments[q].append(c)

    out = {}
    keys = quarters if quarters is not None else sorted(quarter_comments.keys())
    for q in keys:
        comments = quarter_comments.get(q, [])
        q_labels = Counter()
        for c in comments:
            a = data["comment_analysis"].get(c["comment_id"])
            sentiment = a.get("sentiment") if a else None
            if sentiment:
                q_labels[sentiment["label"]] += 1
        n_q_comments = len(comments)
        pos = 100 * q_labels.get("positive", 0) / n_q_comments if n_q_comments else 0
        neg = 100 * q_labels.get("negative", 0) / n_q_comments if n_q_comments else 0
        out[q] = (len(comments), round(pos, 1), round(neg, 1))
    return out


MIN_COMMENTS_FOR_YEARLY_SENTIMENT = 100


def _provisional_banner_html(gate_result: dict) -> str:
    """Prominent, top-of-report notice when budget_tier="full" channels
    are still mid-backfill -- rendered right after <header>, before the
    reader reaches Introduction, so "final vs. provisional" is obvious
    within the first screen rather than buried in Limitations alongside
    the other (unrelated) caveats. Empty string when the gate passes --
    no banner on a genuinely final report."""
    if gate_result["passed"]:
        return ""
    channels = gate_result["incomplete_channels"]
    items = "".join(
        f"<li>{c['channel_title']} — {c['videos_checked_lifetime']} checked"
        + (f" of {c['channel_total_video_count']} ({c['pct_complete']}%)" if c["pct_complete"] is not None else " (total unknown)")
        + "</li>"
        for c in channels
    )
    return (
        '<div class="provisional-banner">'
        f"<strong>This report reflects a snapshot of in-progress data.</strong> "
        f"{len(channels)} full-tier channel(s) are not yet fully backfilled: "
        f"<ul>{items}</ul>"
        "Regenerate once backfill completes for a final version."
        "</div>"
    )


def _compute(data: dict, location: str, gate_result: dict) -> dict:
    meta = load_report_meta(location)
    entities = data["entities"]
    channels = data["channels"]
    comments = data["comments"]
    snapshots = data["snapshots"]
    n_entities = len(entities)
    n_channels = len(channels)
    n_comments = len(comments)
    n_with_stats = len(snapshots)

    v = {}
    v["location_display"] = meta["display_name"]
    v["location_district"] = meta["district"]
    v["location_region_description"] = meta["region_description"]
    v["provisional_banner_html"] = _provisional_banner_html(gate_result)

    # -- KPI strip / Introduction --
    total_views = sum(s["view_count"] for s in snapshots.values())
    v["videos_tracked"] = _fmt_num(n_entities)
    v["channels_tracked"] = _fmt_num(n_channels)
    v["total_views_compact"] = _fmt_compact(total_views)
    v["with_stats_count"] = _fmt_num(n_with_stats)
    v["with_stats_pct"] = round(100 * n_with_stats / n_entities, 1) if n_entities else 0
    v["comments_scored"] = _fmt_num(n_comments)

    ext_data = [(e.get("platform_ext") or {}).get("is_short") for e in entities.values()
                if (e.get("platform_ext") or {}).get("duration_seconds") is not None]
    n_with_duration = len(ext_data)
    n_shorts = sum(1 for s in ext_data if s)
    n_longform = n_with_duration - n_shorts
    v["with_duration_count"] = _fmt_num(n_with_duration)
    v["shorts_pct"] = round(100 * n_shorts / n_with_duration, 1) if n_with_duration else 0
    v["longform_pct"] = round(100 * n_longform / n_with_duration, 1) if n_with_duration else 0
    v["shorts_count"] = _fmt_num(n_shorts)
    v["longform_count"] = _fmt_num(n_longform)

    published_dates = [_parse_dt(e.get("published_at")) for e in entities.values()]
    published_dates = [d for d in published_dates if d is not None]
    if published_dates:
        v["date_range_start"] = min(published_dates).strftime("%B %Y")
        v["date_range_end"] = max(published_dates).strftime("%B %Y")
    else:
        v["date_range_start"] = v["date_range_end"] = "n/a"
    v["without_stats_count"] = _fmt_num(n_entities - n_with_stats)

    # -- Methodology --
    cat_counts, cat_views, cat_channel_views = _category_counts_and_views(data)
    off_topic_n = cat_counts.get("off_topic", 0)
    v["off_topic_count"] = _fmt_num(off_topic_n)
    v["off_topic_pct"] = round(100 * off_topic_n / n_entities, 1) if n_entities else 0

    v["discovery_query_count"] = len(meta["discovery_queries"])
    ascii_queries = [q for q in meta["discovery_queries"] if q.isascii()]
    non_ascii_queries = [q for q in meta["discovery_queries"] if not q.isascii()]
    example_terms = ascii_queries[:2] + non_ascii_queries[:1]
    v["discovery_query_examples"] = ", ".join(f'"{q}"' for q in example_terms)
    v["landmarks_list"] = ", ".join(meta["landmarks"]) if meta["landmarks"] else "confirmed local landmarks"
    v["festival_landmark_examples"] = ", ".join(meta["landmarks"][:2]) if meta["landmarks"] else "local heritage sites"

    # Web-search hydration is a SEPARATE, occasional recovery pass (see
    # method="web_search" in discovered_by) -- not every location has
    # had one run yet, so the sentence describing it must be
    # conditional and its counts computed live, not asserted as a fixed
    # "recovered 30 videos, 20 channels" (true only for Sakleshpur's
    # actual hydration run).
    web_search_entities = sum(
        1 for e in entities.values()
        if any(d.get("method") == "web_search" and d.get("location") == location for d in e.get("discovered_by", []))
    )
    web_search_channels = sum(
        1 for c in channels.values()
        if any(d.get("method") == "web_search" and d.get("location") == location for d in c.get("discovered_by", []))
    )
    if web_search_entities:
        v["web_search_hydration_note"] = (
            f" An independent web-search pass was run separately to capture content invisible to "
            f"YouTube's own search (which has documented non-deterministic result behavior); this pass "
            f"recovered {web_search_entities} additional videos across {web_search_channels} new channels "
            f"not found via the primary query set."
        )
    else:
        v["web_search_hydration_note"] = ""

    n_thin_entities = sum(1 for a in data["entity_analysis"].values() if a.get("thin_flag"))
    v["thin_flag_count"] = _fmt_num(n_thin_entities)
    v["thin_flag_pct"] = round(100 * n_thin_entities / n_entities, 1) if n_entities else 0

    sentiment_labeled = sum(
        1 for a in data["comment_analysis"].values() if a.get("sentiment")
    )
    n_unlabeled_comments = n_comments - sentiment_labeled
    v["unlabeled_comments_count"] = _fmt_num(n_unlabeled_comments)
    v["unlabeled_comments_pct"] = round(100 * n_unlabeled_comments / n_comments, 1) if n_comments else 0

    # Comments the PRIMARY classifier (Sarvam) resolved without needing
    # to fall through to a different provider -- computed live from
    # model_version's method-note suffix, not hardcoded to whatever
    # this ratio happened to be ("98.8%") when the report was first
    # hand-built.
    n_analyzed_comments = len(data["comment_analysis"])
    n_sarvam_resolved = sum(
        1 for a in data["comment_analysis"].values()
        if (a.get("model_version") or "").split("-")[-1].startswith("sarvam")
    )
    v["sentiment_primary_resolved_pct"] = (
        round(100 * n_sarvam_resolved / n_analyzed_comments, 1) if n_analyzed_comments else 0
    )

    # -- Growth --
    # The reference dashboard's Growth chart starts at 2017 and its table
    # at 2020 -- pre-2017 volume is a handful of videos/year (noise on a
    # bar chart), while cumulative still reflects the FULL history.
    yearly_counts = _yearly_upload_counts(entities)
    years = sorted(yearly_counts.keys())
    cumulative = 0
    cumulative_by_year = {}
    for year in years:
        cumulative += yearly_counts[year]
        cumulative_by_year[year] = cumulative

    table_years = [y for y in years if y >= 2020]
    yearly_rows_html = [
        f'<tr><td>{year}</td><td class="num">{_fmt_num(yearly_counts[year])}</td>'
        f'<td class="num">{_fmt_num(cumulative_by_year[year])}</td></tr>'
        for year in table_years
    ]
    v["growth_table_rows"] = "\n      ".join(yearly_rows_html)

    chart_years = [y for y in years if y >= 2017]
    v["growth_chart_labels"] = json.dumps([str(y) for y in chart_years])
    v["growth_chart_data"] = json.dumps([yearly_counts[y] for y in chart_years])

    cat_by_year = defaultdict(lambda: defaultdict(int))
    for pid, e in entities.items():
        parsed = _parse_dt(e.get("published_at"))
        if not parsed:
            continue
        a = data["entity_analysis"].get(pid)
        cat = a.get("category") if a else None
        if cat:
            cat_by_year[cat][parsed.year] += 1

    # Surge year is DETECTED, not assumed -- see find_surge_year()'s
    # docstring. Falls back to comparing the two most recent years if no
    # year clears the min-baseline threshold for a "surge" claim.
    surge_year = find_surge_year(yearly_counts)
    last_year = years[-1] if years else None
    surge_prev_year = (surge_year - 1) if surge_year else ((last_year - 1) if last_year else None)
    surge_target_year = surge_year or last_year

    net_changes = [
        (cat, cat_by_year[cat].get(surge_target_year, 0) - cat_by_year[cat].get(surge_prev_year, 0))
        for cat in cat_by_year
        if cat not in NARRATIVE_EXCLUDED_CATEGORIES
    ] if surge_target_year is not None else []
    net_changes.sort(key=lambda x: -x[1])
    surge_rows_html = []
    surge_labels, surge_data = [], []
    for cat, net in net_changes:
        if net == 0:
            continue
        label = CATEGORY_TABLE_LABELS.get(cat, cat)
        sign = "+" if net >= 0 else ""
        surge_rows_html.append(f'<tr><td>{label}</td><td class="num">{sign}{net}</td></tr>')
        surge_labels.append(CATEGORY_CHART_LABELS.get(cat, cat))
        surge_data.append(net)
    v["surge_table_rows"] = "\n      ".join(surge_rows_html)
    v["surge_chart_labels"] = json.dumps(surge_labels)
    v["surge_chart_data"] = json.dumps(surge_data)
    v["surge_period_label"] = (
        f"{surge_prev_year} to {surge_target_year}" if surge_target_year is not None else "recent years"
    )

    # -- Growth / "central findings" narrative: fully computed, no
    # location name, year, or category baked in -- see COMMERCIAL_
    # CATEGORIES/TOURISM_CATEGORIES above and find_surge_year()'s
    # docstring for why (this used to hardcode "2023" and "homestay
    # drove it, real estate/coffee estate are still growing", which was
    # true only for Sakleshpur's actual data).
    top_drivers = [CATEGORY_TABLE_LABELS.get(c, c) for c, net in net_changes[:2] if net > 0]
    surge_pct = 0
    if surge_year:
        prev_n = yearly_counts.get(surge_prev_year, 0)
        curr_n = yearly_counts.get(surge_year, 0)
        surge_pct = round(100 * (curr_n - prev_n) / prev_n) if prev_n else 0

    MIN_YOY_BASELINE = 3
    prev_full_year = (last_year - 1) if last_year is not None else None
    yoy_pairs = []
    for cat, yd in cat_by_year.items():
        if cat in NARRATIVE_EXCLUDED_CATEGORIES or prev_full_year is None:
            continue
        prev_c = yd.get(prev_full_year, 0)
        if prev_c < MIN_YOY_BASELINE:
            continue
        curr_c = yd.get(last_year, 0)
        pct = round(100 * (curr_c - prev_c) / prev_c)
        yoy_pairs.append((cat, pct))
    yoy_pairs.sort(key=lambda kv: -kv[1])
    growing = [(c, p) for c, p in yoy_pairs if p > 0][:2]
    declining = [(c, p) for c, p in yoy_pairs if p <= 0][-2:]

    def _cat_pct_list(pairs):
        return ", ".join(f"{CATEGORY_TABLE_LABELS.get(c, c)} ({'+' if p >= 0 else ''}{p}%)" for c, p in pairs)

    growing_is_commercial = bool(growing) and all(c in COMMERCIAL_CATEGORIES for c, _ in growing)
    declining_is_tourism = bool(declining) and all(c in TOURISM_CATEGORIES for c, _ in declining)
    commercial_framing = growing_is_commercial and declining_is_tourism

    # -- Executive-summary "central findings" sentence --
    if surge_year and top_drivers:
        surge_sentence = (
            f"content production around {v['location_display']} underwent a structural shift in {surge_year}, "
            f"growing {surge_pct}% in a single year, driven primarily by {' and '.join(top_drivers)}"
        )
    elif surge_year:
        surge_sentence = f"content production around {v['location_display']} grew sharply in {surge_year}"
    else:
        surge_sentence = (
            f"content production around {v['location_display']} has grown steadily, "
            f"without a single standout surge year"
        )

    if growing and declining:
        if commercial_framing:
            trend_sentence = (
                f"the categories still accelerating are commercial ({_cat_pct_list(growing)}) rather than "
                f"tourism ({_cat_pct_list(declining)}), which have plateaued or declined"
            )
        else:
            trend_sentence = (
                f"{_cat_pct_list(growing)} {'is' if len(growing) == 1 else 'are'} still growing year over year, "
                f"while {_cat_pct_list(declining)} {'has' if len(declining) == 1 else 'have'} plateaued or declined"
            )
    elif growing:
        trend_sentence = f"{_cat_pct_list(growing)} {'is' if len(growing) == 1 else 'are'} still growing year over year"
    else:
        trend_sentence = "no category shows a clear year-over-year growth trend yet"

    v["central_findings_note"] = f"The central findings are: {surge_sentence}; and {trend_sentence}."

    # -- Growth section body paragraph --
    if surge_year:
        prev_n = yearly_counts.get(surge_prev_year, 0)
        curr_n = yearly_counts.get(surge_year, 0)
        growth_lines = [
            f"Content production around {v['location_display']} was modest through {surge_prev_year} "
            f"({_fmt_num(prev_n)} uploads that year, {_fmt_num(cumulative_by_year.get(surge_prev_year, 0))} cumulative). "
            f"In {surge_year}, uploads {'increased' if curr_n >= prev_n else 'changed'} {surge_pct}% to {_fmt_num(curr_n)}, "
            f"and have {'remained near that level' if last_year and last_year > surge_year else 'stayed at that level'} since."
        ]
        if top_drivers:
            growth_lines.append(f"The {surge_year} surge was driven primarily by {' and '.join(top_drivers)} content.")
    else:
        growth_lines = [
            f"Content production around {v['location_display']} spans {years[0] if years else 'n/a'} "
            f"through {years[-1] if years else 'n/a'}, without one dominant surge year -- "
            f"growth has been comparatively gradual year to year."
        ]

    if growing and declining:
        growth_lines.append(
            f"Looking at {prev_full_year} to {last_year} specifically: {_cat_pct_list(growing)} "
            f"{'is' if len(growing) == 1 else 'are'} still posting year-over-year growth, while "
            f"{_cat_pct_list(declining)} {'has' if len(declining) == 1 else 'have'} plateaued or declined."
        )
        if commercial_framing:
            growth_lines.append(
                f"This indicates that the content ecosystem around {v['location_display']} is transitioning "
                f"from a tourism-discovery phase into an investment and commercial-interest phase."
            )
    v["growth_narrative"] = " ".join(growth_lines)

    # -- Format --
    by_format = {"Shorts": [], "Long-form": []}
    for pid, e in entities.items():
        ext = e.get("platform_ext") or {}
        short = ext.get("is_short")
        snap = snapshots.get(pid)
        if short is None or snap is None:
            continue
        key = "Shorts" if short else "Long-form"
        by_format[key].append(snap)

    # "Shorts vs long-form" counts/% use the duration-based split (same
    # as the KPI strip/Introduction's shorts_pct) -- not the stats-
    # snapshot-filtered by_format lists below, which exist only to
    # compute like/view ratios that inherently require a snapshot.
    v["shorts_stats_count"] = v["shorts_count"]
    v["longform_stats_count"] = v["longform_count"]
    v["shorts_stats_pct"] = v["shorts_pct"]
    v["longform_stats_pct"] = v["longform_pct"]
    v["cShorts_data"] = json.dumps([v["shorts_pct"], v["longform_pct"]])

    all_lv_ratios = {}
    for fmt in ["Shorts", "Long-form"]:
        pairs = [(s.get("like_count") or 0, s["view_count"]) for s in by_format[fmt] if s.get("like_count") is not None]
        all_lv_ratios[fmt] = _median_lv_ratio(pairs)
    v["shorts_median_lv"] = all_lv_ratios["Shorts"]
    v["longform_median_lv"] = all_lv_ratios["Long-form"]

    all_pairs = [(s.get("like_count") or 0, s["view_count"]) for s in
                 by_format["Shorts"] + by_format["Long-form"] if s.get("like_count") is not None]
    v["overall_median_lv"] = _median_lv_ratio(all_pairs)

    cat_format_pairs = defaultdict(lambda: {"Shorts": [], "Long-form": []})
    for pid, e in entities.items():
        ext = e.get("platform_ext") or {}
        short = ext.get("is_short")
        snap = snapshots.get(pid)
        a = data["entity_analysis"].get(pid)
        cat = a.get("category") if a else None
        if short is None or snap is None or cat is None:
            continue
        key = "Shorts" if short else "Long-form"
        if snap.get("like_count") is not None:
            cat_format_pairs[cat][key].append((snap["like_count"], snap["view_count"]))

    fmt_eng_cats = ["homestay_hospitality", "trekking_outdoor", "coffee_estate_agriculture",
                    "real_estate_land", "nature_wildlife", "general_travel_vlog"]
    fmt_eng_rows_html, fmt_eng_labels, fmt_eng_shorts, fmt_eng_long = [], [], [], []
    for cat in fmt_eng_cats:
        s_ratio = _median_lv_ratio(cat_format_pairs[cat]["Shorts"])
        l_ratio = _median_lv_ratio(cat_format_pairs[cat]["Long-form"])
        label = CATEGORY_TABLE_LABELS.get(cat, cat)
        fmt_eng_rows_html.append(
            f'<tr><td>{label}</td><td class="num">{s_ratio:.2f}</td><td class="num">{l_ratio:.2f}</td></tr>'
        )
        fmt_eng_labels.append(CATEGORY_CHART_LABELS.get(cat, cat))
        fmt_eng_shorts.append(s_ratio)
        fmt_eng_long.append(l_ratio)
    v["format_eng_table_rows"] = "\n      ".join(fmt_eng_rows_html)
    v["format_eng_chart_labels"] = json.dumps(fmt_eng_labels)
    v["format_eng_chart_shorts"] = json.dumps(fmt_eng_shorts)
    v["format_eng_chart_long"] = json.dumps(fmt_eng_long)

    bucket_snaps = {label: [] for label, _, _ in DURATION_BUCKETS}
    for pid, e in entities.items():
        ext = e.get("platform_ext") or {}
        short = ext.get("is_short")
        secs = ext.get("duration_seconds")
        snap = snapshots.get(pid)
        if short is not False or secs is None or snap is None:
            continue
        for label, lo, hi in DURATION_BUCKETS:
            if secs >= lo and (hi is None or secs <= hi):
                bucket_snaps[label].append(snap)
                break

    dur_rows_html, dur_labels, dur_data = [], [], []
    dur_median_by_label = {}
    for label, _, _ in DURATION_BUCKETS:
        snaps = bucket_snaps[label]
        views = [s["view_count"] for s in snaps]
        median_views = round(statistics.median(views)) if views else 0
        dur_median_by_label[label] = median_views
        dur_rows_html.append(
            f'<tr><td>{label.replace("m", " min")}</td><td class="num">{_fmt_num(len(snaps))}</td>'
            f'<td class="num">{_fmt_num(median_views)}</td></tr>'
        )
        dur_labels.append(label)
        dur_data.append(median_views)
    v["duration_table_rows"] = "\n      ".join(dur_rows_html)
    v["duration_chart_labels"] = json.dumps(dur_labels)
    v["duration_chart_data"] = json.dumps(dur_data)

    # Format Analysis narrative: gated on a minimum sample, and every
    # comparative claim computed live rather than assumed. Before this
    # fix, the paragraph unconditionally asserted "long-form beats
    # Shorts across every category" and "15 to 30 minutes has the
    # highest median views" regardless of whether either was true --
    # for Chikmagalur BEFORE duration_seconds/is_short existed at all
    # (never backfilled for this location), the whole paragraph
    # rendered a confident conclusion from a sample of zero; and even
    # with real data, "15 to 30 minutes" was hardcoded as "the best"
    # bucket when Chikmagalur's actual highest-median-views bucket is
    # 30 to 60 minutes.
    MIN_FORMAT_SAMPLE = 20
    total_format_n = len(by_format["Shorts"]) + len(by_format["Long-form"])

    if total_format_n < MIN_FORMAT_SAMPLE:
        v["format_narrative"] = (
            "Duration data is not yet available for enough of this location's videos to compare Shorts and "
            "long-form engagement -- this section will populate once more videos have both a duration "
            "classification and a stats snapshot."
        )
    else:
        lead = (
            f"Of the {v['with_duration_count']} videos with parseable duration data, {v['shorts_pct']}% are "
            f"classified as Shorts (183 seconds or under)."
        )

        longform_wins_overall = v["longform_median_lv"] > v["shorts_median_lv"]
        cat_checks = [
            (cat, _median_lv_ratio(cat_format_pairs[cat]["Long-form"]) > _median_lv_ratio(cat_format_pairs[cat]["Shorts"]))
            for cat in fmt_eng_cats
            if len(cat_format_pairs[cat]["Shorts"]) >= MIN_FORMAT_SAMPLE
            and len(cat_format_pairs[cat]["Long-form"]) >= MIN_FORMAT_SAMPLE
        ]
        winner_lv, loser_lv = (v["longform_median_lv"], v["shorts_median_lv"]) if longform_wins_overall \
            else (v["shorts_median_lv"], v["longform_median_lv"])
        winner_label, loser_label = ("Long-form", "Shorts") if longform_wins_overall else ("Shorts", "Long-form")
        if cat_checks and all(wins == longform_wins_overall for _, wins in cat_checks):
            scope = "across every category with sufficient sample size"
        elif cat_checks:
            n_agree = sum(1 for _, wins in cat_checks if wins == longform_wins_overall)
            scope = f"in {n_agree} of {len(cat_checks)} categories with sufficient sample size to check"
        else:
            scope = "overall (no individual category currently has enough sample size in both formats to check)"
        format_clause = (
            f"{winner_label} videos achieve a higher like-to-view conversion rate than {loser_label} "
            f"{scope} ({winner_lv}% median versus {loser_lv}%)."
        )

        buckets_with_data = [(label, dur_median_by_label[label]) for label, _, _ in DURATION_BUCKETS if bucket_snaps[label]]
        bucket_clause = ""
        if buckets_with_data:
            best_view_label, best_view_median = max(buckets_with_data, key=lambda kv: kv[1])
            best_view_lv = _median_lv_ratio(
                [(s.get("like_count") or 0, s["view_count"]) for s in bucket_snaps[best_view_label]
                 if s.get("like_count") is not None]
            )
            bucket_clause = (
                f" Within long-form content, videos in the {best_view_label.replace('m', ' min')} range show "
                f"the highest median view count ({_fmt_num(best_view_median)}) and a {best_view_lv}% "
                f"like-to-view ratio among long-form duration buckets."
            )

        v["format_narrative"] = f"{lead} {format_clause}{bucket_clause}"

    # -- Categories --
    dominant_cat, dominant_n = cat_counts.most_common(1)[0] if cat_counts else (None, 0)
    dominant_pct = round(100 * dominant_n / n_entities, 1) if n_entities else 0
    v["dominant_category_label"] = CATEGORY_TABLE_LABELS.get(dominant_cat, dominant_cat or "")
    v["dominant_category_count"] = _fmt_num(dominant_n)
    v["dominant_category_pct"] = dominant_pct

    categories = load_categories(location)
    cat_avg = {cat: (round(statistics.mean(cat_views[cat])) if cat_views.get(cat) else 0) for cat in categories}
    dominant_avg_rank = sorted(cat_avg.items(), key=lambda kv: -kv[1])
    rank_of_dominant = next((i + 1 for i, (c, _) in enumerate(dominant_avg_rank) if c == dominant_cat), None)
    v["dominant_category_avg_views"] = _fmt_num(cat_avg.get(dominant_cat, 0))
    v["dominant_category_avg_rank"] = rank_of_dominant or 0

    n_concentrated = 0
    concentration_rows = []
    for cat in categories:
        channel_views_map = cat_channel_views.get(cat, {})
        total_cat_views = sum(channel_views_map.values())
        if not total_cat_views:
            continue
        top_cid, top_views = max(channel_views_map.items(), key=lambda kv: kv[1])
        share = top_views / total_cat_views
        if share >= 0.25:
            n_concentrated += 1
            ch = channels.get(top_cid, {})
            concentration_rows.append((cat, ch.get("channel_title", "?"), top_cid, share))
    v["n_concentrated_categories"] = n_concentrated
    v["n_total_categories"] = len(categories)

    cat_rows_html, cat_vol_labels, cat_vol_data = [], [], []
    for cat, n in cat_counts.most_common():
        label = CATEGORY_TABLE_LABELS.get(cat, cat)
        pct = round(100 * n / n_entities, 1) if n_entities else 0
        cat_rows_html.append(f'<tr><td>{label}</td><td class="num">{_fmt_num(n)}</td><td class="num">{pct}%</td></tr>')
        cat_vol_labels.append(CATEGORY_CHART_LABELS.get(cat, cat))
        cat_vol_data.append(n)
    v["cat_vol_table_rows"] = "\n      ".join(cat_rows_html)
    v["cat_vol_chart_labels"] = json.dumps(cat_vol_labels)
    v["cat_vol_chart_data"] = json.dumps(cat_vol_data)

    cat_views_ranked = sorted(
        ((cat, cat_avg.get(cat, 0), round(statistics.median(cat_views[cat])) if cat_views.get(cat) else 0)
         for cat in categories if cat_views.get(cat)),
        key=lambda r: -r[1],
    )
    cat_views_rows_html, cat_views_labels, cat_views_data = [], [], []
    for cat, avg, median in cat_views_ranked:
        label = CATEGORY_TABLE_LABELS.get(cat, cat)
        cat_views_rows_html.append(
            f'<tr><td>{label}</td><td class="num">{_fmt_num(avg)}</td><td class="num">{_fmt_num(median)}</td></tr>'
        )
        cat_views_labels.append(CATEGORY_CHART_LABELS.get(cat, cat))
        cat_views_data.append(avg)
    v["cat_views_table_rows"] = "\n      ".join(cat_views_rows_html)
    v["cat_views_chart_labels"] = json.dumps(cat_views_labels)
    v["cat_views_chart_data"] = json.dumps(cat_views_data)

    concentration_rows.sort(key=lambda r: -r[3])
    conc_rows_html, conc_labels, conc_data = [], [], []
    for cat, ch_title, cid, share in concentration_rows:
        label = CATEGORY_TABLE_LABELS.get(cat, cat)
        url = channel_url(cid)
        conc_rows_html.append(
            f'<tr><td>{label}</td><td><a class="ref" href="{url}" target="_blank" rel="noopener">{ch_title}</a></td>'
            f'<td class="num">{round(share*100)}%</td></tr>'
        )
        conc_labels.append(CATEGORY_CHART_LABELS.get(cat, cat))
        conc_data.append(round(share * 100))
    v["concentration_table_rows"] = "\n      ".join(conc_rows_html)
    v["concentration_chart_labels"] = json.dumps(conc_labels)
    v["concentration_chart_data"] = json.dumps(conc_data)

    # -- Channels --
    videos_per_channel = defaultdict(int)
    views_per_channel = defaultdict(int)
    for pid, e in entities.items():
        cid = e.get("channel_id")
        if not cid:
            continue
        videos_per_channel[cid] += 1
        snap = snapshots.get(pid)
        if snap:
            views_per_channel[cid] += snap["view_count"]

    all_views_sorted = sorted((s["view_count"] for s in snapshots.values()), reverse=True)
    total_views_all = sum(all_views_sorted)
    top1_n = round(0.01 * len(all_views_sorted))
    top1_share = round(100 * sum(all_views_sorted[:top1_n]) / total_views_all, 1) if total_views_all else 0
    top10_n = round(0.10 * len(all_views_sorted))
    top10_share = round(100 * sum(all_views_sorted[:top10_n]) / total_views_all, 1) if total_views_all else 0
    v["top1_pct_video_count"] = top1_n
    v["top1_pct_share"] = top1_share
    v["top10_pct_video_count"] = top10_n
    v["top10_pct_share"] = top10_share
    v["n_with_stats_for_views"] = _fmt_num(n_with_stats)

    ranked_channels = sorted(channels.items(), key=lambda kv: -views_per_channel.get(kv[0], 0))
    top_channel_cid, top_channel = ranked_channels[0] if ranked_channels else (None, {})
    top_channel_views = views_per_channel.get(top_channel_cid, 0)
    v["top_channel_name"] = top_channel.get("channel_title", "?")
    v["top_channel_url"] = channel_url(top_channel_cid) if top_channel_cid else "#"
    # None (not yet backfilled) must render as "not yet available", not
    # a bare "0 subscribers" -- see dominant_channel_in_category()'s
    # same fix; this call site had the identical `or 0` coercion bug.
    top_channel_subs_raw = top_channel.get("subscriber_count")
    v["top_channel_subs"] = f"{_fmt_num(top_channel_subs_raw)} subscribers" if top_channel_subs_raw is not None \
        else "subscriber count not yet available"
    v["top_channel_views_pct"] = round(100 * top_channel_views / total_views_all, 1) if total_views_all else 0
    v["top_channel_video_count"] = videos_per_channel.get(top_channel_cid, 0)

    top_video = None
    top_video_views = -1
    for pid in entities:
        e = entities[pid]
        if e.get("channel_id") != top_channel_cid:
            continue
        snap = snapshots.get(pid)
        if snap and snap["view_count"] > top_video_views:
            top_video_views = snap["view_count"]
            top_video = (pid, e)
    if top_video:
        v["top_video_title"] = top_video[1].get("title", "")
        v["top_video_url"] = video_url(top_video[0])
        v["top_video_views"] = _fmt_num(top_video_views)
    else:
        v["top_video_title"] = ""
        v["top_video_url"] = "#"
        v["top_video_views"] = "0"

    tier_rows = _tier_channels(data, SUBSCRIBER_TIERS_5)
    mid_tier = next((r for r in tier_rows if r[0] == "1K to 10K"), ("1K to 10K", 0, 0))
    v["mid_tier_channels"] = mid_tier[1]
    v["mid_tier_videos"] = _fmt_num(mid_tier[2])
    big_tier = next((r for r in tier_rows if r[0] == "100K+"), ("100K+", 0, 0))
    v["big_tier_channels"] = big_tier[1]
    v["big_tier_videos"] = big_tier[2]

    top_channels_rows_html, top_ch_labels, top_ch_data = [], [], []
    for cid, ch in ranked_channels[:5]:
        views = views_per_channel.get(cid, 0)
        url = channel_url(cid)
        top_channels_rows_html.append(
            f'<tr><td><a class="ref" href="{url}" target="_blank" rel="noopener">{ch.get("channel_title", "?")}</a></td>'
            f'<td class="num">{_fmt_num(views)}</td></tr>'
        )
        top_ch_labels.append(ch.get("channel_title", "?"))
        top_ch_data.append(views)
    v["top_channels_table_rows"] = "\n      ".join(top_channels_rows_html)
    v["top_channels_chart_labels"] = json.dumps(top_ch_labels)
    v["top_channels_chart_data"] = json.dumps(top_ch_data)

    tier_rows_html = [
        f'<tr><td>{label}</td><td class="num">{n}</td><td class="num">{_fmt_num(total_videos)}</td></tr>'
        for label, n, total_videos in tier_rows
    ]
    v["sub_tiers_table_rows"] = "\n      ".join(tier_rows_html)
    v["sub_tiers_chart_labels"] = json.dumps([r[0] for r in tier_rows])
    v["sub_tiers_chart_data"] = json.dumps([r[1] for r in tier_rows])

    v["pareto_table_rows"] = (
        f'<tr><td>Top 1%</td><td class="num">{top1_n}</td><td class="num">{top1_share}%</td></tr>\n'
        f'      <tr><td>Top 5%</td><td class="num">{round(0.05*len(all_views_sorted))}</td>'
        f'<td class="num">{round(100*sum(all_views_sorted[:round(0.05*len(all_views_sorted))])/total_views_all, 1) if total_views_all else 0}%</td></tr>\n'
        f'      <tr><td>Top 10%</td><td class="num">{top10_n}</td><td class="num">{top10_share}%</td></tr>'
    )
    top5_n = round(0.05 * len(all_views_sorted))
    top5_share = round(100 * sum(all_views_sorted[:top5_n]) / total_views_all, 1) if total_views_all else 0
    v["pareto_chart_data"] = json.dumps([top1_share, top5_share, top10_share])

    # -- Efficiency --
    cat_ratios = defaultdict(list)
    cat_subs = defaultdict(list)
    for pid, e in entities.items():
        snap = snapshots.get(pid)
        a = data["entity_analysis"].get(pid)
        cat = a.get("category") if a else None
        if snap is None or cat is None:
            continue
        ch = channels.get(e.get("channel_id"))
        sub = ch.get("subscriber_count") if ch else None
        if not sub or (ch and ch.get("subscriber_count_hidden")):
            continue
        cat_ratios[cat].append(snap["view_count"] / sub)
        cat_subs[cat].append(sub)

    eff_rows = sorted(
        ((cat, round(statistics.median(ratios), 3), round(statistics.median(cat_subs[cat])))
         for cat, ratios in cat_ratios.items()),
        key=lambda r: -r[1],
    )
    eff_rows_html, eff_labels, eff_data = [], [], []
    for cat, ratio, median_subs in eff_rows:
        label = CATEGORY_TABLE_LABELS.get(cat, cat)
        eff_rows_html.append(
            f'<tr><td>{label}</td><td class="num">{ratio:.3f}</td><td class="num">{_fmt_num(median_subs)}</td></tr>'
        )
        eff_labels.append(CATEGORY_CHART_LABELS.get(cat, cat))
        eff_data.append(ratio)
    v["efficiency_table_rows"] = "\n      ".join(eff_rows_html)
    v["efficiency_chart_labels"] = json.dumps(eff_labels)
    v["efficiency_chart_data"] = json.dumps(eff_data)
    v["efficiency_lowest_index"] = len(eff_rows) - 1 if eff_rows else 0

    if eff_rows:
        v["efficiency_top1_cat"] = CATEGORY_TABLE_LABELS.get(eff_rows[0][0], eff_rows[0][0])
        v["efficiency_top1_ratio"] = eff_rows[0][1]
        v["efficiency_top2_cat"] = CATEGORY_TABLE_LABELS.get(eff_rows[1][0], eff_rows[1][0]) if len(eff_rows) > 1 else ""
        v["efficiency_top2_ratio"] = eff_rows[1][1] if len(eff_rows) > 1 else 0
        v["efficiency_top3_cat"] = CATEGORY_TABLE_LABELS.get(eff_rows[2][0], eff_rows[2][0]) if len(eff_rows) > 2 else ""
        v["efficiency_top3_ratio"] = eff_rows[2][1] if len(eff_rows) > 2 else 0
        v["efficiency_lowest_cat"] = CATEGORY_TABLE_LABELS.get(eff_rows[-1][0], eff_rows[-1][0])
        v["efficiency_lowest_ratio"] = eff_rows[-1][1]
        v["efficiency_lowest_median_subs"] = _fmt_num(eff_rows[-1][2])
    else:
        for k in ["efficiency_top1_cat", "efficiency_top2_cat", "efficiency_top3_cat", "efficiency_lowest_cat"]:
            v[k] = ""
        for k in ["efficiency_top1_ratio", "efficiency_top2_ratio", "efficiency_top3_ratio", "efficiency_lowest_ratio"]:
            v[k] = 0
        v["efficiency_lowest_median_subs"] = "0"

    # Distorting-channel example for the Efficiency paragraph: whichever
    # channel actually dominates the LOWEST-ratio category's video
    # volume in THIS dataset, computed live via
    # dominant_channel_in_category() -- not a channel named literally in
    # the prose (the original hand-built dashboard hardcoded "Stone
    # Valley Resorts", which isn't guaranteed to exist, let alone
    # dominate, in a different location's dataset; when it doesn't
    # exist under the current location, the paragraph used to silently
    # render "0 subscribers, 0 videos in scope, 0%" instead of failing).
    dom = dominant_channel_in_category(data, eff_rows[-1][0]) if eff_rows else None
    if dom and dom["share_of_category_pct"] >= 25:
        subs_str = f'{_fmt_num(dom["subscriber_count"])} subscribers' if dom["subscriber_count"] is not None \
            else "subscriber count not yet available"
        v["dist_channel_note"] = (
            f' but this figure is influenced by <a class="ref" href="{channel_url(dom["channel_id"])}" '
            f'target="_blank" rel="noopener">{dom["channel_title"]}</a> ({subs_str}, '
            f'{_fmt_num(dom["video_count_in_category"])} videos in scope), which contributes '
            f'{dom["share_of_category_pct"]}% of the category\'s video volume. Excluding this single channel '
            f'would materially change the {v.get("efficiency_lowest_cat", "")} efficiency figure, but the '
            f'distortion is presented here for transparency rather than silently corrected.'
        )
    else:
        v["dist_channel_note"] = "."

    # Example in-progress channel for the Limitations "Channel
    # backfill" paragraph: whichever incomplete channel has captured
    # the most videos so far (a meaningful, non-trivial example),
    # computed live rather than naming one specific channel.
    incomplete_channels = sorted(
        ((cid, ch) for cid, ch in channels.items() if ch.get("history_complete") is not True),
        key=lambda kv: -videos_per_channel.get(kv[0], 0),
    )
    if incomplete_channels:
        ex_cid, ex_ch = incomplete_channels[0]
        total_videos = ex_ch.get("channel_total_video_count")
        estimate_str = (
            f'of an estimated {_fmt_num(total_videos)} videos enumerated so far'
            if total_videos else "so far (lifetime total not yet available)"
        )
        v["backfill_example_note"] = (
            f', including <a class="ref" href="{channel_url(ex_cid)}" target="_blank" rel="noopener">'
            f'{ex_ch.get("channel_title", "?")}</a> ({_fmt_num(videos_per_channel.get(ex_cid, 0))} {estimate_str})'
        )
    else:
        v["backfill_example_note"] = ""

    # -- Sentiment --
    labels_overall = Counter()
    for a in data["comment_analysis"].values():
        sentiment = a.get("sentiment")
        if sentiment:
            labels_overall[sentiment["label"]] += 1
    # Denominator is ALL comments, not just the labeled subset -- the ~0.4%
    # with no final sentiment label still count against the total.
    sent_pcts = {}
    for label in ["positive", "neutral", "negative", "mixed"]:
        n = labels_overall.get(label, 0)
        sent_pcts[label] = round(100 * n / n_comments, 1) if n_comments else 0
    v["sent_positive_count"] = _fmt_num(labels_overall.get("positive", 0))
    v["sent_positive_pct"] = sent_pcts["positive"]
    v["sent_neutral_count"] = _fmt_num(labels_overall.get("neutral", 0))
    v["sent_neutral_pct"] = sent_pcts["neutral"]
    v["sent_negative_count"] = _fmt_num(labels_overall.get("negative", 0))
    v["sent_negative_pct"] = sent_pcts["negative"]
    v["sent_mixed_count"] = _fmt_num(labels_overall.get("mixed", 0))
    v["sent_mixed_pct"] = sent_pcts["mixed"]
    v["cSentOverall_data"] = json.dumps([sent_pcts["positive"], sent_pcts["neutral"], sent_pcts["negative"], sent_pcts["mixed"]])

    cat_comments = defaultdict(list)
    for c in comments:
        video = entities.get(c.get("platform_id"))
        video_analysis = data["entity_analysis"].get(c.get("platform_id")) if video else None
        cat = video_analysis.get("category") if video_analysis else None
        if cat:
            cat_comments[cat].append(c)

    sent_cat_computed = []
    for cat in SIX_TRACKED_CATEGORIES:
        cs = cat_comments.get(cat, [])
        cat_labels = Counter()
        for c in cs:
            a = data["comment_analysis"].get(c["comment_id"])
            sentiment = a.get("sentiment") if a else None
            if sentiment:
                cat_labels[sentiment["label"]] += 1
        n_cat_comments = len(cs)
        pos = round(100 * cat_labels.get("positive", 0) / n_cat_comments, 1) if n_cat_comments else 0
        neu = round(100 * cat_labels.get("neutral", 0) / n_cat_comments, 1) if n_cat_comments else 0
        neg = round(100 * cat_labels.get("negative", 0) / n_cat_comments, 1) if n_cat_comments else 0
        sent_cat_computed.append((cat, len(cs), pos, neu, neg))
    sent_cat_computed.sort(key=lambda r: -r[2])

    sent_cat_rows_html, sent_cat_labels, sent_cat_pos, sent_cat_neu, sent_cat_neg = [], [], [], [], []
    for cat, n_cs, pos, neu, neg in sent_cat_computed:
        label = CATEGORY_TABLE_LABELS.get(cat, cat)
        sent_cat_rows_html.append(
            f'<tr><td>{label}</td><td class="num">{pos}</td><td class="num">{neu}</td><td class="num">{neg}</td></tr>'
        )
        sent_cat_labels.append(CATEGORY_CHART_LABELS.get(cat, cat))
        sent_cat_pos.append(pos)
        sent_cat_neu.append(neu)
        sent_cat_neg.append(neg)
    v["sent_cat_table_rows"] = "\n      ".join(sent_cat_rows_html)
    v["sent_cat_chart_labels"] = json.dumps(sent_cat_labels)
    v["sent_cat_chart_pos"] = json.dumps(sent_cat_pos)
    v["sent_cat_chart_neu"] = json.dumps(sent_cat_neu)
    v["sent_cat_chart_neg"] = json.dumps(sent_cat_neg)

    sent_trend = _quarterly_sentiment(data, SENTIMENT_TREND_QUARTERS)
    trend_rows_html, trend_pos, trend_neg = [], [], []
    for q in SENTIMENT_TREND_QUARTERS:
        _, pos, neg = sent_trend.get(q, (0, 0, 0))
        trend_rows_html.append(f'<tr><td>{q}</td><td class="num">{pos}</td><td class="num">{neg}</td></tr>')
        trend_pos.append(pos)
        trend_neg.append(neg)
    v["sent_trend_table_rows"] = "\n      ".join(trend_rows_html)
    v["sent_trend_chart_labels"] = json.dumps(SENTIMENT_TREND_QUARTERS)
    v["sent_trend_chart_pos"] = json.dumps(trend_pos)
    v["sent_trend_chart_neg"] = json.dumps(trend_neg)

    # Which categories actually explain the year-over-year sentiment
    # shift is computed LIVE per location via sentiment_shift_narrative()
    # (data_loader.py) -- see that function's docstring for why this
    # used to hardcode "general_travel_vlog vs real_estate_land +
    # coffee_estate_agriculture" as THE explanation regardless of
    # location, which was Sakleshpur's real, verified story but was
    # inherited into other locations' reports without checking whether
    # it explained their numbers.
    v["sentiment_trend_note"] = sentiment_shift_narrative(data) or (
        f'Fewer than two years currently have {MIN_COMMENTS_FOR_YEARLY_SENTIMENT}+ scored comments, '
        f'so a year-over-year sentiment trend cannot be cited yet.'
    )

    # -- Keywords --
    keyword_cat_counts = defaultdict(Counter)
    cooccurrence = Counter()
    for pid, a in data["entity_analysis"].items():
        cat = a.get("category")
        if not cat:
            continue
        raw_keywords = a.get("keywords") or []
        norm_keywords = sorted({kw.strip().lower() for kw in raw_keywords if kw and kw.strip()})
        for kw in norm_keywords:
            keyword_cat_counts[kw][cat] += 1
        for kw_a, kw_b in combinations(norm_keywords, 2):
            cooccurrence[(kw_a, kw_b)] += 1

    keyword_totals = {kw: sum(cats.values()) for kw, cats in keyword_cat_counts.items()}
    bridging = []
    for kw, cats in keyword_cat_counts.items():
        n_cats = len(cats)
        top_cat, top_count = cats.most_common(1)[0]
        top_pct = top_count / keyword_totals[kw]
        if n_cats >= 5 and top_pct < 0.5:
            bridging.append((kw, keyword_totals[kw], n_cats))
    bridging.sort(key=lambda r: -r[1])
    bridging_top8 = bridging[:8]

    kw_rows_html, kw_labels, kw_data = [], [], []
    for kw, freq, n_cats in bridging_top8:
        kw_rows_html.append(f'<tr><td>{kw}</td><td class="num">{_fmt_num(freq)}</td><td class="num">{n_cats}</td></tr>')
        kw_labels.append(kw)
        kw_data.append(freq)
    v["keywords_table_rows"] = "\n      ".join(kw_rows_html)
    v["keywords_chart_labels"] = json.dumps(kw_labels)
    v["keywords_chart_data"] = json.dumps(kw_data)

    def _cooc(a, b):
        key = tuple(sorted((a, b)))
        return cooccurrence.get(key, 0)

    # Regional-corridor narrative: which OTHER tracked locations this
    # one's content is consistently co-mentioned with, driven by
    # report_meta.neighboring_terms (config/locations.yaml) rather than
    # a hardcoded pair -- Sakleshpur's report used to always cite
    # "Coorg" and "Chikmagalur" by name regardless of which location
    # was actually being reported on.
    location_kw = location.lower()
    neighbor_cooc = [(term, _cooc(location_kw, term.lower())) for term in meta["neighboring_terms"]]
    neighbor_cooc = [(t, n) for t, n in neighbor_cooc if n > 0]
    if neighbor_cooc:
        neighbor_list = ", ".join(f"{t.title()} ({_fmt_num(n)} co-occurrences across videos)" for t, n in neighbor_cooc)
        corridor_parts = [v["location_display"].split(",")[0]] + [t.title() for t, _ in neighbor_cooc]
        corridor_names = (
            corridor_parts[0] if len(corridor_parts) == 1
            else f"{', '.join(corridor_parts[:-1])} and {corridor_parts[-1]}" if len(corridor_parts) > 2
            else " and ".join(corridor_parts)
        )
        v["cooccurrence_note"] = (
            f' Notably, {v["location_display"]} is consistently co-mentioned with {neighbor_list}, indicating '
            f'that audiences and creators treat these locations as a connected regional set rather than '
            f'independent destinations. This has implications for positioning: content and marketing framed '
            f'around the "{corridor_names} corridor" aligns with how the audience already thinks about the geography.'
        )
    else:
        v["cooccurrence_note"] = ""

    # -- Gaps --
    gap_cat_views = defaultdict(list)
    for pid, e in entities.items():
        a = data["entity_analysis"].get(pid)
        cat = a.get("category") if a else None
        snap = snapshots.get(pid)
        if cat and snap:
            gap_cat_views[cat].append(snap["view_count"])

    gap_rows = [
        (cat, len(views), round(statistics.mean(views)))
        for cat, views in gap_cat_views.items()
        if cat not in NARRATIVE_EXCLUDED_CATEGORIES
    ]
    gap_rows.sort(key=lambda r: -r[2])

    supply_ranked = sorted(gap_rows, key=lambda r: -r[1])
    supply_rows_html, supply_labels, supply_data = [], [], []
    for cat, n, avg in supply_ranked:
        label = CATEGORY_TABLE_LABELS.get(cat, cat)
        supply_rows_html.append(f'<tr><td>{label}</td><td class="num">{_fmt_num(n)}</td></tr>')
        supply_labels.append(CATEGORY_CHART_LABELS.get(cat, cat))
        supply_data.append(n)
    v["gaps_supply_table_rows"] = "\n      ".join(supply_rows_html)
    v["gaps_supply_chart_labels"] = json.dumps(supply_labels)
    v["gaps_supply_chart_data"] = json.dumps(supply_data)

    demand_rows_html, demand_labels, demand_data = [], [], []
    for cat, n, avg in gap_rows:
        label = CATEGORY_TABLE_LABELS.get(cat, cat)
        demand_rows_html.append(f'<tr><td>{label}</td><td class="num">{_fmt_num(avg)}</td></tr>')
        demand_labels.append(CATEGORY_CHART_LABELS.get(cat, cat))
        demand_data.append(avg)
    v["gaps_demand_table_rows"] = "\n      ".join(demand_rows_html)
    v["gaps_demand_chart_labels"] = json.dumps(demand_labels)
    v["gaps_demand_chart_data"] = json.dumps(demand_data)

    food_row = next((r for r in gap_rows if r[0] == "food_dining"), None)
    v["food_supply_count"] = _fmt_num(food_row[1]) if food_row else "0"
    v["food_avg_views"] = _fmt_num(food_row[2]) if food_row else "0"

    food_channel_views = defaultdict(int)
    for pid, e in entities.items():
        a = data["entity_analysis"].get(pid)
        if not a or a.get("category") != "food_dining":
            continue
        snap = snapshots.get(pid)
        if snap:
            food_channel_views[e.get("channel_id")] += snap["view_count"]
    if food_channel_views:
        food_top_cid, food_top_views = max(food_channel_views.items(), key=lambda kv: kv[1])
        food_total_views = sum(food_channel_views.values())
        v["food_top_channel_name"] = channels.get(food_top_cid, {}).get("channel_title", "?")
        v["food_top_channel_url"] = channel_url(food_top_cid)
        v["food_top_channel_share_pct"] = round(100 * food_top_views / food_total_views) if food_total_views else 0
        food_excl_views = [
            snapshots[pid]["view_count"] for pid, e in entities.items()
            if (data["entity_analysis"].get(pid) or {}).get("category") == "food_dining"
            and e.get("channel_id") != food_top_cid and pid in snapshots
        ]
        v["food_excl_top_avg_views"] = _fmt_num(round(statistics.mean(food_excl_views))) if food_excl_views else "0"
    else:
        v["food_top_channel_name"] = ""
        v["food_top_channel_url"] = "#"
        v["food_top_channel_share_pct"] = 0
        v["food_excl_top_avg_views"] = "0"

    homestay_row = next((r for r in gap_rows if r[0] == "homestay_hospitality"), None)
    v["homestay_supply_count"] = _fmt_num(homestay_row[1]) if homestay_row else "0"
    v["homestay_avg_views"] = _fmt_num(homestay_row[2]) if homestay_row else "0"
    v["homestay_avg_rank"] = (
        [r[0] for r in gap_rows].index("homestay_hospitality") + 1 if homestay_row else 0
    )
    trekking_row = next((r for r in gap_rows if r[0] == "trekking_outdoor"), None)
    v["trekking_supply_count"] = _fmt_num(trekking_row[1]) if trekking_row else "0"
    v["trekking_avg_views"] = _fmt_num(trekking_row[2]) if trekking_row else "0"

    # -- Real Estate Deep Dive --
    re_entities = {
        pid: e for pid, e in entities.items()
        if (data["entity_analysis"].get(pid) or {}).get("category") == "real_estate_land"
    }
    v["re_total_videos"] = _fmt_num(len(re_entities))
    re_channel_counts = Counter(e.get("channel_id") for e in re_entities.values())
    if re_channel_counts:
        re_top_cid, re_top_n = re_channel_counts.most_common(1)[0]
        v["re_top_channel_name"] = channels.get(re_top_cid, {}).get("channel_title", "?")
        v["re_top_channel_url"] = channel_url(re_top_cid)
        v["re_top_channel_pct"] = round(100 * re_top_n / len(re_entities)) if re_entities else 0
    else:
        v["re_top_channel_name"] = ""
        v["re_top_channel_url"] = "#"
        v["re_top_channel_pct"] = 0

    re_keyword_counts = Counter()
    for pid in re_entities:
        a = data["entity_analysis"].get(pid)
        for kw in (a.get("keywords") or []) if a else []:
            norm = kw.strip().lower()
            if norm and norm not in GENERIC_LOCATION_TERMS:
                re_keyword_counts[norm] += 1
    top_re_keywords = re_keyword_counts.most_common(5)
    v["re_keyword_list"] = ", ".join(f'"{kw}" ({n})' for kw, n in top_re_keywords)

    re_comments = [c for c in comments if c.get("platform_id") in re_entities]
    re_labels = Counter()
    for c in re_comments:
        a = data["comment_analysis"].get(c["comment_id"])
        sentiment = a.get("sentiment") if a else None
        if sentiment:
            re_labels[sentiment["label"]] += 1
    n_re_comments = len(re_comments)
    v["re_neutral_pct"] = round(100 * re_labels.get("neutral", 0) / n_re_comments, 1) if n_re_comments else 0
    v["re_positive_pct"] = round(100 * re_labels.get("positive", 0) / n_re_comments, 1) if n_re_comments else 0
    v["re_negative_pct"] = round(100 * re_labels.get("negative", 0) / n_re_comments, 1) if n_re_comments else 0
    v["re_median_comment_length"] = (
        round(statistics.median([len(c.get("text_original", "")) for c in re_comments])) if re_comments else 0
    )

    re_with_stats = [pid for pid in re_entities if pid in snapshots]
    re_channel_views = defaultdict(int)
    for pid in re_with_stats:
        re_channel_views[re_entities[pid].get("channel_id")] += snapshots[pid]["view_count"]
    re_top_channels = sorted(re_channel_counts.items(), key=lambda kv: -kv[1])[:5]
    re_ch_rows_html, re_ch_labels, re_ch_data = [], [], []
    for cid, n in re_top_channels:
        ch = channels.get(cid, {})
        views = re_channel_views.get(cid, 0)
        url = channel_url(cid)
        re_ch_rows_html.append(
            f'<tr><td><a class="ref" href="{url}" target="_blank" rel="noopener">{ch.get("channel_title", "?")}</a></td>'
            f'<td class="num">{n}</td><td class="num">{_fmt_num(views)}</td></tr>'
        )
        re_ch_labels.append(ch.get("channel_title", "?"))
        re_ch_data.append(n)
    v["re_channels_table_rows"] = "\n      ".join(re_ch_rows_html)
    v["re_channels_chart_labels"] = json.dumps(re_ch_labels)
    v["re_channels_chart_data"] = json.dumps(re_ch_data)

    re_yearly = _yearly_upload_counts(entities, category="real_estate_land", entity_analysis=data["entity_analysis"])
    # Pre-2022 real-estate volume is a handful of videos/year -- the
    # reference dashboard's growth-by-year chart starts at 2022, the
    # start of this category's sustained growth phase.
    re_years = sorted(y for y in re_yearly.keys() if y >= 2022)
    re_growth_rows_html, re_growth_data = [], []
    for year in re_years:
        re_growth_rows_html.append(f'<tr><td>{year}</td><td class="num">{re_yearly[year]}</td></tr>')
        re_growth_data.append(re_yearly[year])
    v["re_growth_table_rows"] = "\n      ".join(re_growth_rows_html)
    v["re_growth_chart_labels"] = json.dumps([str(y) for y in re_years])
    v["re_growth_chart_data"] = json.dumps(re_growth_data)

    # -- Comments --
    comment_vol = _quarterly_sentiment(data, COMMENT_VOL_QUARTERS)
    cv_rows_html, cv_data = [], []
    for q in COMMENT_VOL_QUARTERS:
        n, _, _ = comment_vol.get(q, (0, 0, 0))
        cv_rows_html.append(f'<tr><td>{q}</td><td class="num">{_fmt_num(n)}</td></tr>')
        cv_data.append(n)
    v["comment_vol_table_rows"] = "\n      ".join(cv_rows_html)
    v["comment_vol_chart_labels"] = json.dumps(COMMENT_VOL_QUARTERS)
    v["comment_vol_chart_data"] = json.dumps(cv_data)

    evg_cat_comments = defaultdict(list)
    for c in comments:
        video = entities.get(c.get("platform_id"))
        a = data["entity_analysis"].get(c.get("platform_id")) if video else None
        cat = a.get("category") if a else None
        if cat:
            evg_cat_comments[cat].append((c, video))

    evg_rows = []
    for cat in SIX_TRACKED_CATEGORIES:
        pairs = evg_cat_comments.get(cat, [])
        evergreen = 0
        counted = 0
        for c, video in pairs:
            c_dt = _parse_dt(c.get("published_at"))
            v_dt = _parse_dt(video.get("published_at"))
            if c_dt is None or v_dt is None:
                continue
            counted += 1
            if (c_dt - v_dt).days >= 90:
                evergreen += 1
        rate = round(100 * evergreen / counted, 1) if counted else 0
        evg_rows.append((cat, rate))
    evg_rows.sort(key=lambda r: -r[1])
    evg_rows_html, evg_labels, evg_data = [], [], []
    for cat, rate in evg_rows:
        label = CATEGORY_TABLE_LABELS.get(cat, cat)
        evg_rows_html.append(f'<tr><td>{label}</td><td class="num">{rate}</td></tr>')
        evg_labels.append(CATEGORY_CHART_LABELS.get(cat, cat))
        evg_data.append(rate)
    v["evergreen_table_rows"] = "\n      ".join(evg_rows_html)
    v["evergreen_chart_labels"] = json.dumps(evg_labels)
    v["evergreen_chart_data"] = json.dumps(evg_data)

    evg_by_cat = dict(evg_rows)
    v["homestay_evergreen_pct"] = evg_by_cat.get("homestay_hospitality", 0)
    v["real_estate_evergreen_pct"] = evg_by_cat.get("real_estate_land", 0)
    v["food_evergreen_pct"] = evg_by_cat.get("food_dining", 0)

    # -- Limitations --
    v["without_stats_remainder"] = _fmt_num(n_entities - n_with_stats)
    v["total_views_full_compact"] = _fmt_compact(total_views)
    total_likes = sum((s.get("like_count") or 0) for s in snapshots.values())
    v["total_likes_compact"] = _fmt_compact(total_likes)

    n_history_complete = sum(1 for c in channels.values() if c.get("history_complete") is True)
    v["history_complete_count"] = _fmt_num(n_history_complete)
    v["history_incomplete_count"] = _fmt_num(n_channels - n_history_complete)

    # Shared with excel_report.py's identical Language detection note
    # via compute_language_summary() (data_loader.py) -- html_report.py
    # used to compute en/kn/other % locally but never counted
    # n_other_langs, so its prose said "spread across many other
    # detected languages" while excel_report.py's identical claim said
    # "spread across 89 other detected languages" for the same data.
    lang_summary = compute_language_summary(data)
    v["lang_english_pct"] = lang_summary["en_pct"]
    v["lang_kannada_pct"] = lang_summary["kn_pct"]
    v["lang_other_pct"] = lang_summary["other_pct"]
    v["lang_other_count"] = lang_summary["n_other_langs"]

    # Shared with excel_report.py's identical "Comment coverage" note via
    # comment_coverage_summary() (data_loader.py) -- distinct from the
    # "Comment sampling" caveat above (top-100-by-relevance per video):
    # this is about how many relevant videos have ANY comment on record
    # at all, which every comment-level finding elsewhere in this report
    # (sentiment, comment timing, evergreen rates) is drawn from.
    coverage = comment_coverage_summary(data)
    v["coverage_relevant_count"] = _fmt_num(coverage["n_relevant"])
    v["coverage_with_comments_count"] = _fmt_num(coverage["n_with_comments"])
    v["coverage_with_comments_pct"] = coverage["pct_with_comments"]
    v["coverage_disabled_clause"] = (
        f" Of the videos with no comments, {_fmt_num(coverage['n_confirmed_disabled'])} have "
        "comments confirmed disabled by YouTube's API; the remaining "
        f"{_fmt_num(coverage['n_zero_not_confirmed_disabled'])} were checked but simply have zero "
        "comments."
    ) if coverage["n_without_comments"] else ""

    # Shared with excel_report.py's identical "Reply capture" note via
    # reply_capture_summary() (data_loader.py).
    reply_stats = reply_capture_summary(data)
    v["reply_top_level_count"] = _fmt_num(reply_stats["n_top_level"])
    v["reply_count"] = _fmt_num(reply_stats["n_replies"])
    v["reply_pct_of_total"] = reply_stats["pct_replies_of_total"]

    # -- Footer --
    v["generation_date"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    return v


TEMPLATE = Template(r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>${location_display} YouTube Data</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>
  :root {
    --blue: #2563A8;
    --blue-light: #6FA3D8;
    --blue-pale: #E8F0F9;
    --grey: #8A96A3;
    --grey-light: #EEF1F4;
    --border: #DDE3E9;
    --text: #1D2733;
    --text-muted: #64707C;
    --bg: #FFFFFF;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, "Segoe UI", Roboto, Arial, sans-serif;
    background: var(--bg);
    color: var(--text);
    font-size: 14px;
  }
  header {
    padding: 20px 28px;
    border-bottom: 2px solid var(--blue);
  }
  header h1 { font-size: 19px; font-weight: 600; color: var(--text); }
  header p { font-size: 12.5px; color: var(--text-muted); margin-top: 3px; }
  nav {
    display: flex;
    flex-wrap: wrap;
    gap: 4px 18px;
    padding: 12px 28px;
    background: var(--grey-light);
    border-bottom: 1px solid var(--border);
    font-size: 12.5px;
  }
  nav a { color: var(--blue); text-decoration: none; }
  nav a:hover { text-decoration: underline; }

  .kpis {
    display: grid;
    grid-template-columns: repeat(5, 1fr);
    gap: 1px;
    background: var(--border);
    border-bottom: 1px solid var(--border);
  }
  .kpi { background: var(--bg); padding: 14px 18px; }
  .kpi .num { font-size: 22px; font-weight: 700; color: var(--blue); }
  .kpi .label { font-size: 11.5px; color: var(--text-muted); margin-top: 2px; }
  @media (max-width: 800px) { .kpis { grid-template-columns: repeat(2, 1fr); } }

  main { padding: 8px 28px 40px; max-width: 1400px; margin: 0 auto; }

  h2.section {
    font-size: 14px;
    font-weight: 700;
    color: var(--blue);
    text-transform: uppercase;
    letter-spacing: 0.03em;
    margin: 28px 0 12px;
    padding-top: 14px;
    border-top: 1px solid var(--border);
  }
  h2.section:first-of-type { border-top: none; margin-top: 12px; }

  p.dek {
    font-size: 13px;
    color: var(--text);
    line-height: 1.6;
    max-width: 980px;
    margin-bottom: 16px;
  }
  p.dek.method {
    color: var(--text-muted);
    font-size: 12.5px;
    padding-bottom: 10px;
    margin-bottom: 10px;
    border-bottom: 1px dashed var(--border);
  }
  a.ref {
    color: var(--blue);
    text-decoration: none;
    border-bottom: 1px solid var(--blue-pale);
  }
  a.ref:hover { border-bottom-color: var(--blue); }

  .grid {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 16px;
  }
  @media (max-width: 900px) { .grid { grid-template-columns: 1fr; } }

  .card {
    border: 1px solid var(--border);
    border-radius: 4px;
    padding: 14px 16px 12px;
  }
  .card h3 {
    font-size: 12.5px;
    font-weight: 600;
    color: var(--text);
    margin-bottom: 10px;
  }
  .chart-box { position: relative; height: 220px; }
  .chart-box.tall { height: 260px; }
  .chart-box.short { height: 170px; }

  table { width: 100%; border-collapse: collapse; font-size: 11.5px; margin-top: 10px; }
  th {
    text-align: left;
    font-weight: 600;
    color: var(--text-muted);
    padding: 5px 6px;
    border-bottom: 1px solid var(--border);
    background: var(--grey-light);
  }
  td {
    padding: 5px 6px;
    border-bottom: 1px solid var(--grey-light);
    color: var(--text);
  }
  td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
  td a.ref { border-bottom: 1px solid var(--blue-pale); }
  tr:last-child td { border-bottom: none; }

  .full { grid-column: 1 / -1; }

  footer {
    padding: 16px 28px;
    font-size: 11px;
    color: var(--text-muted);
    border-top: 1px solid var(--border);
  }

  .provisional-banner {
    background: #FDECEA;
    border-bottom: 2px solid #C0392B;
    color: #7A2015;
    padding: 12px 28px;
    font-size: 13px;
    line-height: 1.5;
  }
  .provisional-banner ul { margin: 6px 0 6px 20px; }
</style>
</head>
<body>

<header>
  <h1>${location_display} YouTube Data</h1>
  <p>${videos_tracked} videos &middot; ${channels_tracked} channels &middot; ${comments_scored} comments</p>
</header>

${provisional_banner_html}

<nav>
  <a href="#introduction">Introduction</a>
  <a href="#methodology">Methodology</a>
  <a href="#growth">Growth</a>
  <a href="#format">Format</a>
  <a href="#categories">Categories</a>
  <a href="#channels">Channels</a>
  <a href="#efficiency">Efficiency</a>
  <a href="#sentiment">Sentiment</a>
  <a href="#keywords">Keywords</a>
  <a href="#gaps">Gaps</a>
  <a href="#realestate">Real Estate</a>
  <a href="#comments">Comments</a>
  <a href="#limitations">Limitations</a>
</nav>

<div class="kpis">
  <div class="kpi"><div class="num">${videos_tracked}</div><div class="label">Videos tracked</div></div>
  <div class="kpi"><div class="num">${channels_tracked}</div><div class="label">Channels tracked</div></div>
  <div class="kpi"><div class="num">${total_views_compact}</div><div class="label">Views (${with_stats_count} videos with snapshots)</div></div>
  <div class="kpi"><div class="num">${comments_scored}</div><div class="label">Comments scored</div></div>
  <div class="kpi"><div class="num">${shorts_pct}%</div><div class="label">Shorts (of videos with duration)</div></div>
</div>

<main>

<h2 class="section" id="introduction">Introduction</h2>
<p class="dek">This report presents a quantitative profile of YouTube content related to ${location_display}, ${location_region_description} (${location_district}). The analysis aims to understand the structure, scale, and trajectory of online content and audience engagement around this location.</p>
<p class="dek">The dataset covers ${videos_tracked} YouTube videos published between ${date_range_start} and ${date_range_end}, collected from ${channels_tracked} channels discovered through YouTube search, supplementary web search (including Kannada-script queries), and landmark-based relevance filtering. Of these, ${comments_scored} comments were collected and scored for sentiment. View, like, and comment counts are available for ${with_stats_count} videos (${with_stats_pct}% of the total); the remainder have been categorized and tracked but not yet snapshotted for engagement data. All figures in this report derived from view or like counts reflect the ${with_stats_count}-video subset only.</p>
<p class="dek">${central_findings_note}</p>

<h2 class="section" id="methodology">Methodology</h2>
<p class="dek"><strong>Data collection.</strong> Channels were discovered via the YouTube Data API v3 search endpoint using ${discovery_query_count} query terms (English, romanized, and Kannada-script variants including ${discovery_query_examples}).${web_search_hydration_note} Each video was checked against a relevance vocabulary (location names plus confirmed local landmarks: ${landmarks_list}) before inclusion. Of the ${videos_tracked} videos that passed this relevance filter, ${off_topic_pct}% (${off_topic_count} videos) were subsequently classified as off-topic during content analysis.</p>
<p class="dek"><strong>Classification.</strong> Each video was assigned a category and extracted keywords/themes via a multi-provider LLM classification pipeline. The input for each classification was the video's title, description, and up to three sample comments. The pipeline used a cascade of providers (Groq, Google Gemini, NVIDIA, Ollama Cloud) with automatic failover across multiple accounts per provider, batching 15 videos per call. Where two providers returned different categories for the same video, the result was flagged as low-confidence ("thin-flagged"); ${thin_flag_pct}% of classifications (${thin_flag_count} of ${videos_tracked}) carry this flag. The 10-category taxonomy was not imposed in advance; it was developed iteratively from the data itself. An initial 8-category pass was expanded to 10 after the first results showed unclassified food/dining and news/current-events content that did not fit any existing category.</p>
<p class="dek"><strong>Sentiment scoring.</strong> Each of the ${comments_scored} collected comments was scored as positive, neutral, negative, or mixed. The primary classifier was Sarvam-105b, a model trained natively on Indian-language text including code-mixed Kannada-English, which resolved ${sentiment_primary_resolved_pct}% of comments directly. The remaining comments were scored through the same multi-provider fallback cascade used for classification. Where the primary classifier returned a low-confidence result, a second provider was consulted for cross-verification; if both disagreed, the result was thin-flagged. ${unlabeled_comments_count} comments (${unlabeled_comments_pct}%) have no final sentiment label.</p>
<p class="dek"><strong>Category definitions.</strong></p>
<table>
  <tr><th>Category</th><th>Scope</th></tr>
  <tr><td>homestay_hospitality</td><td>Resorts, homestays, hotels, accommodation reviews, property tours, booking-oriented content</td></tr>
  <tr><td>general_travel_vlog</td><td>Road trips, travel guides, "places to visit" compilations, route vlogs not specific to one activity</td></tr>
  <tr><td>trekking_outdoor</td><td>Trek logs, hiking routes, camping, off-road adventure, specific trail coverage</td></tr>
  <tr><td>coffee_estate_agriculture</td><td>Plantation tours, crop-specific content (robusta, arabica, black pepper), farming practices, estate management</td></tr>
  <tr><td>real_estate_land</td><td>Land and plot listings, farm sales, property investment pitches, price discussions, "land for sale" content</td></tr>
  <tr><td>nature_wildlife</td><td>Waterfalls, wildlife sightings, scenic/landscape footage, monsoon scenery, nature photography</td></tr>
  <tr><td>festivals_culture</td><td>Temple visits, heritage sites (e.g., ${festival_landmark_examples}), local festivals, cultural events</td></tr>
  <tr><td>food_dining</td><td>Restaurant reviews, local cuisine, food vlogs, cooking content set in or about ${location_display}</td></tr>
  <tr><td>news_current_events</td><td>News coverage of events in or affecting ${location_display} (e.g., infrastructure, monsoon impacts, government visits)</td></tr>
  <tr><td>off_topic</td><td>Content that passed the relevance filter but does not substantively relate to ${location_display} on review</td></tr>
</table>

<h2 class="section" id="growth">Growth</h2>
<p class="dek">${growth_narrative}</p>
<div class="grid">
  <div class="card">
    <h3>Uploads per year</h3>
    <div class="chart-box tall"><canvas id="cGrowth"></canvas></div>
    <table>
      <tr><th>Year</th><th class="num">Uploads</th><th class="num">Cumulative</th></tr>
      ${growth_table_rows}
    </table>
  </div>
  <div class="card">
    <h3>Category growth, ${surge_period_label}</h3>
    <div class="chart-box tall"><canvas id="cSurge"></canvas></div>
    <table>
      <tr><th>Category</th><th class="num">Net change</th></tr>
      ${surge_table_rows}
    </table>
  </div>
</div>

<h2 class="section" id="format">Format</h2>
<p class="dek">${format_narrative}</p>
<div class="grid">
  <div class="card">
    <h3>Shorts vs long-form</h3>
    <div class="chart-box"><canvas id="cShorts"></canvas></div>
    <table>
      <tr><th>Format</th><th class="num">Videos</th><th class="num">%</th></tr>
      <tr><td>Shorts (&le;183s)</td><td class="num">${shorts_stats_count}</td><td class="num">${shorts_stats_pct}%</td></tr>
      <tr><td>Long-form (&gt;183s)</td><td class="num">${longform_stats_count}</td><td class="num">${longform_stats_pct}%</td></tr>
    </table>
  </div>
  <div class="card">
    <h3>Like-to-view ratio, Shorts vs long-form</h3>
    <div class="chart-box"><canvas id="cFormatEng"></canvas></div>
    <table>
      <tr><th>Category</th><th class="num">Shorts %</th><th class="num">Long %</th></tr>
      ${format_eng_table_rows}
    </table>
  </div>
  <div class="card full">
    <h3>Long-form duration vs median views</h3>
    <div class="chart-box short"><canvas id="cDuration"></canvas></div>
    <table>
      <tr><th>Duration</th><th class="num">Videos</th><th class="num">Median views</th></tr>
      ${duration_table_rows}
    </table>
  </div>
</div>

<h2 class="section" id="categories">Categories</h2>
<p class="dek">${dominant_category_label} content constitutes ${dominant_category_pct}% of all tracked videos (${dominant_category_count} of ${videos_tracked}), making it the dominant category by volume. However, its average view count (${dominant_category_avg_views} per video among those with view data) ranks ${dominant_category_avg_rank}. This disparity between supply and engagement suggests content saturation in the ${dominant_category_label} category. In ${n_concentrated_categories} of ${n_total_categories} categories, a single channel accounts for 25% or more of that category's total views. The concentration table below identifies each dominant channel; the uncorrected averages for concentrated categories do not represent the experience of a typical video in that space.</p>
<div class="grid">
  <div class="card">
    <h3>Videos by category</h3>
    <div class="chart-box tall"><canvas id="cCatVol"></canvas></div>
    <table>
      <tr><th>Category</th><th class="num">Videos</th><th class="num">%</th></tr>
      ${cat_vol_table_rows}
    </table>
  </div>
  <div class="card">
    <h3>Average views by category</h3>
    <div class="chart-box tall"><canvas id="cCatViews"></canvas></div>
    <table>
      <tr><th>Category</th><th class="num">Avg views</th><th class="num">Median</th></tr>
      ${cat_views_table_rows}
    </table>
  </div>
  <div class="card full">
    <h3>Top channel share of category views</h3>
    <div class="chart-box short"><canvas id="cConcentration"></canvas></div>
    <table>
      <tr><th>Category</th><th>Top channel</th><th class="num">Share</th></tr>
      ${concentration_table_rows}
    </table>
  </div>
</div>

<h2 class="section" id="channels">Channels</h2>
<p class="dek">The view distribution across videos is extremely concentrated: the top 1% of videos (${top1_pct_video_count} of ${n_with_stats_for_views} with view data) account for ${top1_pct_share}% of all recorded views, and the top 10% account for ${top10_pct_share}%. <a class="ref" href="${top_channel_url}" target="_blank" rel="noopener">${top_channel_name}</a>, with ${top_channel_subs}, generates ${top_channel_views_pct}% of all tracked views from ${top_channel_video_count} videos in scope, driven primarily by a single video (<a class="ref" href="${top_video_url}" target="_blank" rel="noopener">"${top_video_title}"</a>, ${top_video_views} views). The bulk of dedicated ${location_display} content production comes from channels in the 1,000 to 10,000 subscriber range (${mid_tier_channels} channels, ${mid_tier_videos} videos in scope). Channels above 100,000 subscribers contribute relatively few videos (${big_tier_videos} total across ${big_tier_channels} channels), consistent with ${location_display} being an incidental topic for large general-interest creators rather than a sustained focus.</p>
<div class="grid">
  <div class="card">
    <h3>Top 10 channels by views</h3>
    <div class="chart-box tall"><canvas id="cTopChannels"></canvas></div>
    <table>
      <tr><th>Channel</th><th class="num">Views</th></tr>
      ${top_channels_table_rows}
    </table>
  </div>
  <div class="card">
    <h3>Channels by subscriber tier</h3>
    <div class="chart-box tall"><canvas id="cSubTiers"></canvas></div>
    <table>
      <tr><th>Tier</th><th class="num">Channels</th><th class="num">Videos in scope</th></tr>
      ${sub_tiers_table_rows}
    </table>
  </div>
  <div class="card full">
    <h3>View concentration</h3>
    <div class="chart-box short"><canvas id="cPareto"></canvas></div>
    <table>
      <tr><th>Percentile</th><th class="num">Videos</th><th class="num">Share of views</th></tr>
      ${pareto_table_rows}
    </table>
  </div>
</div>

<h2 class="section" id="efficiency">Efficiency</h2>
<p class="dek">To compare engagement across categories independent of channel size, views were divided by channel subscriber count to produce a per-subscriber reach ratio. ${efficiency_top1_cat} content shows the highest median ratio (${efficiency_top1_ratio}), meaning a typical ${efficiency_top1_cat} video reaches an audience equivalent to approximately that share of the publishing channel's subscriber base. ${efficiency_top2_cat} (${efficiency_top2_ratio}) and ${efficiency_top3_cat} (${efficiency_top3_ratio}) follow. ${efficiency_lowest_cat} content shows the lowest ratio (${efficiency_lowest_ratio})${dist_channel_note}</p>
<div class="grid">
  <div class="card full">
    <h3>Median views per subscriber, by category</h3>
    <div class="chart-box"><canvas id="cEfficiency"></canvas></div>
    <table>
      <tr><th>Category</th><th class="num">Views/subscriber</th><th class="num">Median subs</th></tr>
      ${efficiency_table_rows}
    </table>
  </div>
</div>

<h2 class="section" id="sentiment">Sentiment</h2>
<p class="dek">Overall, ${sent_positive_pct}% of scored comments are positive, ${sent_neutral_pct}% neutral, ${sent_negative_pct}% negative, and ${sent_mixed_pct}% mixed. ${sentiment_trend_note}</p>
<div class="grid">
  <div class="card">
    <h3>Overall sentiment</h3>
    <div class="chart-box"><canvas id="cSentOverall"></canvas></div>
    <table>
      <tr><th>Label</th><th class="num">Count</th><th class="num">%</th></tr>
      <tr><td>Positive</td><td class="num">${sent_positive_count}</td><td class="num">${sent_positive_pct}%</td></tr>
      <tr><td>Neutral</td><td class="num">${sent_neutral_count}</td><td class="num">${sent_neutral_pct}%</td></tr>
      <tr><td>Negative</td><td class="num">${sent_negative_count}</td><td class="num">${sent_negative_pct}%</td></tr>
      <tr><td>Mixed</td><td class="num">${sent_mixed_count}</td><td class="num">${sent_mixed_pct}%</td></tr>
    </table>
  </div>
  <div class="card">
    <h3>Sentiment by category</h3>
    <div class="chart-box"><canvas id="cSentCat"></canvas></div>
    <table>
      <tr><th>Category</th><th class="num">Pos %</th><th class="num">Neu %</th><th class="num">Neg %</th></tr>
      ${sent_cat_table_rows}
    </table>
  </div>
  <div class="card full">
    <h3>Positive and negative share by quarter</h3>
    <div class="chart-box short"><canvas id="cSentTrend"></canvas></div>
    <table>
      <tr><th>Quarter</th><th class="num">Positive %</th><th class="num">Negative %</th></tr>
      ${sent_trend_table_rows}
    </table>
  </div>
</div>

<h2 class="section" id="keywords">Keywords</h2>
<p class="dek">Keywords were extracted per video during the classification pass. The terms shown below appear across at least 5 of the 10 categories and no single category accounts for more than 50% of their occurrences, making them the shared vocabulary of the ${location_display} content space rather than markers of any one content type. "${location_district}" and "western ghats" (the mountain range) function as geographic anchors connecting content across categories.${cooccurrence_note}</p>
<div class="grid">
  <div class="card full">
    <h3>Top bridging keywords</h3>
    <div class="chart-box"><canvas id="cKeywords"></canvas></div>
    <table>
      <tr><th>Keyword</th><th class="num">Frequency</th><th class="num">Categories</th></tr>
      ${keywords_table_rows}
    </table>
  </div>
</div>

<h2 class="section" id="gaps">Gaps</h2>
<p class="dek">Plotting video count (a proxy for content supply) against average views (a proxy for audience demand) reveals where the two are mismatched. Food and dining content has the lowest supply in the dataset (${food_supply_count} videos with view data) but the highest average views (${food_avg_views}). Even after removing the dominant channel in this category (<a class="ref" href="${food_top_channel_url}" target="_blank" rel="noopener">${food_top_channel_name}</a>, ${food_top_channel_share_pct}% of category views), the remaining food videos still average ${food_excl_top_avg_views} views, above the dataset-wide mean. This indicates genuine unmet audience interest rather than a single-outlier artifact. At the opposite end, homestay and hospitality content is the most supplied category (${homestay_supply_count} videos with view data) but ranks ${homestay_avg_rank} in average views (${homestay_avg_views}), consistent with content saturation. Trekking shows a similar pattern: high volume (${trekking_supply_count} videos), lowest average views of any non-off-topic category (${trekking_avg_views}).</p>
<div class="grid">
  <div class="card">
    <h3>Supply: videos by category</h3>
    <div class="chart-box tall"><canvas id="cGapsSupply"></canvas></div>
    <table>
      <tr><th>Category</th><th class="num">Videos</th></tr>
      ${gaps_supply_table_rows}
    </table>
  </div>
  <div class="card">
    <h3>Demand: average views by category</h3>
    <div class="chart-box tall"><canvas id="cGapsDemand"></canvas></div>
    <table>
      <tr><th>Category</th><th class="num">Avg views</th></tr>
      ${gaps_demand_table_rows}
    </table>
  </div>
</div>

<h2 class="section" id="realestate">Real Estate</h2>
<p class="dek">The real estate and land category comprises ${re_total_videos} videos across the full dataset and is one of the categories still growing year over year rather than plateauing. <a class="ref" href="${re_top_channel_url}" target="_blank" rel="noopener">${re_top_channel_name}</a> produces ${re_top_channel_pct}% of videos in this category. The keyword profile is distinctly transactional: the most common terms after location names are ${re_keyword_list}. Comment sentiment in this category is the most neutral in the dataset (${re_neutral_pct}% neutral, ${re_positive_pct}% positive, ${re_negative_pct}% negative), and the median comment length is ${re_median_comment_length} characters, consistent with a functional, inquiry-driven audience rather than one engaging with content for entertainment or information. This audience profile matters for positioning: content in this space is consumed as a transaction channel, not a brand-building medium.</p>
<div class="grid">
  <div class="card">
    <h3>Top channels, real estate and land</h3>
    <div class="chart-box"><canvas id="cREChannels"></canvas></div>
    <table>
      <tr><th>Channel</th><th class="num">Videos</th><th class="num">Views</th></tr>
      ${re_channels_table_rows}
    </table>
  </div>
  <div class="card">
    <h3>Growth by year</h3>
    <div class="chart-box"><canvas id="cREGrowth"></canvas></div>
    <table>
      <tr><th>Year</th><th class="num">Videos</th></tr>
      ${re_growth_table_rows}
    </table>
  </div>
</div>

<h2 class="section" id="comments">Comments</h2>
<p class="dek">Comments were collected as the top 100 per video ranked by YouTube's own relevance algorithm, not as a complete record; videos with more than 100 comments are undersampled in this dataset. Despite this limitation, the timestamp on each comment provides a direct measure of when engagement occurs relative to upload. Homestay (${homestay_evergreen_pct}%) and real estate (${real_estate_evergreen_pct}%) content show the highest share of comments arriving more than 90 days after the video was published, indicating that audiences discover and engage with this content through search and recommendations well after the initial upload period. Food and dining content shows the opposite pattern (${food_evergreen_pct}% of comments arriving after 90 days), consistent with a spike-driven engagement model where attention is concentrated in the first days after upload and does not persist. For content categories where evergreen engagement is high, the implication is that older content remains discoverable and commercially relevant over extended periods.</p>
<div class="grid">
  <div class="card">
    <h3>Comment volume by quarter</h3>
    <div class="chart-box"><canvas id="cCommentVol"></canvas></div>
    <table>
      <tr><th>Quarter</th><th class="num">Comments</th></tr>
      ${comment_vol_table_rows}
    </table>
  </div>
  <div class="card">
    <h3>Comments arriving 90+ days after upload</h3>
    <div class="chart-box"><canvas id="cEvergreen"></canvas></div>
    <table>
      <tr><th>Category</th><th class="num">%</th></tr>
      ${evergreen_table_rows}
    </table>
  </div>
</div>

<h2 class="section" id="limitations">Limitations</h2>
<p class="dek"><strong>Engagement data coverage.</strong> View, like, and comment counts are available for ${with_stats_count} of ${videos_tracked} tracked videos (${with_stats_pct}%). The remaining ${without_stats_remainder} videos have been categorized and tracked but were not snapshotted for engagement data because the snapshotting process runs only on newly discovered videos within each pipeline execution, not on previously known ones. All view, like, and average-view figures in this report are derived from the ${with_stats_count}-video subset only. This is stated in each relevant section but bears emphasis: aggregate totals (${total_views_full_compact} views, ${total_likes_compact} likes) represent a lower bound, not a complete census.</p>
<p class="dek"><strong>Channel backfill.</strong> ${history_complete_count} of ${channels_tracked} tracked channels have been fully walked through their upload history. ${history_incomplete_count} remain in progress${backfill_example_note}. Video counts for these channels will increase on future pipeline runs.</p>
<p class="dek"><strong>Comment sampling.</strong> Comments were collected as the top 100 per video by YouTube's own relevance ranking (via the commentThreads.list endpoint with order=relevance). This is not a random or chronological sample. Videos with more than 100 comments are undersampled, and the selection of which comments are included reflects YouTube's relevance algorithm, not a researcher-chosen criterion.</p>
<p class="dek"><strong>Comment coverage.</strong> ${coverage_with_comments_count} of ${coverage_relevant_count} relevant videos (${coverage_with_comments_pct}%) have at least one comment on record; the remainder have no comments (disabled or genuinely none). All comment-level findings in this report (sentiment, comment timing, evergreen rates) are drawn from this subset, not the full relevant-video population.${coverage_disabled_clause}</p>
<p class="dek"><strong>Reply capture.</strong> ${reply_top_level_count} top-level comments and ${reply_count} replies on record (${reply_pct_of_total}% of all comments are replies). Replies are captured via a full paginated comments.list(parentId=...) walk for every thread with totalReplyCount > 0 -- not a partial/inline-only capture.</p>
<p class="dek"><strong>Shorts classification.</strong> Videos are classified as Shorts if their duration is 183 seconds or less. YouTube's official Shorts definition also requires a vertical or square aspect ratio, which was not collected in this dataset. A small number of long-format videos with short durations may be misclassified as Shorts.</p>
<p class="dek"><strong>Language detection.</strong> Automatic language identification reports ${lang_english_pct}% of comments as English and ${lang_kannada_pct}% as Kannada, with the remaining ${lang_other_pct}% spread across ${lang_other_count} other detected languages. This long tail almost certainly represents misclassification of short, romanized, code-mixed Kannada-English text rather than genuine linguistic diversity. Sentiment classification accuracy on these misdetected comments may be lower than on cleanly identified English or Kannada text.</p>
<p class="dek"><strong>Single-channel concentration.</strong> In ${n_concentrated_categories} of ${n_total_categories} categories, one channel holds 25% or more of the category's total views. All per-category average figures should be interpreted with reference to the concentration table in the Categories section. This report does not silently remove outlier channels from averages; both the inclusive and exclusive figures are provided where relevant.</p>
<p class="dek"><strong>Dislike data.</strong> YouTube removed public dislike counts from its API in December 2021. Third-party estimation services exist but were not used. This report therefore has no measure of negative engagement beyond comment sentiment, which captures a different signal (active written response rather than passive disapproval).</p>

</main>

<footer>${location_display} YouTube Content Analysis. Data current as of ${generation_date}. Read-only aggregation; no API calls were made in report generation.</footer>

<script>
Chart.defaults.font.family = "-apple-system, 'Segoe UI', Roboto, Arial, sans-serif";
Chart.defaults.font.size = 11;
Chart.defaults.color = '#64707C';

const BLUE = '#2563A8';
const BLUE_LIGHT = '#6FA3D8';
const BLUE_PALE = '#BFD7EE';
const GREY = '#8A96A3';
const RED = '#C0504D';
const PALETTE = ['#2563A8','#4A85C4','#6FA3D8','#94BFE6','#B9D7F0','#8A96A3','#A9B3BD','#C8D0D8','#3D7AB8','#5C99CC'];

function grid() { return { color: '#EEF1F4' }; }
function noGrid() { return { display: false }; }

new Chart(document.getElementById('cGrowth'), {
  type: 'bar',
  data: {
    labels: ${growth_chart_labels},
    datasets: [{ data: ${growth_chart_data}, backgroundColor: BLUE, borderRadius: 2 }]
  },
  options: { responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { y: { grid: grid() }, x: { grid: noGrid() } } }
});

new Chart(document.getElementById('cSurge'), {
  type: 'bar',
  data: {
    labels: ${surge_chart_labels},
    datasets: [{ data: ${surge_chart_data}, backgroundColor: BLUE, borderRadius: 2 }]
  },
  options: { indexAxis:'y', responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { x: { grid: grid() }, y: { grid: noGrid() } } }
});

new Chart(document.getElementById('cShorts'), {
  type: 'doughnut',
  data: { labels: ['Shorts','Long-form'], datasets: [{ data: ${cShorts_data}, backgroundColor: [BLUE, BLUE_PALE], borderColor:'#fff', borderWidth:2 }] },
  options: { responsive:true, maintainAspectRatio:false, cutout:'62%', plugins:{legend:{position:'bottom'}} }
});

new Chart(document.getElementById('cFormatEng'), {
  type: 'bar',
  data: {
    labels: ${format_eng_chart_labels},
    datasets: [
      { label:'Shorts', data:${format_eng_chart_shorts}, backgroundColor: BLUE_LIGHT, borderRadius:2 },
      { label:'Long-form', data:${format_eng_chart_long}, backgroundColor: BLUE, borderRadius:2 }
    ]
  },
  options: { responsive:true, maintainAspectRatio:false, plugins:{legend:{position:'top'}},
    scales: { y: { grid: grid() }, x: { grid: noGrid() } } }
});

new Chart(document.getElementById('cDuration'), {
  type: 'bar',
  data: { labels: ${duration_chart_labels},
    datasets: [{ data:${duration_chart_data}, backgroundColor: BLUE, borderRadius:2 }] },
  options: { responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { y: { grid: grid() }, x: { grid: noGrid() } } }
});

new Chart(document.getElementById('cCatVol'), {
  type: 'bar',
  data: { labels: ${cat_vol_chart_labels},
    datasets: [{ data:${cat_vol_chart_data}, backgroundColor: PALETTE, borderRadius:2 }] },
  options: { indexAxis:'y', responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { x: { grid: grid() }, y: { grid: noGrid() } } }
});

new Chart(document.getElementById('cCatViews'), {
  type: 'bar',
  data: { labels: ${cat_views_chart_labels},
    datasets: [{ data:${cat_views_chart_data}, backgroundColor: PALETTE, borderRadius:2 }] },
  options: { indexAxis:'y', responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { x: { grid: grid() }, y: { grid: noGrid() } } }
});

new Chart(document.getElementById('cConcentration'), {
  type: 'bar',
  data: { labels: ${concentration_chart_labels},
    datasets: [{ data:${concentration_chart_data}, backgroundColor: BLUE, borderRadius:2 }] },
  options: { indexAxis:'y', responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { x: { grid: grid(), max:100, ticks:{callback:v=>v+'%'} }, y: { grid: noGrid() } } }
});

new Chart(document.getElementById('cTopChannels'), {
  type: 'bar',
  data: { labels: ${top_channels_chart_labels},
    datasets: [{ data:${top_channels_chart_data}, backgroundColor: BLUE, borderRadius:2 }] },
  options: { indexAxis:'y', responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { x: { grid: grid(), ticks:{callback:v=>(v/1e6).toFixed(1)+'M'} }, y: { grid: noGrid() } } }
});

new Chart(document.getElementById('cSubTiers'), {
  type: 'bar',
  data: { labels: ${sub_tiers_chart_labels},
    datasets: [{ data:${sub_tiers_chart_data}, backgroundColor: BLUE, borderRadius:2 }] },
  options: { responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { y: { grid: grid() }, x: { grid: noGrid() } } }
});

new Chart(document.getElementById('cPareto'), {
  type: 'bar',
  data: { labels: ['Top 1%','Top 5%','Top 10%'],
    datasets: [{ data:${pareto_chart_data}, backgroundColor: BLUE, borderRadius:2 }] },
  options: { indexAxis:'y', responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { x: { grid: grid(), max:100, ticks:{callback:v=>v+'%'} }, y: { grid: noGrid() } } }
});

new Chart(document.getElementById('cEfficiency'), {
  type: 'bar',
  data: { labels: ${efficiency_chart_labels},
    datasets: [{ data:${efficiency_chart_data},
      backgroundColor: ctx => ctx.dataIndex===${efficiency_lowest_index} ? RED : BLUE, borderRadius:2 }] },
  options: { indexAxis:'y', responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { x: { grid: grid() }, y: { grid: noGrid() } } }
});

new Chart(document.getElementById('cSentOverall'), {
  type: 'doughnut',
  data: { labels: ['Positive','Neutral','Negative','Mixed'],
    datasets: [{ data:${cSentOverall_data}, backgroundColor:[BLUE,BLUE_LIGHT,RED,GREY], borderColor:'#fff', borderWidth:2 }] },
  options: { responsive:true, maintainAspectRatio:false, cutout:'60%', plugins:{legend:{position:'bottom'}} }
});

new Chart(document.getElementById('cSentCat'), {
  type: 'bar',
  data: { labels: ${sent_cat_chart_labels},
    datasets: [
      { label:'Positive', data:${sent_cat_chart_pos}, backgroundColor: BLUE, stack:'s' },
      { label:'Neutral', data:${sent_cat_chart_neu}, backgroundColor: BLUE_PALE, stack:'s' },
      { label:'Negative', data:${sent_cat_chart_neg}, backgroundColor: RED, stack:'s' }
    ] },
  options: { indexAxis:'y', responsive:true, maintainAspectRatio:false, plugins:{legend:{position:'top'}},
    scales: { x: { stacked:true, grid: grid(), max:100, ticks:{callback:v=>v+'%'} }, y: { stacked:true, grid: noGrid() } } }
});

new Chart(document.getElementById('cSentTrend'), {
  type: 'line',
  data: { labels: ${sent_trend_chart_labels},
    datasets: [
      { label:'Positive %', data:${sent_trend_chart_pos}, borderColor: BLUE, backgroundColor:'transparent', tension:0.25, pointRadius:3 },
      { label:'Negative %', data:${sent_trend_chart_neg}, borderColor: RED, backgroundColor:'transparent', tension:0.25, pointRadius:3 }
    ] },
  options: { responsive:true, maintainAspectRatio:false, plugins:{legend:{position:'top'}},
    scales: { y: { grid: grid(), ticks:{callback:v=>v+'%'} }, x: { grid: noGrid() } } }
});

new Chart(document.getElementById('cKeywords'), {
  type: 'bar',
  data: { labels: ${keywords_chart_labels},
    datasets: [{ data:${keywords_chart_data}, backgroundColor: BLUE, borderRadius:2 }] },
  options: { indexAxis:'y', responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { x: { grid: grid() }, y: { grid: noGrid() } } }
});

new Chart(document.getElementById('cGapsSupply'), {
  type: 'bar',
  data: { labels: ${gaps_supply_chart_labels},
    datasets: [{ data:${gaps_supply_chart_data}, backgroundColor: BLUE, borderRadius:2 }] },
  options: { indexAxis:'y', responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { x: { grid: grid() }, y: { grid: noGrid() } } }
});

new Chart(document.getElementById('cGapsDemand'), {
  type: 'bar',
  data: { labels: ${gaps_demand_chart_labels},
    datasets: [{ data:${gaps_demand_chart_data}, backgroundColor: BLUE_LIGHT, borderRadius:2 }] },
  options: { indexAxis:'y', responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { x: { grid: grid() }, y: { grid: noGrid() } } }
});

new Chart(document.getElementById('cREChannels'), {
  type: 'bar',
  data: { labels: ${re_channels_chart_labels},
    datasets: [{ data:${re_channels_chart_data}, backgroundColor: BLUE, borderRadius:2 }] },
  options: { indexAxis:'y', responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { x: { grid: grid() }, y: { grid: noGrid() } } }
});

new Chart(document.getElementById('cREGrowth'), {
  type: 'bar',
  data: { labels: ${re_growth_chart_labels},
    datasets: [{ data:${re_growth_chart_data}, backgroundColor: BLUE, borderRadius:2 }] },
  options: { responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { y: { grid: grid() }, x: { grid: noGrid() } } }
});

new Chart(document.getElementById('cCommentVol'), {
  type: 'bar',
  data: { labels: ${comment_vol_chart_labels},
    datasets: [{ data:${comment_vol_chart_data}, backgroundColor: BLUE, borderRadius:2 }] },
  options: { responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { y: { grid: grid() }, x: { grid: noGrid() } } }
});

new Chart(document.getElementById('cEvergreen'), {
  type: 'bar',
  data: { labels: ${evergreen_chart_labels},
    datasets: [{ data:${evergreen_chart_data}, backgroundColor: BLUE, borderRadius:2 }] },
  options: { indexAxis:'y', responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
    scales: { x: { grid: grid(), ticks:{callback:v=>v+'%'} }, y: { grid: noGrid() } } }
});
</script>

</body>
</html>
""")


def generate_html_report(db, location: str, platform: str, output_path: str,
                          suppress_provisional_banner: bool = False) -> dict:
    data = load_dataset(db, location, platform)
    gate_result = check_full_tier_backfill_gate(db, location, platform)
    if suppress_provisional_banner:
        gate_result = {"passed": True, "incomplete_channels": []}
    values = _compute(data, location, gate_result)

    html = TEMPLATE.substitute(**values)

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)

    return {
        "charts_written": [
            "cGrowth", "cSurge", "cShorts", "cFormatEng", "cDuration", "cCatVol", "cCatViews",
            "cConcentration", "cTopChannels", "cSubTiers", "cPareto", "cEfficiency", "cSentOverall",
            "cSentCat", "cSentTrend", "cKeywords", "cGapsSupply", "cGapsDemand", "cREChannels",
            "cREGrowth", "cCommentVol", "cEvergreen",
        ],
        "row_counts": {
            "entities": len(data["entities"]),
            "channels": len(data["channels"]),
            "comments": len(data["comments"]),
        },
        "data_gaps": {
            "videos_without_stats_snapshot": sum(1 for pid in data["entities"] if pid not in data["snapshots"]),
        },
    }
