"""
Excel workbook generation for the sakleshpur/youtube dataset. Read-only,
idempotent -- reads via social_intel.reports.data_loader, writes a fresh
14-tab .xlsx every call. Ported from a one-off manually-built workbook
(reports/sakleshpur_full_report.xlsx) -- that file is the reference for
every sheet's structure and every computed value in this module and its
sibling tasks.
"""

import statistics
from collections import Counter, defaultdict

import openpyxl
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font

from social_intel.reports.data_loader import (
    load_dataset, load_categories, load_report_meta, find_surge_year,
    sentiment_shift_narrative, compute_language_summary, category_shorts_pct,
    comment_coverage_summary, reply_capture_summary, _parse_dt,
)
from social_intel.reports.youtube_links import channel_url, video_url
from social_intel.pipeline.readiness import check_full_tier_backfill_gate


HYPERLINK_FONT = Font(color="0563C1", underline="single")


def _hyperlink(cell, url: str | None):
    """Sets cell.hyperlink + standard blue/underline styling. url may be
    None (e.g. a channel_id that isn't in data["channels"]) -- no-op in
    that case rather than linking to a broken/empty URL."""
    if not url:
        return
    cell.hyperlink = url
    cell.font = HYPERLINK_FONT


def _pipe(values) -> str:
    return "|".join(str(v) for v in values) if values else ""


def _naive_dt(v):
    """openpyxl rejects timezone-aware datetimes outright (raises
    TypeError at write time) -- every datetime in this project is
    UTC-aware by convention (social_intel.db.as_aware_utc), so stripping
    tzinfo here is a safe, lossless UTC-naive conversion, not a
    correctness compromise."""
    if v is not None and hasattr(v, "tzinfo") and v.tzinfo is not None:
        return v.replace(tzinfo=None)
    return v


def _clean_text(v):
    """openpyxl raises IllegalCharacterError for C0 control characters
    (\\x00-\\x08, \\x0b-\\x0c, \\x0e-\\x1f) written into any cell -- these
    show up for real in scraped YouTube video descriptions/comments
    (confirmed live: a Coorg channel description crashed report
    generation this way). Strip them rather than letting one bad row
    take down the whole report."""
    if isinstance(v, str):
        return ILLEGAL_CHARACTERS_RE.sub("", v)
    return v


def _new_sheet(wb, title: str, index: int | None = None):
    """wb.create_sheet(), but wraps the resulting worksheet's append()
    so every row written through it is sanitized via _clean_text() --
    one choke point instead of hand-sanitizing every ws.append() call
    site across every sheet-building function in this module."""
    ws = wb.create_sheet(title) if index is None else wb.create_sheet(title, index)
    original_append = ws.append

    def _sanitized_append(values):
        original_append([_clean_text(v) for v in values])

    ws.append = _sanitized_append
    return ws


def _write_header(ws, headers: list[str]):
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)


def _sheet_videos_data(wb, data: dict):
    ws = _new_sheet(wb, "Videos Data")
    headers = [
        "platform_id", "title", "channel_title", "published_at", "category", "is_short",
        "duration_seconds", "view_count", "like_count", "comment_count", "has_stats_snapshot",
        "themes", "keywords", "thin_flag", "channel_subscriber_count", "channel_budget_tier",
        "channel_history_complete", "discovered_by_method",
    ]
    _write_header(ws, headers)
    for pid, e in data["entities"].items():
        ch = data["channels"].get(e.get("channel_id"))
        a = data["entity_analysis"].get(pid)
        snap = data["snapshots"].get(pid)
        ext = e.get("platform_ext") or {}
        discovered_by = e.get("discovered_by") or []
        ws.append([
            pid,
            e.get("title", ""),
            ch.get("channel_title", "") if ch else "",
            _naive_dt(e.get("published_at")),
            a.get("category") if a else None,
            ext.get("is_short"),
            ext.get("duration_seconds"),
            snap.get("view_count") if snap else None,
            snap.get("like_count") if snap else None,
            snap.get("comment_count") if snap else None,
            snap is not None,
            _pipe(a.get("themes")) if a else "",
            _pipe(a.get("keywords")) if a else "",
            bool(a.get("thin_flag")) if a else False,
            ch.get("subscriber_count") if ch else None,
            ch.get("budget_tier") if ch else None,
            ch.get("history_complete") if ch else None,
            discovered_by[0].get("method", "") if discovered_by else "",
        ])
        row = ws.max_row
        _hyperlink(ws.cell(row, 1), video_url(pid))
        if e.get("channel_id"):
            _hyperlink(ws.cell(row, 3), channel_url(e["channel_id"]))
    return ws.max_row - 1  # data row count, excluding header


def _sheet_comments_data(wb, data: dict):
    ws = _new_sheet(wb, "Comments Data")
    headers = [
        "comment_id", "platform_id", "video_title", "video_category", "video_channel_title",
        "text_original", "published_at", "like_count", "lang_detected", "sentiment_label",
        "sentiment_confidence", "thin_flag",
    ]
    _write_header(ws, headers)
    for c in data["comments"]:
        pid = c.get("platform_id")
        video = data["entities"].get(pid)
        ch = data["channels"].get(video.get("channel_id")) if video else None
        video_analysis = data["entity_analysis"].get(pid) if video else None
        a = data["comment_analysis"].get(c.get("comment_id"))
        sentiment = a.get("sentiment") if a else None
        ws.append([
            c.get("comment_id", ""),
            pid or "",
            video.get("title", "") if video else "",
            (video_analysis.get("category") or "") if video_analysis else "",
            ch.get("channel_title", "") if ch else "",
            c.get("text_original", ""),
            _naive_dt(c.get("published_at")),
            c.get("like_count"),
            c.get("lang_detected") or "",
            sentiment.get("label", "") if sentiment else "",
            sentiment.get("confidence") if sentiment else None,
            bool(a.get("thin_flag")) if a else False,
        ])
        if pid:
            row = ws.max_row
            _hyperlink(ws.cell(row, 2), video_url(pid))
            if video and video.get("channel_id"):
                _hyperlink(ws.cell(row, 5), channel_url(video["channel_id"]))
    return ws.max_row - 1


