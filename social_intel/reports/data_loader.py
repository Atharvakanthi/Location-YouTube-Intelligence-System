"""
Shared data-loading layer for social_intel/reports/*. Same join logic
as scripts/export_analysis_csvs.py's load_all() (proven against real
row counts: 7,107 entities / 6,486 comments / 429 channels for
sakleshpur/youtube) -- ported here as parameterized functions so both
excel_report.py and html_report.py load identically-shaped data.
"""

from collections import Counter
from datetime import datetime, timezone

import yaml


def _parse_dt(v):
    if isinstance(v, datetime):
        return v
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _load_location_entry(location: str) -> dict:
    with open("config/locations.yaml", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    for entry in config.get("locations", []):
        if entry["slug"] == location:
            return entry
    raise ValueError(f"Location '{location}' not found in config/locations.yaml")


def load_categories(location: str) -> list[str]:
    return _load_location_entry(location).get("categories", [])


def load_report_meta(location: str, platform: str = "youtube") -> dict:
    """Location-specific facts for report narrative generation --
    district/region_description/neighboring_terms come from
    report_meta in locations.yaml; display_name, discovery_queries and
    relevance_terms (used as the "notable landmarks" list) come from
    the location's own top-level/platform config. Never hardcode any
    of these in a report module -- see html_report.py/excel_report.py's
    Part F cleanup, where literal "Sakleshpur"/"Hassan"/landmark names
    used to be baked directly into narrative strings."""
    entry = _load_location_entry(location)
    meta = entry.get("report_meta", {})
    platform_cfg = (entry.get("platforms") or {}).get(platform, {})
    return {
        "display_name": entry.get("display_name", location.title()),
        "district": meta.get("district", ""),
        "region_description": meta.get("region_description", "a location in India"),
        "neighboring_terms": meta.get("neighboring_terms", []),
        "discovery_queries": platform_cfg.get("discovery_queries") or entry.get("discovery_queries", []),
        "landmarks": platform_cfg.get("relevance_terms", []),
    }


def find_surge_year(yearly_counts: dict[int, int], min_baseline: int = 5) -> int | None:
    """Year with the largest YoY %% increase in uploads, restricted to
    years with a prior-year baseline of at least min_baseline (avoids a
    baseline of 0-2 videos producing a meaningless "+400%" on pure
    noise). Returns None if no year qualifies -- callers should fall
    back to a non-surge framing rather than assert a fabricated one.
    Single source of truth for "which year was the growth inflection"
    across html_report.py and excel_report.py; never hardcode a
    specific year (e.g. 2023) for this -- it only held for Sakleshpur's
    actual data and will silently mis-describe any other location's."""
    best_year, best_pct = None, -1.0
    for year in sorted(yearly_counts):
        prev = yearly_counts.get(year - 1, 0)
        if prev < min_baseline:
            continue
        curr = yearly_counts[year]
        pct = (curr - prev) / prev
        if pct > best_pct:
            best_year, best_pct = year, pct
    return best_year


def compute_language_summary(data: dict) -> dict:
    """English %, Kannada %, and 'the rest' spread across N other
    detected languages -- computed live from si_comments.lang_detected,
    not hardcoded. Single source of truth for html_report.py and
    excel_report.py's Language detection notes; html_report.py used to
    duplicate the en/kn/other percentage math locally but never counted
    n_other_langs, so its prose said "spread across many other detected
    languages" while excel_report.py's identical claim said "spread
    across 89 other detected languages" -- same number, different
    confidence conveyed, purely because one format bothered to count
    and the other didn't."""
    lang_counts = Counter(c.get("lang_detected") for c in data["comments"] if c.get("lang_detected"))
    total = sum(lang_counts.values())
    en_pct = round(100 * lang_counts.get("en", 0) / total, 1) if total else 0
    kn_pct = round(100 * lang_counts.get("kn", 0) / total, 1) if total else 0
    other_langs = [lang for lang in lang_counts if lang not in ("en", "kn")]
    other_pct = round(100 - en_pct - kn_pct, 1) if total else 0
    return {
        "total": total,
        "en_pct": en_pct,
        "kn_pct": kn_pct,
        "other_pct": other_pct,
        "n_other_langs": len(other_langs),
    }


def reply_capture_summary(data: dict) -> dict:
    """Top-level vs. reply comment counts, computed live from
    si_comments.is_reply -- single source of truth for excel_report.py's
    and html_report.py's Reply capture notes. Added alongside the
    fetch_comments() change that made reply capture real (paginated
    comments.list(parentId=...) per thread with totalReplyCount > 0):
    before that change, is_reply/parent_comment_id were present in the
    schema but never actually populated -- zero replies were ever
    captured, not "partial" capture as an earlier (legacy, non-live)
    report generator's caveat text claimed."""
    n_replies = sum(1 for c in data["comments"] if c.get("is_reply"))
    n_top_level = len(data["comments"]) - n_replies
    total = len(data["comments"])
    return {
        "n_top_level": n_top_level,
        "n_replies": n_replies,
        "pct_replies_of_total": round(100 * n_replies / total, 1) if total else 0,
    }


MIN_COMMENTS_FOR_YEARLY_SENTIMENT = 100
MIN_CATEGORY_COMMENTS_FOR_DECOMPOSITION = 20
MAX_SINGLE_VIDEO_SHARE_FOR_RELIABILITY = 0.5


def _year_category_sentiment_counts(data: dict) -> dict:
    """{year: {category: Counter(label -> count)}} over confidently-
    scored (non-thin-flagged), categorized comments only -- the same
    population both sentiment_trend_endpoints() and
    decompose_sentiment_shift() need to agree on, so their numbers
    can't drift apart."""
    from collections import Counter, defaultdict

    out = defaultdict(lambda: defaultdict(Counter))
    for c in data["comments"]:
        parsed = _parse_dt(c.get("published_at"))
        if not parsed:
            continue
        a = data["comment_analysis"].get(c["comment_id"])
        sentiment = a.get("sentiment") if a and not a.get("thin_flag") else None
        if not sentiment:
            continue
        entity_a = data["entity_analysis"].get(c.get("platform_id"))
        cat = entity_a.get("category") if entity_a else None
        if not cat:
            continue
        out[parsed.year][cat][sentiment["label"]] += 1
    return out


def _max_single_video_share(data: dict, year: int, category: str) -> float:
    """Of a (year, category) group's confidently-scored comments, the
    largest share contributed by any single video. A category-year
    "rate" computed from comments overwhelmingly concentrated in one or
    two videos isn't a genuine category-wide pattern -- it's that
    video's comment section. Caught for real while verifying
    Sakleshpur's sentiment-shift narrative: a 43.8%-share "first year"
    reading for festivals_culture turned out to be 50 of 77 comments
    (65%) from a single Belur temple video, not a broad pattern in
    festival/culture content. Used to gate mechanism reliability in
    decompose_sentiment_shift() the same way min_category_comments
    does."""
    from collections import Counter

    per_video = Counter()
    total = 0
    for c in data["comments"]:
        parsed = _parse_dt(c.get("published_at"))
        if not parsed or parsed.year != year:
            continue
        a = data["comment_analysis"].get(c["comment_id"])
        if not a or a.get("thin_flag") or not a.get("sentiment"):
            continue
        entity_a = data["entity_analysis"].get(c.get("platform_id"))
        if not entity_a or entity_a.get("category") != category:
            continue
        per_video[c.get("platform_id")] += 1
        total += 1
    if not total:
        return 0.0
    return max(per_video.values()) / total


def sentiment_trend_endpoints(data: dict, min_comments: int = MIN_COMMENTS_FOR_YEARLY_SENTIMENT) -> dict | None:
    """Earliest and latest YEAR with at least min_comments confidently-
    scored comments, and each year's positive %. Single source of
    truth for html_report.py and excel_report.py's Sentiment section --
    both used to independently duplicate this exact computation (a
    drift risk _compute_concentration_flags's docstring already warns
    about elsewhere in this codebase). Returns None if fewer than two
    years qualify."""
    year_cat_labels = _year_category_sentiment_counts(data)

    def year_total_and_positive(year):
        total = pos = 0
        for labels in year_cat_labels[year].values():
            n = sum(labels.values())
            total += n
            pos += labels.get("positive", 0)
        return total, pos

    qualifying = sorted(
        y for y in year_cat_labels if year_total_and_positive(y)[0] >= min_comments
    )
    if len(qualifying) < 2:
        return None

    def positive_pct(year):
        total, pos = year_total_and_positive(year)
        return round(100 * pos / total, 1) if total else 0

    first, last = qualifying[0], qualifying[-1]
    return {"first_year": first, "first_pct": positive_pct(first),
            "last_year": last, "last_pct": positive_pct(last)}


def decompose_sentiment_shift(data: dict, first_year: int, last_year: int,
                                min_category_comments: int = MIN_CATEGORY_COMMENTS_FOR_DECOMPOSITION) -> dict:
    """Exact decomposition of the aggregate positive-sentiment shift
    between first_year and last_year into a per-category contribution,
    in percentage points, computed LIVE for whichever categories
    actually moved -- never a fixed category pairing.

    This replaces a narrative that used to hardcode "general_travel_vlog
    (high-positive, shrinking share) vs real_estate_land +
    coffee_estate_agriculture (low-positive, growing share)" as THE
    explanation for any location's sentiment decline, unconditionally.
    That pairing was real and verified for Sakleshpur's actual data,
    but inherited wholesale into Chikmagalur's report without checking
    whether it explained Chikmagalur's numbers -- there, real_estate +
    coffee_estate combined are only ~4% of the final year's comments
    and contribute under 1 percentage point of a 12.7-point decline.

    Math: aggregate_positive_pct = 100 * sum(share_cat * rate_cat) over
    categories, by construction (share/rate are computed over the
    identical categorized+confidently-scored comment population used
    by sentiment_trend_endpoints()). So
        contribution_cat = 100 * (share_last*rate_last - share_first*rate_first)
    is an EXACT decomposition -- sum(contribution_cat) equals the
    observed shift, not an approximation. Categories with fewer than
    min_category_comments in a given year have that year's rate treated
    as unavailable (None) rather than computed from a noisy small
    sample; their contribution still counts (via the other year's
    term), but they're excluded from the share-effect/rate-effect
    mechanism split below.

    Each category's contribution is further split into:
      - share_effect: how much of its contribution came from its
        comment-share changing (a genuine compositional/mix shift),
        holding its own sentiment rate at the first-year value.
      - rate_effect: how much came from its OWN sentiment rate
        changing (a genuine attitude shift within that category),
        holding its share at the last-year value.
    share_effect + rate_effect == contribution_cat (exactly, when both
    years have enough volume to compute a rate; categories that are new
    or vanished between the two years are attributed entirely to
    share_effect, since there's no within-category rate comparison to
    make).

    Returns a dict with "contributions" (list of per-category dicts,
    sorted by |contribution| descending) and "total_pp" (should equal
    last_pct - first_pct from sentiment_trend_endpoints(), up to
    rounding)."""
    year_cat_labels = _year_category_sentiment_counts(data)
    first_labels, last_labels = year_cat_labels[first_year], year_cat_labels[last_year]

    total_first = sum(sum(v.values()) for v in first_labels.values())
    total_last = sum(sum(v.values()) for v in last_labels.values())

    all_cats = set(first_labels) | set(last_labels)
    contributions = []
    for cat in all_cats:
        cf, cl = first_labels.get(cat, {}), last_labels.get(cat, {})
        nf, nl = sum(cf.values()), sum(cl.values())
        share_f = nf / total_first if total_first else 0.0
        share_l = nl / total_last if total_last else 0.0
        # RAW rates (any nf/nl > 0) feed contribution_pp -- this must
        # stay exact (sum over categories == the observed aggregate
        # shift). A volume threshold belongs only in the mechanism
        # classification below, not here: gating a real-but-small
        # first-year sample to None would silently drop its true
        # term_f from the sum, breaking the exactness this function's
        # whole purpose depends on (caught via a real total_pp
        # mismatch against sentiment_trend_endpoints() while building
        # this against Chikmagalur's data -- -1.99pp computed vs
        # -12.7pp actually observed, before this fix).
        rate_f_raw = (cf.get("positive", 0) / nf) if nf > 0 else None
        rate_l_raw = (cl.get("positive", 0) / nl) if nl > 0 else None

        term_f = share_f * rate_f_raw if rate_f_raw is not None else 0.0
        term_l = share_l * rate_l_raw if rate_l_raw is not None else 0.0
        contribution_pp = 100 * (term_l - term_f)

        # Mechanism (share-shift vs rate-shift vs mixed) is only
        # attempted when BOTH years clear min_category_comments AND
        # aren't dominated by a single video's comment section -- below
        # min_category_comments, a category's own "rate" is too noisy
        # to say anything about whether IT changed; a single-video-
        # dominated year isn't a category-wide pattern at all, it's
        # that video's comment section (see _max_single_video_share()'s
        # docstring -- caught for real on Sakleshpur's own
        # festivals_culture "first year" reading, not hypothetical).
        single_video_f = nf >= min_category_comments and \
            _max_single_video_share(data, first_year, cat) > MAX_SINGLE_VIDEO_SHARE_FOR_RELIABILITY
        single_video_l = nl >= min_category_comments and \
            _max_single_video_share(data, last_year, cat) > MAX_SINGLE_VIDEO_SHARE_FOR_RELIABILITY
        reliable_f = rate_f_raw if (nf >= min_category_comments and not single_video_f) else None
        reliable_l = rate_l_raw if (nl >= min_category_comments and not single_video_l) else None
        if reliable_f is not None and reliable_l is not None:
            share_effect_pp = 100 * (share_l - share_f) * reliable_f
            rate_effect_pp = 100 * share_l * (reliable_l - reliable_f)
            if abs(share_effect_pp) >= 1.5 * max(abs(rate_effect_pp), 0.01):
                mechanism = "share"
            elif abs(rate_effect_pp) >= 1.5 * max(abs(share_effect_pp), 0.01):
                mechanism = "rate"
            else:
                mechanism = "mixed"
        else:
            share_effect_pp, rate_effect_pp = contribution_pp, 0.0
            if single_video_f or single_video_l:
                mechanism = "single_video"
            elif nf == 0 and nl > 0:
                mechanism = "new"
            elif nl == 0 and nf > 0:
                mechanism = "vanished"
            else:
                mechanism = "low_volume"

        contributions.append({
            "category": cat,
            "share_first_pct": round(100 * share_f, 1), "share_last_pct": round(100 * share_l, 1),
            "rate_first_pct": round(100 * rate_f_raw, 1) if rate_f_raw is not None else None,
            "rate_last_pct": round(100 * rate_l_raw, 1) if rate_l_raw is not None else None,
            "n_first": nf, "n_last": nl,
            "contribution_pp": round(contribution_pp, 2),
            "share_effect_pp": round(share_effect_pp, 2),
            "rate_effect_pp": round(rate_effect_pp, 2),
            "mechanism": mechanism,
        })

    contributions.sort(key=lambda r: -abs(r["contribution_pp"]))
    return {
        "first_year": first_year, "last_year": last_year,
        "total_pp": round(sum(r["contribution_pp"] for r in contributions), 2),
        "contributions": contributions,
    }


def summarize_sentiment_shift_drivers(decomposition: dict) -> dict:
    """Turns decompose_sentiment_shift()'s per-category output into a
    plain verdict: either 1-2 clearly-dominant categories (each at
    least half the magnitude of the top one), plus any comparably-sized
    OFFSETTING category (opposite sign, cushioning the net shift), or
    an honest "no_dominant_driver" verdict when the shift is spread
    across categories with no standout. Never forces a top pick when
    the data doesn't support one -- see decompose_sentiment_shift()'s
    docstring for why that matters.

    single_video-mechanism categories are excluded from driver/
    offsetting selection entirely (though their contribution still
    counts toward total_pp) -- naming a category as "the driver" when
    its numbers are really one video's comment section is a materially
    misleading claim, caveat or not. If excluding them leaves nothing
    that clears the dominance bar, the honest answer is
    has_dominant_driver=False, not a fallback to the next-ranked
    unreliable category."""
    contributions = [c for c in decomposition["contributions"] if c["mechanism"] != "single_video"]
    total_pp = decomposition["total_pp"]
    if not contributions or abs(total_pp) < 0.5:
        return {"has_dominant_driver": False, "drivers": [], "offsetting": None, "total_pp": total_pp}

    same_sign = [c for c in contributions if c["contribution_pp"] != 0
                 and (c["contribution_pp"] > 0) == (total_pp > 0)]
    if not same_sign:
        return {"has_dominant_driver": False, "drivers": [], "offsetting": None, "total_pp": total_pp}

    top = same_sign[0]
    # A single category alone must account for at least half the net
    # shift's magnitude to count as "dominant" -- otherwise the shift
    # is genuinely spread out and the honest answer is "no single
    # driver", not a forced pick of whichever category happens to rank
    # first among many similarly-sized contributors.
    if abs(top["contribution_pp"]) < 0.5 * abs(total_pp):
        return {"has_dominant_driver": False, "drivers": [], "offsetting": None, "total_pp": total_pp}

    drivers = [top]
    if len(same_sign) > 1 and abs(same_sign[1]["contribution_pp"]) >= 0.5 * abs(top["contribution_pp"]):
        drivers.append(same_sign[1])

    opposite_sign = [c for c in contributions if c["contribution_pp"] != 0
                      and (c["contribution_pp"] > 0) != (total_pp > 0)]
    offsetting = None
    if opposite_sign and abs(opposite_sign[0]["contribution_pp"]) >= 0.3 * abs(top["contribution_pp"]):
        offsetting = opposite_sign[0]

    return {"has_dominant_driver": True, "drivers": drivers, "offsetting": offsetting, "total_pp": total_pp}


CATEGORY_LABELS_FOR_NARRATIVE = {
    "homestay_hospitality": "homestay", "general_travel_vlog": "general travel",
    "trekking_outdoor": "trekking", "coffee_estate_agriculture": "coffee estate",
    "real_estate_land": "real estate", "nature_wildlife": "nature/wildlife",
    "festivals_culture": "festivals/culture", "food_dining": "food",
    "news_current_events": "news/current-events", "off_topic": "off-topic",
}


def _describe_driver(d: dict) -> str:
    label = CATEGORY_LABELS_FOR_NARRATIVE.get(d["category"], d["category"])
    rf, rl = d["rate_first_pct"], d["rate_last_pct"]
    sf, sl = d["share_first_pct"], d["share_last_pct"]
    rate_clause = f"{rf}% to {rl}% positive" if rf is not None and rl is not None else \
        (f"{rl}% positive on first appearance" if rf is None else f"was {rf}% positive before dropping out")
    if d["mechanism"] == "share":
        return (f"{label} content's comment share fell from {sf}% to {sl}% while its own sentiment rate "
                f"stayed comparatively stable ({rate_clause}) -- a genuine mix shift, not an attitude change "
                f"within the category")
    if d["mechanism"] == "rate":
        return (f"{label} content's own positive rate shifted from {rate_clause} even as its comment share "
                f"stayed relatively steady ({sf}% to {sl}%) -- a genuine attitude change, not a mix shift")
    if d["mechanism"] == "mixed":
        return (f"{label} content saw both its comment share move ({sf}% to {sl}%) and its own sentiment rate "
                f"shift ({rate_clause}) -- roughly evenly split between a mix shift and a genuine attitude change")
    if d["mechanism"] == "new":
        return f"{label} content, negligible or absent before, grew to {sl}% of comments at {rate_clause}"
    if d["mechanism"] == "vanished":
        return f"{label} content shrank from {sf}% of comments to negligible, having {rate_clause}"
    if d["mechanism"] == "single_video":
        return (f"{label} content ({sf}% to {sl}% of comments), though its numbers are concentrated in one "
                f"or two videos rather than a broad category-wide pattern")
    return f"{label} content ({sf}% to {sl}% of comments, {rate_clause})"


def sentiment_shift_narrative(data: dict, min_comments: int = MIN_COMMENTS_FOR_YEARLY_SENTIMENT,
                                min_category_comments: int = MIN_CATEGORY_COMMENTS_FOR_DECOMPOSITION) -> str | None:
    """Single canonical sentence/paragraph describing what actually
    drove a location's positive-sentiment shift between its earliest
    and latest qualifying years -- shared verbatim by html_report.py
    and excel_report.py so the causal claim can't drift between the two
    formats (the exact bug class the Sakleshpur Excel/HTML
    reconciliation caught: a confident claim in one format that didn't
    match a fresh independent computation). Computes and verifies the
    actual driver(s) live via decompose_sentiment_shift() +
    summarize_sentiment_shift_drivers() for whichever location/dataset
    is passed in -- never assumes a fixed category pairing (that was
    this function's own predecessor's bug: it hardcoded "general_travel_vlog
    vs real_estate_land+coffee_estate_agriculture" as THE explanation
    unconditionally, which held for Sakleshpur's actual data but was
    inherited wholesale into Chikmagalur's report where those two
    categories combined explain under 1 of a 12.7-point decline).
    Returns None if fewer than two years have enough volume to cite a
    trend at all."""
    endpoints = sentiment_trend_endpoints(data, min_comments)
    if endpoints is None:
        return None

    decomposition = decompose_sentiment_shift(
        data, endpoints["first_year"], endpoints["last_year"], min_category_comments
    )
    verdict = summarize_sentiment_shift_drivers(decomposition)

    direction = "moving from approximately" if endpoints["last_pct"] != endpoints["first_pct"] else "holding steady at approximately"
    lead = (f"However, the yearly trend shows positive share {direction} {endpoints['first_pct']}% in "
            f"{endpoints['first_year']} to {endpoints['last_pct']}% in {endpoints['last_year']}.")

    if not verdict["has_dominant_driver"]:
        unreliable_top = [c for c in decomposition["contributions"][:3] if c["mechanism"] == "single_video"]
        if unreliable_top:
            return (f"{lead} The largest-looking category movements ({', '.join(CATEGORY_LABELS_FOR_NARRATIVE.get(c['category'], c['category']) for c in unreliable_top)}) "
                    f"are concentrated in one or two videos rather than reflecting a broad category-wide pattern, "
                    f"and no other category or pair robustly accounts for the shift -- no dominant compositional "
                    f"or attitudinal driver can be cited with confidence from the data currently available.")
        return (f"{lead} No single category or pair of categories accounts for a clear majority of this shift -- "
                f"it is spread across many categories rather than driven by one or two standouts.")

    driver_sentences = [_describe_driver(d) for d in verdict["drivers"]]
    if len(driver_sentences) == 1:
        driver_clause = f"This is driven primarily by one category: {driver_sentences[0]}."
    else:
        driver_clause = ("This is driven primarily by two categories: " + "; and ".join(driver_sentences) + ".")

    offsetting_clause = ""
    if verdict["offsetting"]:
        o = verdict["offsetting"]
        label = CATEGORY_LABELS_FOR_NARRATIVE.get(o["category"], o["category"])
        offsetting_clause = (
            f" This was partly offset by {label} content, which moved from {o['share_first_pct']}% to "
            f"{o['share_last_pct']}% of comments at a {o['rate_last_pct']}% positive rate -- without it, the "
            f"net shift would have been larger."
        )

    return f"{lead} {driver_clause}{offsetting_clause}"


def dominant_channel_in_category(data: dict, category: str) -> dict | None:
    """Whichever single channel holds the largest share of a category's
    VIDEO COUNT (not views -- see _compute_dominant_channel_ratio_note
    in excel_report.py for the views-based variant used elsewhere).
    Generic replacement for what used to be a hardcoded lookup for a
    single named channel ("Stone Valley Resorts") in html_report.py's
    Efficiency/Limitations sections -- that channel is Sakleshpur-
    specific and may not even be tracked under another location, so
    the distorting-outlier example must be re-derived per location.
    Returns None if the category has no videos with a known channel."""
    from collections import Counter

    counts = Counter()
    for pid, e in data["entities"].items():
        a = data["entity_analysis"].get(pid)
        if a and a.get("category") == category and e.get("channel_id"):
            counts[e["channel_id"]] += 1
    if not counts:
        return None
    cid, n = counts.most_common(1)[0]
    ch = data["channels"].get(cid, {})
    return {
        "channel_id": cid,
        "channel_title": ch.get("channel_title", "?"),
        # None (not 0) when genuinely unknown -- e.g. this channel
        # hasn't had channels.list(part=statistics) run for it yet --
        # so callers can render "not yet available" instead of a bare
        # "0 subscribers" that reads as a real, surprising zero.
        "subscriber_count": ch.get("subscriber_count"),
        "video_count_in_category": n,
        "share_of_category_pct": round(100 * n / sum(counts.values())),
        "channel_total_video_count": ch.get("channel_total_video_count"),
    }


def category_shorts_pct(data: dict) -> dict:
    """{category: pct} -- of each category's videos that have a known
    is_short classification (platform_ext.duration_seconds/is_short,
    from scripts/backfill_duration.py), what % are Shorts. Videos with
    no duration classification yet are excluded from both numerator and
    denominator (not counted as "not Shorts"), matching how
    html_report.py's/excel_report.py's own Format Analysis sections
    already handle unclassified videos.

    Single source of truth for excel_report.py's Category Breakdown
    "% Shorts" column, which used to hardcode every row to a literal 0
    -- not a differently-wrong is_short check, just never computed at
    all. Uses the exact same platform_ext.is_short field and `is True`/
    `is not None` semantics as Format Analysis, so a category's %Shorts
    here is directly comparable to (not independently re-derived from)
    Format Analysis's own numbers."""
    from collections import Counter

    shorts = Counter()
    known = Counter()
    for pid, e in data["entities"].items():
        a = data["entity_analysis"].get(pid)
        cat = a.get("category") if a else None
        if not cat:
            continue
        short = (e.get("platform_ext") or {}).get("is_short")
        if short is None:
            continue
        known[cat] += 1
        if short is True:
            shorts[cat] += 1
    return {cat: round(100 * shorts[cat] / n) for cat, n in known.items() if n}


def comment_coverage_summary(data: dict) -> dict:
    """% of relevant (categorized, non-off_topic) videos that have at
    least one comment on record -- computed live per location/platform,
    never hardcoded. Confirmed as low as 53.1% for Chikmagalur/youtube
    (3,167 of 5,961 relevant videos) and materially different again for
    Sakleshpur/youtube (~21%) during the business-analyst review that
    added this function -- every comment-level finding elsewhere in the
    report (sentiment, comment timing, evergreen rates) is drawn from
    this coverage subset, not the full relevant-video population, and
    that fact was previously undisclosed. Single source of truth for
    excel_report.py's and html_report.py's Data Quality / Limitations
    entries.

    Of the relevant videos with zero comments on record, further splits
    how many are CONFIRMED disabled (platform_ext.comments_disabled is
    True, set only when YouTube's API actually returned a
    commentsDisabled error -- see collectors/youtube.py's
    fetch_comments()) vs. how many were checked but have no comment
    disabled confirmation on file (comments_disabled is None/False --
    fetch_comments() never writes False, so None here means either "not
    yet checked" or "checked, genuinely zero comments, not disabled").
    Not attempted for platforms without a comments_disabled field in
    platform_ext (relevant for future non-YouTube reports) -- those
    videos simply count toward n_zero_not_confirmed_disabled."""
    relevant = [
        pid for pid, e in data["entities"].items()
        if (a := data["entity_analysis"].get(pid)) and a.get("category")
        and a.get("category") != "off_topic"
    ]
    pids_with_comments = {c["platform_id"] for c in data["comments"]}
    with_comments = [pid for pid in relevant if pid in pids_with_comments]
    without_comments = [pid for pid in relevant if pid not in pids_with_comments]

    n_confirmed_disabled = sum(
        1 for pid in without_comments
        if (data["entities"][pid].get("platform_ext") or {}).get("comments_disabled") is True
    )

    n_relevant = len(relevant)
    return {
        "n_relevant": n_relevant,
        "n_with_comments": len(with_comments),
        "pct_with_comments": round(100 * len(with_comments) / n_relevant, 1) if n_relevant else 0,
        "n_without_comments": len(without_comments),
        "n_confirmed_disabled": n_confirmed_disabled,
        "n_zero_not_confirmed_disabled": len(without_comments) - n_confirmed_disabled,
    }


def load_dataset(db, location: str, platform: str) -> dict:
    channels = {c["_id"]: c for c in db["si_channels"].find(
        {"location_tags": location, "platform": platform}
    )}
    entities = {e["platform_id"]: e for e in db["si_entities"].find(
        {"location_tags": location, "platform": platform}
    )}
    comments = [c for c in db["si_comments"].find({}) if c.get("platform_id") in entities]

    entity_analysis = {a["target_id"]: a for a in db["si_analysis"].find(
        {"analysis_target": "entity"}
    ) if a["target_id"] in entities}

    comment_ids = {c["comment_id"] for c in comments}
    comment_analysis = {a["target_id"]: a for a in db["si_analysis"].find(
        {"analysis_target": "comment"}
    ) if a["target_id"] in comment_ids}

    snapshots = {}
    for s in db["si_stat_snapshots"].find({}):
        pid = s["platform_id"]
        if pid not in entities:
            continue
        existing = snapshots.get(pid)
        if existing is None or (_parse_dt(s.get("scraped_at")) or datetime.min.replace(tzinfo=timezone.utc)) > \
                (_parse_dt(existing.get("scraped_at")) or datetime.min.replace(tzinfo=timezone.utc)):
            snapshots[pid] = s

    return {
        "channels": channels,
        "entities": entities,
        "comments": comments,
        "entity_analysis": entity_analysis,
        "comment_analysis": comment_analysis,
        "snapshots": snapshots,
    }
