"""
Light, chat-friendly CSV exports for one location (read-only, no API calls):

  <loc>_videos_full.csv   every video: month, title, channel, views, likes,
                          comments, category (+ themes for land/stay rows)
  <loc>_videos_light.csv  smaller cut: top-N videos by views PLUS every
                          real_estate_land / homestay_hospitality video
  <loc>_top_channels.csv  top channels with video count, views and share %

Views/likes/comments are each video's latest snapshot (current totals),
not growth over time. Titles are cut to 90 chars; descriptions are omitted.

Usage:
    python scripts/export_video_level_csv.py --location auroville
"""
import argparse
import csv
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

from social_intel.db import get_db

THEME_CATEGORIES = {"real_estate_land", "homestay_hospitality"}
FIELDS = ["video_id", "month", "title", "channel", "views", "likes", "comments", "category", "themes"]


def clean(s, n):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--location", required=True)
    ap.add_argument("--platform", default="youtube")
    ap.add_argument("--top-n", type=int, default=500)
    ap.add_argument("--out-dir", default="reports/csv_exports")
    args = ap.parse_args()

    db = get_db()
    ents = {e["platform_id"]: e for e in db["si_entities"].find(
        {"location_tags": args.location, "platform": args.platform})}
    chan = {c["_id"]: c.get("channel_title", "?") for c in db["si_channels"].find(
        {"location_tags": args.location, "platform": args.platform})}
    ana = {a["target_id"]: a for a in db["si_analysis"].find({"analysis_target": "entity"}) if a["target_id"] in ents}
    snap = {}
    for s in db["si_stat_snapshots"].find({}):
        p = s["platform_id"]
        if p in ents and (p not in snap or str(s["scraped_at"]) > str(snap[p]["scraped_at"])):
            snap[p] = s

    rows = []
    for pid, e in ents.items():
        s, a = snap.get(pid, {}), ana.get(pid, {})
        cat = a.get("category") or ""
        rows.append({
            "video_id": pid,
            "month": str(e.get("published_at") or "")[:7],
            "title": clean(e.get("title"), 90),
            "channel": clean(chan.get(e.get("channel_id"), ""), 40),
            "views": s.get("view_count") or 0, "likes": s.get("like_count") or 0,
            "comments": s.get("comment_count") or 0, "category": cat,
            "themes": "|".join((a.get("themes") or [])[:4]) if cat in THEME_CATEGORIES else "",
        })
    rows.sort(key=lambda r: -r["views"])

    out = os.path.join(args.out_dir, args.location)
    os.makedirs(out, exist_ok=True)

    def write(name, data, fields):
        path = os.path.join(out, name)
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(data)
        print(f"{path}: {len(data)} rows, {os.path.getsize(path) / 1024:.0f} KB")

    write(f"{args.location}_videos_full.csv", rows, FIELDS)
    top_ids = {r["video_id"] for r in rows[: args.top_n]}
    light = [r for r in rows if r["video_id"] in top_ids or r["category"] in THEME_CATEGORIES]
    write(f"{args.location}_videos_light.csv", light, FIELDS)

    by_ch = defaultdict(lambda: [0, 0])
    for r in rows:
        by_ch[r["channel"]][0] += 1
        by_ch[r["channel"]][1] += r["views"]
    total_views = sum(r["views"] for r in rows) or 1
    ch_rows = [{"channel": c, "videos": v[0], "views": v[1], "share_of_views_pct": round(100 * v[1] / total_views, 2)}
               for c, v in sorted(by_ch.items(), key=lambda kv: -kv[1][1])[:30]]
    write(f"{args.location}_top_channels.csv", ch_rows, ["channel", "videos", "views", "share_of_views_pct"])
    print(f"total videos {len(rows)}, total views {total_views:,}; top-10 channels hold "
          f"{sum(r['share_of_views_pct'] for r in ch_rows[:10]):.1f}% of views")


if __name__ == "__main__":
    main()