def _sheet_channels_data(wb, data: dict):
    ws = _new_sheet(wb, "Channels Data")
    headers = [
        "channel_id", "channel_title", "subscriber_count", "subscriber_count_hidden",
        "channel_total_view_count", "channel_total_video_count", "videos_in_scope",
        "videos_checked_lifetime", "relevant_videos_written", "yield_ratio", "budget_tier",
        "history_complete", "discovered_by_method",
    ]
    _write_header(ws, headers)
    videos_per_channel: dict[str, int] = {}
    for e in data["entities"].values():
        cid = e.get("channel_id")
        if cid:
            videos_per_channel[cid] = videos_per_channel.get(cid, 0) + 1
    for cid, ch in data["channels"].items():
        discovered_by = ch.get("discovered_by") or []
        ws.append([
            cid,
            ch.get("channel_title", ""),
            ch.get("subscriber_count"),
            bool(ch.get("subscriber_count_hidden")),
            ch.get("channel_total_view_count"),
            ch.get("channel_total_video_count"),
            videos_per_channel.get(cid, 0),
            ch.get("videos_checked_lifetime"),
            ch.get("relevant_videos_written"),
            ch.get("yield_ratio"),
            ch.get("budget_tier"),
            bool(ch.get("history_complete")),
            discovered_by[0].get("method", "") if discovered_by else "",
        ])
        row = ws.max_row
        _hyperlink(ws.cell(row, 1), channel_url(cid))
        _hyperlink(ws.cell(row, 2), channel_url(cid))
    return ws.max_row - 1


def _yoy_pct_str(prev: int, curr: int) -> str:
    if prev == 0:
        return "—"
    pct = round(100 * (curr - prev) / prev)
    sign = "+" if pct >= 0 else ""
    return f"{sign}{pct}%"


def _sheet_growth_story(wb, data: dict, location_display: str):
    ws = _new_sheet(wb, "Growth Story")
    ws.append(["Upload Velocity & Growth Trajectory"])
    ws.append([f"When {location_display} became a YouTube content destination"])
    ws.append([])
    _write_header(ws, ["Year", "Uploads", "Cumulative", "YoY Growth"])

    yearly_counts = Counter()
    for e in data["entities"].values():
        parsed = _parse_dt(e.get("published_at"))
        if parsed:
            yearly_counts[parsed.year] += 1

    years = sorted(yearly_counts.keys())
    cumulative = 0
    prev_count = None
    for year in years:
        count = yearly_counts[year]
        cumulative += count
        yoy = "—" if prev_count is None else _yoy_pct_str(prev_count, count)
        ws.append([year, count, cumulative, yoy])
        prev_count = count

    # Surge year DETECTED from this dataset's own upload history, not
    # assumed to be 2023 -- see find_surge_year()'s docstring. Falls
    # back to the two most recent years if no year clears the
    # min-baseline threshold for a "surge" claim.
    surge_year = find_surge_year(yearly_counts)
    last_year = years[-1] if years else None
    prev_year = (surge_year - 1) if surge_year else ((last_year - 1) if last_year else None)
    target_year = surge_year or last_year

    cat_by_year = defaultdict(lambda: defaultdict(int))
    for pid, e in data["entities"].items():
        parsed = _parse_dt(e.get("published_at"))
        if not parsed:
            continue
        a = data["entity_analysis"].get(pid)
        cat = (a.get("category") if a else None) or "(uncategorized)"
        cat_by_year[cat][parsed.year] += 1

    ws.append([])
    if target_year is not None and prev_year is not None:
        ws.append(["What drove the {} inflection (+{} videos vs {})".format(
            target_year, yearly_counts.get(target_year, 0) - yearly_counts.get(prev_year, 0), prev_year
        )])
        ws.append([f"Category", f"Net change {prev_year}→{target_year}", None, None])

        net_changes = [
            (cat, years_data.get(target_year, 0) - years_data.get(prev_year, 0))
            for cat, years_data in cat_by_year.items()
        ]
        net_changes.sort(key=lambda x: -x[1])
        for cat, net in net_changes:
            ws.append([cat, net])

    ws.append([])
    ws.append(["Category growth acceleration (YoY %)"])
    # Three most recent consecutive year-pairs present in the data,
    # instead of a fixed "2022→2023, 2023→2024, 2024→2025" window that
    # only matched Sakleshpur's actual upload history.
    year_pairs = [(y - 1, y) for y in years[-3:]] if len(years) >= 2 else []
    ws.append(["Category"] + [f"{a}→{b}" for a, b in year_pairs])
    tracked_cats = [
        "homestay_hospitality", "real_estate_land", "coffee_estate_agriculture",
        "trekking_outdoor", "general_travel_vlog",
    ]
    for cat in tracked_cats:
        yd = cat_by_year.get(cat, {})
        ws.append([cat] + [_yoy_pct_str(yd.get(a, 0), yd.get(b, 0)) for a, b in year_pairs])

    ws.append([])
    ws.append([])
    season_years = years[-5:] if years else []
    season_label = f"{season_years[0]}-{season_years[-1]}" if season_years else "n/a"
    ws.append([f"Seasonal upload pattern (avg monthly, {season_label})"])
    ws.append(["Month", "Avg uploads", "Std dev", None])
    month_names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    monthly_by_year_month = defaultdict(int)
    for e in data["entities"].values():
        parsed = _parse_dt(e.get("published_at"))
        if parsed and season_years and season_years[0] <= parsed.year <= season_years[-1]:
            monthly_by_year_month[(parsed.year, parsed.month)] += 1

    for month_idx, month_name in enumerate(month_names, start=1):
        values = [monthly_by_year_month.get((y, month_idx), 0) for y in season_years]
        avg = round(statistics.mean(values), 1) if values else 0
        std = round(statistics.pstdev(values), 1) if values else 0
        ws.append([month_name, avg, std, None])

    return ws.max_row


DURATION_BUCKETS = [
    ("<=5 min", 0, 300), ("5-15 min", 301, 900), ("15-30 min", 901, 1800),
    ("30-60 min", 1801, 3600), ("60+ min", 3601, None),
]


def _median_lv_ratio(pairs: list[tuple[int, int]]):
    """pairs is a list of (like_count, view_count). Returns 'n/a' if empty."""
    ratios = [100 * l / v for l, v in pairs if v > 0]
    if not ratios:
        return "n/a"
    return round(statistics.median(ratios), 2)


