#!/usr/bin/env python3
"""Export a small, aggregate-only data cube from the Location YouTube Intelligence System
database so the portfolio's Hill markets dashboard can filter every chart by year and category.

Usage (from the repo root of the pipeline, with the pipeline stopped so the file is not being written):

    python scripts/export_dashboard_cube.py \
        --db data/social_intel.sqlite3 \
        --out /path/to/atharvakanthi.github.io/dashboards/hill-cube.js

What it writes: counts and sums only, grouped by market, publish year, category and format.
No titles, channel names, comment text or author data leave the database.

Definitions (match docs/youtube_data_schema.md):
  * views, likes, comment_count come from the latest si_stat_snapshots row per video.
  * a video counts toward every market in its location_tags (949 videos carry more than one).
  * year is the publish year of the video, so a year's views are lifetime totals of that year's uploads.
  * category comes from the entity row in si_analysis; videos without one are "Uncategorised".
  * sentiment is the comment-level label, attached to the year and category of the comment's video.
    Only the four valid labels are kept (positive, neutral, negative, mixed).
  * format uses platform_ext.is_short; 'unknown' where the duration backfill has not run.
"""
import argparse, json, sqlite3, sys
from collections import defaultdict
from datetime import datetime, timezone

MARKETS = ["coorg", "chikmagalur", "sakleshpur"]
NAMES = {"coorg": "Coorg", "chikmagalur": "Chikmagalur", "sakleshpur": "Sakleshpur"}
CAT_NAMES = {
    "homestay_hospitality": "Homestay", "trekking_outdoor": "Trekking", "real_estate_land": "Real estate",
    "coffee_estate_agriculture": "Coffee estate", "festivals_culture": "Festivals", "nature_wildlife": "Nature",
    "food_dining": "Food", "news_current_events": "News", "general_travel_vlog": "General travel", "off_topic": "Off topic",
}
UNCAT = "Uncategorised"
LABELS = ["positive", "neutral", "mixed", "negative"]
FORMATS = ["long", "short", "unknown"]


def rows(con, sql):
    cur = con.execute(sql)
    while True:
        chunk = cur.fetchmany(20000)
        if not chunk:
            return
        yield from chunk


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="data/social_intel.sqlite3")
    ap.add_argument("--out", default="hill-cube.js")
    ap.add_argument("--markets", nargs="+", default=MARKETS)
    a = ap.parse_args()
    markets = a.markets
    con = sqlite3.connect("file:%s?mode=ro" % a.db, uri=True)

    # 1. videos: id -> (year, date, markets, fmt)
    vids = {}
    for pid, pub, tags, short in rows(con, """
        SELECT json_extract(doc,'$.platform_id'), json_extract(doc,'$.published_at'),
               json_extract(doc,'$.location_tags'), json_extract(doc,'$.platform_ext.is_short')
        FROM si_entities"""):
        try:
            tg = json.loads(tags) if isinstance(tags, str) else (tags or [])
        except ValueError:
            continue
        ms = [m for m in markets if m in tg]
        if not ms or not pub or len(pub) < 4:
            continue
        fmt = "unknown" if short is None else ("short" if short else "long")
        vids[pid] = (int(pub[:4]), pub[:10], ms, fmt)
    print("videos in scope:", len(vids))

    # 2. latest snapshot per video
    snap = {}
    for pid, at, views, likes, comments in rows(con, """
        SELECT json_extract(doc,'$.platform_id'), json_extract(doc,'$.scraped_at.__dt__'),
               json_extract(doc,'$.view_count'), json_extract(doc,'$.like_count'), json_extract(doc,'$.comment_count')
        FROM si_stat_snapshots"""):
        if pid in vids and (pid not in snap or (at or "") > snap[pid][0]):
            snap[pid] = (at or "", views, likes, comments)

    # 3. category per video
    cat = {}
    for tid, c in rows(con, """
        SELECT json_extract(doc,'$.target_id'), json_extract(doc,'$.category') FROM si_analysis
        WHERE json_extract(doc,'$.analysis_target') = 'entity'"""):
        if tid in vids:
            cat[tid] = CAT_NAMES.get(c, UNCAT) if c else UNCAT

    cats = sorted(set(cat.values()) | {UNCAT}, key=lambda x: (x == "Off topic", x == UNCAT, x))
    years = sorted({v[0] for v in vids.values()})
    mi = {m: i for i, m in enumerate(markets)}
    ci = {c: i for i, c in enumerate(cats)}
    fi = {f: i for i, f in enumerate(FORMATS)}

    # 4. aggregate videos
    agg = defaultdict(lambda: [0, 0, 0, 0, 0])  # n, views, likes, comments, videos_with_likes
    for pid, (yr, _d, ms, fmt) in vids.items():
        s = snap.get(pid)
        if not s:
            continue
        _, views, likes, comments = s
        c = cat.get(pid, UNCAT)
        for m in ms:
            r = agg[(mi[m], yr, ci[c], fi[fmt])]
            r[0] += 1
            r[1] += views or 0
            r[3] += comments or 0
            if likes is not None:
                r[2] += likes
                r[4] += 1
    vrows = [[k[0], k[1], k[2], k[3]] + v for k, v in sorted(agg.items())]

    # 5. sentiment: comment -> video -> (year, category)
    c2v = {}
    for cid, pid in rows(con, "SELECT json_extract(doc,'$.comment_id'), json_extract(doc,'$.platform_id') FROM si_comments"):
        if pid in vids:
            c2v[cid] = pid
    sagg = defaultdict(int)
    for tid, label in rows(con, """
        SELECT json_extract(doc,'$.target_id'), json_extract(doc,'$.sentiment.label') FROM si_analysis
        WHERE json_extract(doc,'$.analysis_target') = 'comment'"""):
        pid = c2v.get(tid)
        if not pid or label not in LABELS:
            continue
        yr, _d, ms, _f = vids[pid]
        c = cat.get(pid, UNCAT)
        for m in ms:
            sagg[(mi[m], yr, ci[c], LABELS.index(label))] += 1
    srows = [[k[0], k[1], k[2], k[3], n] for k, n in sorted(sagg.items())]

    asof = max(v[1] for v in vids.values())
    cube = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "asof": asof,
        "partialYear": int(asof[:4]) if asof[5:7] < "12" else None,
        "markets": [{"id": m, "name": NAMES.get(m, m.title())} for m in markets],
        "cats": cats, "years": years, "formats": FORMATS, "labels": LABELS,
        "videoCols": ["market", "year", "cat", "format", "videos", "views", "likes", "comments", "videosWithLikes"],
        "videos": vrows,
        "sentCols": ["market", "year", "cat", "label", "comments"],
        "sent": srows,
    }
    with open(a.out, "w", encoding="utf-8") as f:
        f.write("/* Aggregate data cube for the Hill markets dashboard. Generated by export_dashboard_cube.py. */\n")
        f.write("window.HILL_CUBE=" + json.dumps(cube, separators=(",", ":")) + ";\n")

    # reconciliation
    print("wrote %s (%d video rows, %d sentiment rows)" % (a.out, len(vrows), len(srows)))
    for m in markets:
        n = sum(r[4] for r in vrows if r[0] == mi[m]); v = sum(r[5] for r in vrows if r[0] == mi[m])
        known = sum(r[4] for r in vrows if r[0] == mi[m] and r[3] != fi["unknown"])
        print("  %-12s %7d videos  %14d views  format known for %.0f%%" % (m, n, v, 100.0 * known / max(1, n)))
    print("  latest publish date:", asof)


if __name__ == "__main__":
    sys.exit(main())