def _sheet_format_analysis(wb, data: dict):
    ws = _new_sheet(wb, "Format Analysis")
    ws.append(["Shorts vs Long-Form Analysis"])
    ws.append(["Format-level breakdown"])
    ws.append([])
    _write_header(ws, ["Format", "Videos w/ stats", "Median views", "Mean views", "Median likes", "Like/view %"])

    by_format = {"Shorts": [], "Long-form": []}
    for pid, e in data["entities"].items():
        ext = e.get("platform_ext") or {}
        short = ext.get("is_short")
        snap = data["snapshots"].get(pid)
        if short is None or snap is None:
            continue
        key = "Shorts" if short else "Long-form"
        by_format[key].append(snap)

    for fmt in ["Shorts", "Long-form"]:
        snaps = by_format[fmt]
        views = [s["view_count"] for s in snaps]
        likes_with_view = [(s.get("like_count") or 0, s["view_count"]) for s in snaps if s.get("like_count") is not None]
        median_likes = statistics.median([s["like_count"] for s in snaps if s.get("like_count") is not None]) if likes_with_view else 0
        ws.append([
            fmt, len(snaps),
            round(statistics.median(views)) if views else 0,
            round(statistics.mean(views)) if views else 0,
            round(median_likes),
            _median_lv_ratio(likes_with_view),
        ])

    ws.append([])
    ws.append(["Like-to-view ratio by category x format"])
    ws.append(["Category", "Shorts L/V %", "Long-form L/V %", "Long-form premium", None, None])

    cat_format_pairs = defaultdict(lambda: {"Shorts": [], "Long-form": []})
    for pid, e in data["entities"].items():
        ext = e.get("platform_ext") or {}
        short = ext.get("is_short")
        snap = data["snapshots"].get(pid)
        a = data["entity_analysis"].get(pid)
        cat = a.get("category") if a else None
        if short is None or snap is None or cat is None:
            continue
        key = "Shorts" if short else "Long-form"
        if snap.get("like_count") is not None:
            cat_format_pairs[cat][key].append((snap["like_count"], snap["view_count"]))

    tracked_cats = [
        "homestay_hospitality", "trekking_outdoor", "coffee_estate_agriculture",
        "real_estate_land", "nature_wildlife", "general_travel_vlog",
    ]
    for cat in tracked_cats:
        shorts_ratio = _median_lv_ratio(cat_format_pairs[cat]["Shorts"])
        long_ratio = _median_lv_ratio(cat_format_pairs[cat]["Long-form"])
        premium = "—" if shorts_ratio == "n/a" or shorts_ratio == 0 else f"{round(long_ratio / shorts_ratio, 1)}x"
        ws.append([cat, shorts_ratio, long_ratio, premium, None, None])

    ws.append([])
    ws.append([])
    ws.append(["Long-form duration buckets (engagement by length)"])
    ws.append(["Duration bucket", "Videos", "Median views", "Median likes", "L/V %", None])

    bucket_snaps = {label: [] for label, _, _ in DURATION_BUCKETS}
    for pid, e in data["entities"].items():
        ext = e.get("platform_ext") or {}
        short = ext.get("is_short")
        secs = ext.get("duration_seconds")
        snap = data["snapshots"].get(pid)
        if short is not False or secs is None or snap is None:
            continue
        for label, lo, hi in DURATION_BUCKETS:
            if secs >= lo and (hi is None or secs <= hi):
                bucket_snaps[label].append(snap)
                break

    for label, _, _ in DURATION_BUCKETS:
        snaps = bucket_snaps[label]
        views = [s["view_count"] for s in snaps]
        likes_with_view = [(s.get("like_count") or 0, s["view_count"]) for s in snaps if s.get("like_count") is not None]
        median_likes = statistics.median([s["like_count"] for s in snaps if s.get("like_count") is not None]) if likes_with_view else 0
        ws.append([
            label, len(snaps),
            round(statistics.median(views)) if views else 0,
            round(median_likes),
            _median_lv_ratio(likes_with_view) if snaps else 0,
            None,
        ])

    return ws.max_row


DOMINANCE_THRESHOLD = 0.25


def _compute_concentration_flags(data: dict, categories: list[str]) -> list[dict]:
    """Categories where one channel holds >=DOMINANCE_THRESHOLD of that
    category's (snapshot-subset) views. Single source of truth for both
    _sheet_category_breakdown's detail table and _sheet_data_quality's
    summary paragraph -- they used to compute this independently, which
    let the paragraph's hardcoded numbers silently drift from the
    table's real ones as the dataset grew. Never duplicate this
    computation elsewhere; call this and read the result instead."""
    cat_views = defaultdict(list)
    cat_channel_views = defaultdict(lambda: defaultdict(int))
    cat_entity_channel = defaultdict(list)
    for pid, e in data["entities"].items():
        a = data["entity_analysis"].get(pid)
        cat = (a.get("category") if a else None) or "(uncategorized)"
        snap = data["snapshots"].get(pid)
        if snap:
            cat_views[cat].append(snap["view_count"])
            cat_channel_views[cat][e.get("channel_id")] += snap["view_count"]
            cat_entity_channel[cat].append((e.get("channel_id"), snap["view_count"]))

    flags = []
    for cat in categories:
        channel_views = cat_channel_views.get(cat, {})
        total_views = sum(channel_views.values())
        if not total_views:
            continue
        top_channel_id, top_views = max(channel_views.items(), key=lambda kv: kv[1])
        share = top_views / total_views
        if share < DOMINANCE_THRESHOLD:
            continue
        ch = data["channels"].get(top_channel_id, {})
        avg_incl = round(statistics.mean(cat_views[cat]))
        excl_views = [v for cid, v in cat_entity_channel[cat] if cid != top_channel_id]
        avg_excl = round(statistics.mean(excl_views)) if excl_views else 0
        flags.append({
            "category": cat,
            "channel_id": top_channel_id,
            "channel_title": ch.get("channel_title", "?"),
            "share": share,
            "avg_incl": avg_incl,
            "avg_excl": avg_excl,
        })
    return flags


def _sheet_category_breakdown(wb, data: dict, categories: list[str], concentration_flags: list[dict]):
    ws = _new_sheet(wb, "Category Breakdown")
    total = len(data["entities"])
    ws.append(["Category Landscape"])
    ws.append([f"10-category taxonomy, {total:,} videos"])
    ws.append([])
    _write_header(ws, ["Category", "Videos", "% of total", "Avg views", "Median views", "% Shorts"])

    cat_counts = Counter()
    cat_views = defaultdict(list)
    for pid, e in data["entities"].items():
        a = data["entity_analysis"].get(pid)
        cat = (a.get("category") if a else None) or "(uncategorized)"
        cat_counts[cat] += 1
        snap = data["snapshots"].get(pid)
        if snap:
            cat_views[cat].append(snap["view_count"])

    # Shared with Format Analysis's own is_short handling via
    # category_shorts_pct() (data_loader.py) -- this column used to be
    # hardcoded to 0 for every row, never actually computed.
    shorts_pct_by_cat = category_shorts_pct(data)

    rows = []
    for cat in categories:
        n = cat_counts.get(cat, 0)
        views = cat_views.get(cat, [])
        rows.append((
            cat, n, n / total if total else 0,
            round(statistics.mean(views)) if views else "n/a",
            round(statistics.median(views)) if views else "n/a",
            shorts_pct_by_cat.get(cat, "n/a"),
        ))
    n_uncat = cat_counts.get("(uncategorized)", 0)
    if n_uncat:
        rows.append(("(uncategorized)", n_uncat, n_uncat / total if total else 0, "n/a", "n/a", "n/a"))

    rows.sort(key=lambda r: -r[1])
    for row in rows:
        ws.append(list(row))

    ws.append([])
    ws.append([f"Single-channel concentration flags (>={int(DOMINANCE_THRESHOLD*100)}% of category views)"])
    for f in concentration_flags:
        ws.append([f["category"], f["channel_title"], f["share"], f["avg_incl"], f["avg_excl"]])
        _hyperlink(ws.cell(ws.max_row, 2), channel_url(f["channel_id"]))

    return ws.max_row


SUBSCRIBER_TIERS_9 = [
    ("<100", 0, 100), ("100-500", 100, 500), ("500-1K", 500, 1000), ("1K-5K", 1000, 5000),
    ("5K-10K", 5000, 10000), ("10K-50K", 10000, 50000), ("50K-100K", 50000, 100000),
    ("100K-500K", 100000, 500000), ("500K+", 500000, None),
]


def _sheet_channel_power_map(wb, data: dict):
    ws = _new_sheet(wb, "Channel Power Map")
    ws.append(["Channel Analysis"])
    ws.append([f"{len(data['channels'])} channels tracked, subscriber tiers, high-value and underexplored"])
    ws.append([])
    ws.append(["Top 15 channels by total in-scope views"])
    _write_header(ws, ["Channel", "Subscribers", "Videos in scope", "Total views", "History complete"])

    videos_per_channel = defaultdict(int)
    views_per_channel = defaultdict(int)
    for pid, e in data["entities"].items():
        cid = e.get("channel_id")
        if not cid:
            continue
        videos_per_channel[cid] += 1
        snap = data["snapshots"].get(pid)
        if snap:
            views_per_channel[cid] += snap["view_count"]

    ranked = sorted(data["channels"].items(), key=lambda kv: -views_per_channel.get(kv[0], 0))
    for cid, ch in ranked[:15]:
        ws.append([
            ch.get("channel_title", "?"), ch.get("subscriber_count"),
            videos_per_channel.get(cid, 0), views_per_channel.get(cid, 0),
            bool(ch.get("history_complete")),
        ])
        _hyperlink(ws.cell(ws.max_row, 1), channel_url(cid))

    ws.append([])
    ws.append(["Channel distribution by subscriber tier"])
    ws.append(["Subscriber tier", "Channels", "Total videos in scope", "Avg videos/channel"])
    for label, lo, hi in SUBSCRIBER_TIERS_9:
        tier_channels = [
            cid for cid, ch in data["channels"].items()
            if ch.get("subscriber_count") is not None and not ch.get("subscriber_count_hidden")
            and lo <= ch["subscriber_count"] < (hi if hi is not None else float("inf"))
        ]
        n = len(tier_channels)
        total_videos = sum(videos_per_channel.get(cid, 0) for cid in tier_channels)
        avg = round(total_videos / n, 1) if n else 0
        ws.append([label, n, total_videos, avg])

    ws.append([])
    ws.append(["Underexplored channels (high subs, low in-scope coverage)"])
    ws.append(["Channel", "Subscribers", "Videos in scope", "Channel total videos", "Coverage %", "Budget tier"])
    candidates = [
        (cid, ch) for cid, ch in data["channels"].items()
        if ch.get("subscriber_count") is not None and not ch.get("subscriber_count_hidden")
        and (ch.get("channel_total_video_count") or 0) > 0
    ]
    candidates.sort(key=lambda kv: -kv[1]["subscriber_count"])
    for cid, ch in candidates[:10]:
        in_scope = videos_per_channel.get(cid, 0)
        total_ch_videos = ch["channel_total_video_count"]
        coverage = in_scope / total_ch_videos
        ws.append([
            ch.get("channel_title", "?"), ch["subscriber_count"], in_scope, total_ch_videos,
            f"{round(100*coverage)}%", ch.get("budget_tier", ""),
        ])
        _hyperlink(ws.cell(ws.max_row, 1), channel_url(cid))

    return ws.max_row


def _compute_dominant_channel_ratio_note(data: dict) -> dict | None:
    """If a category's views-per-subscriber median is being set almost
    entirely by whichever single channel has the most videos in it,
    note it with real before/after numbers -- computed live against
    whichever channel/category is actually true for today, not
    hardcoded to Stone Valley Resorts/homestay_hospitality (true when
    this report was first hand-built, no longer true now).

    Grouped by channel_id, NOT channel_title -- this dataset has real
    duplicate channel_titles (e.g. two distinct Chikmagalur channels
    both named "Namma Chikmagaluru"). A title-keyed grouping would
    silently conflate two unrelated channels' view/subscriber ratios
    under one bucket if either ever became "dominant," and there'd be
    no ID left to build a correct hyperlink from once that happened --
    exactly the mismatch risk this project has hit before. Found and
    fixed while wiring channel hyperlinks into this sheet (needed a
    channel_id to link to in the first place).

    Returns a dict (not a bare string) so the caller can hyperlink the
    named channel by channel_id rather than re-deriving it from the
    prose text."""
    cat_channel_ratios = defaultdict(lambda: defaultdict(list))
    channel_titles = {}
    for pid, e in data["entities"].items():
        snap = data["snapshots"].get(pid)
        a = data["entity_analysis"].get(pid)
        cat = a.get("category") if a else None
        if snap is None or cat is None:
            continue
        cid = e.get("channel_id")
        ch = data["channels"].get(cid)
        sub = ch.get("subscriber_count") if ch else None
        if not sub or (ch and ch.get("subscriber_count_hidden")):
            continue
        channel_titles[cid] = ch.get("channel_title", "?")
        cat_channel_ratios[cat][cid].append(snap["view_count"] / sub)

    best = None  # (multiple, cat, channel_id, with_median, without_median)
    for cat, by_channel in cat_channel_ratios.items():
        all_ratios = [r for rs in by_channel.values() for r in rs]
        if len(all_ratios) < 10:  # not enough volume for "dominant channel" to be meaningful
            continue
        with_median = statistics.median(all_ratios)
        dom_channel_id = max(by_channel, key=lambda c: len(by_channel[c]))
        if len(by_channel[dom_channel_id]) < len(all_ratios) / 2:  # not actually dominant
            continue
        excl = [r for cid, rs in by_channel.items() if cid != dom_channel_id for r in rs]
        if not excl or with_median <= 0:
            continue
        without_median = statistics.median(excl)
        multiple = without_median / with_median
        if multiple >= 2 and (best is None or multiple > best[0]):
            best = (multiple, cat, dom_channel_id, with_median, without_median)

    if best is None:
        return None
    multiple, cat, channel_id, with_median, without_median = best
    title = channel_titles.get(channel_id, "?")
    n = len(cat_channel_ratios[cat][channel_id])
    text = (f"Note: {cat} shows a median of {with_median:.3g} views/subscriber, but {title} alone "
            f"accounts for over half of the category's videos. Excluding {title}, the category "
            f"median is {without_median:.3g} ({multiple:.1f}x higher).")
    return {
        "text": text,
        "channel_id": channel_id,
        "channel_title": title,
        "category": cat,
        "dom_channel_n": n,
    }


def _sheet_engagement_efficiency(wb, data: dict):
    ws = _new_sheet(wb, "Engagement Efficiency")
    ws.append(["Engagement Efficiency by Category"])
    ws.append(["Views-per-subscriber: which categories punch above their weight"])
    ws.append([])
    _write_header(ws, ["Category", "Videos w/ stats", "Median views/subscriber", "Median channel subs"])

    cat_ratios = defaultdict(list)
    cat_subs = defaultdict(list)
    for pid, e in data["entities"].items():
        snap = data["snapshots"].get(pid)
        a = data["entity_analysis"].get(pid)
        cat = a.get("category") if a else None
        if snap is None or cat is None:
            continue
        ch = data["channels"].get(e.get("channel_id"))
        sub = ch.get("subscriber_count") if ch else None
        if not sub or (ch and ch.get("subscriber_count_hidden")):
            continue
        cat_ratios[cat].append(snap["view_count"] / sub)
        cat_subs[cat].append(sub)

    rows = []
    for cat, ratios in cat_ratios.items():
        rows.append((cat, len(ratios), round(statistics.median(ratios), 3), round(statistics.median(cat_subs[cat]))))
    rows.sort(key=lambda r: -r[2])
    for row in rows:
        ws.append(list(row))

    ws.append([])
    note = _compute_dominant_channel_ratio_note(data)
    if note:
        ws.append([note["text"], note["channel_title"]])
        _hyperlink(ws.cell(ws.max_row, 2), channel_url(note["channel_id"]))
    ws.append([])
    ws.append([])
    ws.append(["View concentration (Pareto analysis)"])
    ws.append(["Percentile", "Videos", "Share of total views"])

    all_views = sorted((s["view_count"] for s in data["snapshots"].values()), reverse=True)
    total_views = sum(all_views)
    for pct, label in [(0.01, "Top 1%"), (0.05, "Top 5%"), (0.10, "Top 10%")]:
        n = round(pct * len(all_views))
        share = sum(all_views[:n]) / total_views if total_views else 0
        ws.append([label, n, f"{round(100*share, 1)}%"])

    return ws.max_row


def _sheet_keywords_network(wb, data: dict):
    from itertools import combinations

    ws = _new_sheet(wb, "Keywords & Network")
    ws.append(["Keyword Network Analysis"])
    ws.append(["Bridging vs category-specific keywords, co-occurrence pairs"])
    ws.append([])
    ws.append(["Bridging keywords (5+ categories, <50% concentration)"])
    _write_header(ws, ["Keyword", "Frequency", "Categories", "Top cat %", "Top category"])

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
    specific = []
    for kw, cats in keyword_cat_counts.items():
        n_cats = len(cats)
        top_cat, top_count = cats.most_common(1)[0]
        top_pct = top_count / keyword_totals[kw]
        if n_cats >= 5 and top_pct < 0.5:
            bridging.append((kw, keyword_totals[kw], n_cats, round(100*top_pct), top_cat))
        elif top_pct > 0.8:
            specific.append((kw, keyword_totals[kw], top_cat, round(100*top_pct)))

    bridging.sort(key=lambda r: -r[1])
    for row in bridging:
        ws.append(list(row))

    ws.append([])
    ws.append(["Category-specific keywords (>80% in one category)"])
    ws.append(["Keyword", "Frequency", "Category", "Concentration %", None])
    specific.sort(key=lambda r: -r[1])
    for row in specific[:20]:
        ws.append(list(row) + [None])

    ws.append([])
    ws.append(["Top 20 keyword co-occurrence pairs"])
    ws.append(["Keyword A", "Keyword B", "Co-occurrences", None, None])
    top_pairs = cooccurrence.most_common(20)
    for (kw_a, kw_b), count in top_pairs:
        ws.append([kw_a, kw_b, count, None, None])

    return ws.max_row


def _sheet_sentiment_analysis(wb, data: dict):
    ws = _new_sheet(wb, "Sentiment Analysis")
    ws.append(["Sentiment: Overall, by Category, and Over Time"])
    ws.append([f"{len(data['comments']):,} comments scored."])
    ws.append([])
    ws.append(["Overall sentiment distribution"])
    _write_header(ws, ["Label", "Count", "%"])

    labels = Counter()
    for a in data["comment_analysis"].values():
        sentiment = a.get("sentiment")
        if sentiment:
            labels[sentiment["label"]] += 1
    # Denominator is ALL comments, not just the labeled subset -- the ~0.4%
    # of comments with no final sentiment label still count against the
    # total, they just contribute 0 to every bucket.
    n_comments_total = len(data["comments"])
    for label in ["positive", "neutral", "negative", "mixed"]:
        n = labels.get(label, 0)
        ws.append([label, n, n / n_comments_total if n_comments_total else 0])

    ws.append([])
    ws.append(["Sentiment by category"])
    ws.append(["Category", "Comments", "Positive %", "Negative %", "Neutral %"])

    cat_comments = defaultdict(list)
    for c in data["comments"]:
        video = data["entities"].get(c.get("platform_id"))
        video_analysis = data["entity_analysis"].get(c.get("platform_id")) if video else None
        cat = video_analysis.get("category") if video_analysis else None
        if cat:
            cat_comments[cat].append(c)

    for cat, comments in sorted(cat_comments.items(), key=lambda kv: -len(kv[1])):
        cat_labels = Counter()
        for c in comments:
            a = data["comment_analysis"].get(c["comment_id"])
            sentiment = a.get("sentiment") if a else None
            if sentiment:
                cat_labels[sentiment["label"]] += 1
        n_cat_comments = len(comments)
        pos = 100 * cat_labels.get("positive", 0) / n_cat_comments if n_cat_comments else 0
        neg = 100 * cat_labels.get("negative", 0) / n_cat_comments if n_cat_comments else 0
        neu = 100 * cat_labels.get("neutral", 0) / n_cat_comments if n_cat_comments else 0
        ws.append([cat, len(comments), round(pos, 1), round(neg, 1), round(neu, 1)])

    ws.append([])
    ws.append(["Quarterly sentiment trend (2021+)"])
    ws.append(["Quarter", "Comments", "Positive %", "Negative %"])

    quarter_comments = defaultdict(list)
    for c in data["comments"]:
        parsed = _parse_dt(c.get("published_at"))
        if parsed and parsed.year >= 2021:
            q = f"{parsed.year}Q{(parsed.month-1)//3 + 1}"
            quarter_comments[q].append(c)

    for q in sorted(quarter_comments.keys()):
        comments = quarter_comments[q]
        q_labels = Counter()
        for c in comments:
            a = data["comment_analysis"].get(c["comment_id"])
            sentiment = a.get("sentiment") if a else None
            if sentiment:
                q_labels[sentiment["label"]] += 1
        n_q_comments = len(comments)
        pos = 100 * q_labels.get("positive", 0) / n_q_comments if n_q_comments else 0
        neg = 100 * q_labels.get("negative", 0) / n_q_comments if n_q_comments else 0
        ws.append([q, len(comments), round(pos, 1), round(neg, 1)])

    ws.append([])
    ws.append([])
    ws.append(["Root cause: category composition shift in comment mix"])
    ws.append(["Year", "general_travel_vlog %", "coffee_estate_agriculture %", "real_estate_land %"])

    year_comments = defaultdict(list)
    for c in data["comments"]:
        parsed = _parse_dt(c.get("published_at"))
        if parsed:
            year_comments[parsed.year].append(c)

    tracked = ["general_travel_vlog", "coffee_estate_agriculture", "real_estate_land"]
    for year in sorted(year_comments.keys()):
        comments = year_comments[year]
        year_total = len(comments)
        cat_shares = []
        for cat in tracked:
            n = sum(1 for c in comments
                    if (data["entity_analysis"].get(c.get("platform_id")) or {}).get("category") == cat)
            cat_shares.append(round(100 * n / year_total, 1) if year_total else 0)
        ws.append([year] + cat_shares)

    return ws.max_row


def _sheet_content_gaps(wb, data: dict):
    ws = _new_sheet(wb, "Content Gaps")
    ws.append(["Content Gap Analysis"])
    ws.append(["Where supply (video count) and demand (avg views) don't match"])
    ws.append([])
    _write_header(ws, ["Category", "Video count (supply)", "Avg views (demand signal)", "Median views"])

    cat_views = defaultdict(list)
    for pid, e in data["entities"].items():
        a = data["entity_analysis"].get(pid)
        cat = a.get("category") if a else None
        snap = data["snapshots"].get(pid)
        if cat and snap:
            cat_views[cat].append(snap["view_count"])

    rows = [
        (cat, len(views), round(statistics.mean(views)), round(statistics.median(views)))
        for cat, views in cat_views.items()
    ]
    rows.sort(key=lambda r: -r[2])
    for row in rows:
        ws.append(list(row))

    ws.append([])
    ws.append(["Key gaps:"])
    if rows:
        median_supply = statistics.median([r[1] for r in rows])
        undersupplied = [r for r in rows if r[1] < median_supply][:3]
        oversaturated = sorted([r for r in rows if r[1] >= median_supply], key=lambda r: r[2])[:2]
        for cat, n, avg, _ in undersupplied:
            ws.append([f"{cat}: {n} videos but {avg:,} avg views — undersupplied relative to audience interest"])
        for cat, n, avg, _ in oversaturated:
            ws.append([f"{cat}: {n} videos but only {avg:,} avg views — oversaturated"])

    return ws.max_row


GENERIC_LOCATION_TERMS = {
    "sakleshpur", "sakaleshpur", "sakleshpura", "karnataka", "hassan",
    "coorg", "chikmagalur", "western ghats",
}


def _sheet_real_estate_deep_dive(wb, data: dict, category: str = "real_estate_land"):
    ws = _new_sheet(wb, "Real Estate Deep Dive")
    cat_entities = {
        pid: e for pid, e in data["entities"].items()
        if (data["entity_analysis"].get(pid) or {}).get("category") == category
    }
    ws.append([f"{category} — Core Category"])
    ws.append([f"{len(cat_entities)} videos"])
    ws.append([])
    ws.append(["Overview"])
    ws.append(["Metric", "Value"])

    with_stats = [pid for pid in cat_entities if pid in data["snapshots"]]
    total_views = sum(data["snapshots"][pid]["view_count"] for pid in with_stats)
    median_views = statistics.median([data["snapshots"][pid]["view_count"] for pid in with_stats]) if with_stats else 0
    channels_producing = len({cat_entities[pid].get("channel_id") for pid in cat_entities})

    cat_comments = [c for c in data["comments"] if c.get("platform_id") in cat_entities]
    labels = Counter()
    for c in cat_comments:
        a = data["comment_analysis"].get(c["comment_id"])
        sentiment = a.get("sentiment") if a else None
        if sentiment:
            labels[sentiment["label"]] += 1
    n_cat_comments_total = len(cat_comments)
    pos_pct = 100 * labels.get("positive", 0) / n_cat_comments_total if n_cat_comments_total else 0
    neg_pct = 100 * labels.get("negative", 0) / n_cat_comments_total if n_cat_comments_total else 0
    median_len = statistics.median([len(c.get("text_original", "")) for c in cat_comments]) if cat_comments else 0

    ws.append(["Total videos", len(cat_entities)])
    ws.append(["With stats snapshots", len(with_stats)])
    ws.append(["Total views (snapshot subset)", total_views])
    ws.append(["Median views", round(median_views)])
    ws.append(["Channels producing content", channels_producing])
    ws.append(["Sentiment: positive %", f"{round(pos_pct, 1)}%"])
    ws.append(["Sentiment: negative %", f"{round(neg_pct, 1)}%"])
    ws.append(["Median comment length", f"{round(median_len)} chars"])

    ws.append([])
    ws.append([f"Top channels in {category}"])
    ws.append(["Channel", "Videos", "Total views"])
    channel_video_counts = Counter(e.get("channel_id") for e in cat_entities.values())
    channel_views = defaultdict(int)
    for pid in with_stats:
        channel_views[cat_entities[pid].get("channel_id")] += data["snapshots"][pid]["view_count"]
    top_channels = sorted(channel_video_counts.items(), key=lambda kv: -kv[1])[:10]
    for cid, n in top_channels:
        ch = data["channels"].get(cid, {})
        ws.append([ch.get("channel_title", "?"), n, channel_views.get(cid, 0)])
        _hyperlink(ws.cell(ws.max_row, 1), channel_url(cid))

    ws.append([])
    ws.append(["Distinctive keywords (excl. generic location terms)"])
    ws.append(["Keyword", "Count"])
    keyword_counts = Counter()
    for pid in cat_entities:
        a = data["entity_analysis"].get(pid)
        for kw in (a.get("keywords") or []) if a else []:
            norm = kw.strip().lower()
            if norm and norm not in GENERIC_LOCATION_TERMS:
                keyword_counts[norm] += 1
    for kw, count in keyword_counts.most_common(15):
        ws.append([kw, count])

    return ws.max_row


def _sheet_comment_engagement(wb, data: dict):
    ws = _new_sheet(wb, "Comment Engagement")
    ws.append(["Comment Engagement: Timing, Evergreen Content, Quality"])
    ws.append([f"{len(data['comments']):,} comments. Caveat: top-100-by-relevance per video, not exhaustive."])
    ws.append([])
    ws.append(["Comment volume by quarter (2021+)"])
    ws.append(["Quarter", "Comments"])

    quarter_counts = Counter()
    for c in data["comments"]:
        parsed = _parse_dt(c.get("published_at"))
        if parsed and parsed.year >= 2021:
            quarter_counts[f"{parsed.year}Q{(parsed.month-1)//3 + 1}"] += 1
    for q in sorted(quarter_counts.keys()):
        ws.append([q, quarter_counts[q]])

    ws.append([])
    ws.append(["Evergreen rate by category (% comments arriving 90+ days post-publish)"])
    ws.append(["Category", "Comments", "Evergreen rate %"])

    cat_comments = defaultdict(list)
    for c in data["comments"]:
        video = data["entities"].get(c.get("platform_id"))
        a = data["entity_analysis"].get(c.get("platform_id")) if video else None
        cat = a.get("category") if a else None
        if cat:
            cat_comments[cat].append((c, video))

    rows = []
    for cat, pairs in cat_comments.items():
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
        rate = 100 * evergreen / counted if counted else 0
        rows.append((cat, len(pairs), round(rate, 1)))
    rows.sort(key=lambda r: -r[2])
    for row in rows:
        ws.append(list(row))

    ws.append([])
    ws.append(["Comment substantiveness by category (median length in chars)"])
    ws.append(["Category", "Mean length", "Median length"])

    len_rows = []
    for cat, pairs in cat_comments.items():
        lengths = [len(c.get("text_original", "")) for c, _ in pairs]
        len_rows.append((cat, round(statistics.mean(lengths)), round(statistics.median(lengths))))
    len_rows.sort(key=lambda r: -r[2])
    for row in len_rows:
        ws.append(list(row))

    ws.append([])
    ws.append(["Comment like distribution"])
    ws.append([None, "Count", "%"])
    zero_likes = sum(1 for c in data["comments"] if not c.get("like_count"))
    some_likes = len(data["comments"]) - zero_likes
    total = len(data["comments"])
    ws.append(["Zero likes", zero_likes, round(100*zero_likes/total, 1) if total else 0])
    ws.append(["1+ likes", some_likes, round(100*some_likes/total, 1) if total else 0])

    return ws.max_row


MIN_COMMENTS_FOR_YEARLY_SENTIMENT = 100


def _sheet_data_quality(wb, data: dict, categories: list[str], concentration_flags: list[dict]):
    ws = _new_sheet(wb, "Data Quality")
    ws.append(["Data Quality & Methodology Notes"])
    ws.append(["Read before quoting any number externally"])
    ws.append([])

    n_entities = len(data["entities"])
    n_with_stats = len(data["snapshots"])
    pct = round(100 * n_with_stats / n_entities, 1) if n_entities else 0
    ws.append(["Stats coverage"])
    ws.append([
        f"Only {n_with_stats} of {n_entities} tracked videos ({pct}%) have a view/like/comment-count "
        "snapshot. All engagement numbers reflect this subset only."
    ])
    ws.append([])

    all_views = sorted((s["view_count"] for s in data["snapshots"].values()), reverse=True)
    total_views = sum(all_views)
    top1_n = round(0.01 * len(all_views))
    top1_share = round(100 * sum(all_views[:top1_n]) / total_views, 1) if total_views else 0
    ws.append(["View concentration"])
    ws.append([
        f"Top 1% of videos = {top1_share}% of all views. Extreme long-tail distribution means "
        "'average' is rarely representative of 'typical.' Prefer medians."
    ])
    ws.append([])

    ws.append(["Single-channel concentration"])
    if concentration_flags:
        n_flagged = len(concentration_flags)
        shares = [f["share"] for f in concentration_flags]
        min_share, max_share = round(100 * min(shares)), round(100 * max(shares))
        ws.append([
            f"{n_flagged} of {len(categories)} categories have one channel holding "
            f"{min_share}-{max_share}% of views. Every aggregate engagement number should be "
            "read with this context."
        ])
    else:
        ws.append(["No category currently has a single channel holding "
                   f">={int(DOMINANCE_THRESHOLD*100)}% of its views."])
    ws.append([])

    n_channels = len(data["channels"])
    n_complete = sum(1 for c in data["channels"].values() if c.get("history_complete") is True)
    n_incomplete = n_channels - n_complete
    ws.append(["Backfill status"])
    ws.append([f"{n_complete} of {n_channels} channels fully walked. {n_incomplete} still in progress "
               "(mostly at reduced/skip tier)."])
    ws.append([])

    n_no_tier = sum(1 for c in data["channels"].values() if not c.get("budget_tier"))
    ws.append(["Budget tier gap"])
    ws.append([f"{n_no_tier} of {n_channels} channels have no budget_tier computed (history_complete=True "
               "before the tier system existed). Not wasting budget, but no yield signal."])
    ws.append([])

    ws.append(["Comments"])
    ws.append(["Top-100-by-relevance per video (YouTube's own ranking), not exhaustive. Videos with "
               "500+ comments are undersampled."])
    ws.append([])

    ws.append(["Comment coverage"])
    coverage = comment_coverage_summary(data)
    if coverage["n_relevant"]:
        disabled_clause = (
            f" Of the videos with no comments, {coverage['n_confirmed_disabled']} have comments "
            "confirmed disabled by YouTube's API; the remaining "
            f"{coverage['n_zero_not_confirmed_disabled']} were checked but simply have zero comments."
        ) if coverage["n_without_comments"] else ""
        ws.append([
            f"{coverage['n_with_comments']} of {coverage['n_relevant']} relevant videos "
            f"({coverage['pct_with_comments']}%) have at least one comment on record; the remainder "
            "have no comments (disabled or genuinely none). All comment-level findings in this "
            "report (sentiment, comment timing, evergreen rates) are drawn from this subset, not "
            f"the full relevant-video population.{disabled_clause}"
        ])
    else:
        ws.append(["No relevant (non-off-topic) videos on record yet."])
    ws.append([])

    ws.append(["Reply capture"])
    reply_stats = reply_capture_summary(data)
    if reply_stats["n_top_level"] or reply_stats["n_replies"]:
        ws.append([
            f"{reply_stats['n_top_level']} top-level comments and {reply_stats['n_replies']} replies "
            f"on record ({reply_stats['pct_replies_of_total']}% of all comments are replies). Replies are "
            "captured via a full paginated comments.list(parentId=...) walk for every thread with "
            "totalReplyCount > 0 -- not a partial/inline-only capture."
        ])
    else:
        ws.append(["No comments on record yet."])
    ws.append([])

    ws.append(["Dislikes"])
    ws.append(["Deliberately not collected. YouTube removed public dislike data Dec 2021."])
    ws.append([])
    ws.append(["Shorts definition"])
    ws.append(["Duration-only proxy (<=183s). Aspect ratio wasn't collected."])
    ws.append([])
    ws.append(["Language detection"])
    lang = compute_language_summary(data)
    if lang["total"]:
        ws.append([
            f"{lang['en_pct']}% English, {lang['kn_pct']}% Kannada, {lang['other_pct']}% the rest "
            f"spread across {lang['n_other_langs']} other detected languages (short romanized "
            "code-mixed text trips the language-ID library, so this split undercounts real Kannada "
            "usage). Known gap."
        ])
    else:
        ws.append(["No comments have a language classification yet."])
    ws.append([])

    ws.append(["Sentiment decline"])
    # Shared verbatim with html_report.py's Sentiment paragraph via
    # sentiment_shift_narrative() (data_loader.py) -- both used to
    # independently hardcode "general_travel_vlog vs real_estate_land +
    # coffee_estate_agriculture" as THE compositional explanation,
    # unconditionally. That was Sakleshpur's real, verified story for
    # the endpoint years it was checked against at the time, but
    # drifted from BOTH the current data (a growing dataset shifts
    # which years qualify as endpoints) AND any other location's actual
    # numbers. Never duplicate this narrative independently in each
    # format again -- call sentiment_shift_narrative() and use its
    # result verbatim, the same "single source of truth" discipline
    # _compute_concentration_flags() already established elsewhere in
    # this module.
    narrative = sentiment_shift_narrative(data)
    if narrative:
        ws.append([narrative])
    else:
        ws.append([f"Fewer than two years have {MIN_COMMENTS_FOR_YEARLY_SENTIMENT}+ scored comments "
                   "yet -- not enough volume to cite a year-over-year trend."])

    return ws.max_row


def _sheet_report_status(wb, gate_result: dict):
    """Inserted as the FIRST sheet (index 0) only when budget_tier="full"
    channels are still mid-backfill -- so "final vs. provisional" is the
    first thing a reader sees on opening the workbook, not something
    buried in the Data Quality sheet (currently sheet 14) alongside
    unrelated caveats. Mirrors html_report.py's _provisional_banner_html()
    -- same gate check, same content, different rendering."""
    ws = _new_sheet(wb, "Report Status", 0)
    ws.append(["⚠ THIS REPORT REFLECTS A SNAPSHOT OF IN-PROGRESS DATA"])
    for cell in ws[1]:
        cell.font = Font(bold=True, size=14, color="C0392B")
    ws.append([])
    channels = gate_result["incomplete_channels"]
    ws.append([f"{len(channels)} full-tier channel(s) are not yet fully backfilled:"])
    _write_header(ws, ["Channel", "Videos checked", "Total videos", "% complete"])
    for c in channels:
        ws.append([
            c["channel_title"], c["videos_checked_lifetime"],
            c["channel_total_video_count"] if c["channel_total_video_count"] is not None else "unknown",
            f"{c['pct_complete']}%" if c["pct_complete"] is not None else "unknown",
        ])
    ws.append([])
    ws.append(["Regenerate once backfill completes for a final version."])
    return ws.max_row


def generate_excel_report(db, location: str, platform: str, output_path: str,
                           suppress_provisional_banner: bool = False) -> dict:
    data = load_dataset(db, location, platform)
    categories = load_categories(location)
    location_display = load_report_meta(location, platform)["display_name"]
    gate_result = check_full_tier_backfill_gate(db, location, platform)

    wb = openpyxl.Workbook()
    wb.remove(wb.active)  # default blank sheet

    concentration_flags = _compute_concentration_flags(data, categories)

    row_counts = {}
    if not gate_result["passed"] and not suppress_provisional_banner:
        row_counts["Report Status"] = _sheet_report_status(wb, gate_result)
    row_counts["Videos Data"] = _sheet_videos_data(wb, data)
    row_counts["Comments Data"] = _sheet_comments_data(wb, data)
    row_counts["Channels Data"] = _sheet_channels_data(wb, data)
    row_counts["Growth Story"] = _sheet_growth_story(wb, data, location_display)
    row_counts["Format Analysis"] = _sheet_format_analysis(wb, data)
    row_counts["Category Breakdown"] = _sheet_category_breakdown(wb, data, categories, concentration_flags)
    row_counts["Channel Power Map"] = _sheet_channel_power_map(wb, data)
    row_counts["Engagement Efficiency"] = _sheet_engagement_efficiency(wb, data)
    row_counts["Sentiment Analysis"] = _sheet_sentiment_analysis(wb, data)
    row_counts["Keywords & Network"] = _sheet_keywords_network(wb, data)
    row_counts["Content Gaps"] = _sheet_content_gaps(wb, data)
    row_counts["Real Estate Deep Dive"] = _sheet_real_estate_deep_dive(wb, data)
    row_counts["Comment Engagement"] = _sheet_comment_engagement(wb, data)
    row_counts["Data Quality"] = _sheet_data_quality(wb, data, categories, concentration_flags)

    wb.save(output_path)

    return {
        "sheets_written": list(row_counts.keys()),
        "row_counts": row_counts,
        "data_gaps": {
            "videos_without_stats_snapshot": sum(1 for pid in data["entities"] if pid not in data["snapshots"]),
            "entities_without_category": sum(
                1 for pid in data["entities"] if not (data["entity_analysis"].get(pid) or {}).get("category")
            ),
            "channels_without_budget_tier": sum(1 for c in data["channels"].values() if not c.get("budget_tier")),
        },
    }
