"""
One-time supplementary hydration pass for the Sakleshpur YouTube candidate
list surfaced via independent web search (see
sakleshpur_web_search_candidates.md), NOT YouTube's own search.list API.

Only touches general-bucket endpoints (videos.list, channels.list) --
zero search.list calls, zero search-quota spend. New channels found here
are registered with discovered_by.method="web_search" (distinct from the
normal discover() path's "search") so provenance can be told apart later;
they then flow into the normal enumerate_entities()/backfill path on the
next regular pipeline run -- no special-case handling needed there.

Usage:
    python scripts/hydrate_web_search_candidates.py
"""

import sys

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from datetime import datetime, timezone

import yaml
from dotenv import load_dotenv
from googleapiclient.errors import HttpError

load_dotenv()

from social_intel.db import get_db
from social_intel import quota
from social_intel.collectors.youtube import (
    YouTubeCollector,
    GENERAL_BUCKET,
    GENERAL_DAILY_CAP,
    is_quota_exceeded_error,
)

LOCATION = "sakleshpur"

# Candidate video IDs from sakleshpur_web_search_candidates.md, deduped
# (l4NdnOYqfNg appears in both Angle 3 and Angle 6). Titles are for
# reporting only -- real metadata comes fresh from videos.list below.
CANDIDATE_VIDEO_IDS = [
    # Angle 1 -- Homestay
    "p79hyJOpfKg", "98N2sJRAwao", "1WAt_G5m4Xw", "SBEZnb_hrqw", "GT7GmygrpSg",
    "YyLGY2qNtPk", "ABvLSIinWbA", "nRKKICd5X6o", "1bEPoPDEWKY", "elN084kB8RU",
    # Angle 2 -- Real estate / land / coffee estate
    "t3nLK5bh9_o", "vCDMbg6VqYA", "L3MZpYU0d7U", "HUjgsU0EA6E", "QpblL-11ODg",
    "CNebmx2xy6A", "ddOWhJbGv-o", "46DHvC_J9Xo", "6zD5uJNr2jk", "vROUvydI0xM",
    # Angle 3 -- Trekking / waterfalls / nature
    "fwqJ-Wjkz7g", "GMNYoC6sHqE", "YmyUzwGHnwA", "gcrrvX535eg", "BdOklu06aP4",
    "2xjSbiWSvWM", "hBYsoTn3sM4", "l4NdnOYqfNg", "KSrLyaXsdek", "E2lRU73chmA",
    # Angle 4 -- Kannada script query
    "eIKfiiW3_c0", "WQ2HkQroCqs", "dSF7DuGmFpw", "DP71Aroq_3E", "Ivk7nHCWqFI",
    "rSUj5uOefPU", "oRuG7U_G6yk", "IB00lMzIE-s",
    # Angle 5 -- Monsoon / landslide news
    "xzGUmfk2Hq8", "xCbguiYxk5Q", "3fiFkvToRs8", "onm6Fie-pio", "IQZVPTwlA6g",
    "mcvIJjbCVPA",
    # Angle 6 -- Shorts (l4NdnOYqfNg is a duplicate of Angle 3's listing --
    # kept here too, matching the source doc verbatim; deduped at runtime below)
    "Y0b72QkzG78", "7DCep5SKZ0M", "l4NdnOYqfNg", "-qPss6u0SO0", "opJyNXDoJ-U",
    "VE6T6SooN9M", "rgVRD6WjcWI", "5Kp3X9zUyQ8", "aaubP1znS30", "rujNeSbXwN0",
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def make_run_id() -> str:
    ts = _now().strftime("%Y%m%dT%H%M%SZ")
    return f"si_{LOCATION}_youtube_websearch_hydration_{ts}"


def load_relevance_terms() -> list[str]:
    with open("config/locations.yaml") as f:
        config = yaml.safe_load(f)
    for entry in config.get("locations", []):
        if entry["slug"] == LOCATION:
            return entry.get("platforms", {}).get("youtube", {}).get(
                "discovery_queries", entry.get("discovery_queries", [LOCATION])
            )
    raise ValueError(f"Location '{LOCATION}' not found in config/locations.yaml")


def main():
    video_ids = list(dict.fromkeys(CANDIDATE_VIDEO_IDS))  # dedupe, preserve order
    print(f"=== Web-search candidate hydration: {len(CANDIDATE_VIDEO_IDS)} listed, "
          f"{len(video_ids)} unique ===")

    collector = YouTubeCollector()
    db = get_db()
    run_id = make_run_id()
    relevance_terms = load_relevance_terms()
    print(f"Relevance terms in effect for this pass: {relevance_terms}")

    db["si_runs"].insert_one({
        "_id": run_id,
        "location": LOCATION,
        "platform": "youtube",
        "started_at": _now(),
        "completed_at": None,
        "status": "running",
        "stages_completed": [],
        "quota_used": {},
        "quota_cost_usd": 0.0,
        "failure_reason": None,
    })

    # --- Step 1: which are already known? ---
    existing_docs = list(db["si_entities"].find(
        {"_id": {"$in": [f"youtube:{v}" for v in video_ids]}}, {"_id": 1},
    ))
    already_known = {d["_id"].split(":", 1)[1] for d in existing_docs}
    new_ids = [v for v in video_ids if v not in already_known]

    print(f"\nAlready in si_entities: {len(already_known)}/{len(video_ids)}")
    print(f"Genuinely new: {len(new_ids)}/{len(video_ids)}")

    resolved_videos = []  # list of (vid, item) from videos.list
    search_list_calls = 0  # sanity counter -- must stay 0 all the way through

    # --- Step 2: resolve new videos via videos.list (general bucket) ---
    for i in range(0, len(new_ids), 50):
        batch = new_ids[i:i + 50]
        allowed, msg = quota.can_use("youtube", GENERAL_BUCKET, planned_units=1, daily_cap=GENERAL_DAILY_CAP)
        if msg:
            print(f"[quota] {msg}")
        if not allowed:
            print("[hydrate] General quota exhausted, stopping videos.list resolution.")
            break
        try:
            resp = collector.youtube.videos().list(
                part="snippet,contentDetails,statistics",
                id=",".join(batch),
            ).execute()
            quota.record_usage(run_id, "youtube", GENERAL_BUCKET, units=1)
            for item in resp.get("items", []):
                resolved_videos.append((item["id"], item))
        except HttpError as e:
            if is_quota_exceeded_error(e):
                print("[hydrate] YouTube general quota confirmed exhausted -- stopping.")
                break
            print(f"[hydrate] videos.list error: {e}")

    found_ids = {vid for vid, _ in resolved_videos}
    unresolvable = [v for v in new_ids if v not in found_ids]
    if unresolvable:
        print(f"\n{len(unresolvable)} candidate ID(s) did not resolve via videos.list "
              f"(private/deleted/region-blocked): {unresolvable}")

    # --- Step 3: distinct new channel_ids among resolved videos ---
    channel_ids_seen = {}  # channel_id -> channel_title, from resolved videos
    for vid, item in resolved_videos:
        cid = item["snippet"]["channelId"]
        channel_ids_seen[cid] = item["snippet"]["channelTitle"]

    existing_channel_docs = list(db["si_channels"].find(
        {"_id": {"$in": [f"youtube:{cid}" for cid in channel_ids_seen]}}, {"_id": 1},
    ))
    already_tracked_channel_ids = {d["_id"].split(":", 1)[1] for d in existing_channel_docs}
    genuinely_new_channel_ids = [cid for cid in channel_ids_seen if cid not in already_tracked_channel_ids]

    print(f"\nDistinct channels among new videos: {len(channel_ids_seen)}")
    print(f"  Already tracked in si_channels: {len(already_tracked_channel_ids)} "
          f"{sorted(already_tracked_channel_ids) if already_tracked_channel_ids else ''}")
    print(f"  Genuinely new channels to register: {len(genuinely_new_channel_ids)}")

    # --- Step 4: register new channels via channels.list (general bucket) ---
    registered_channels = []
    for i in range(0, len(genuinely_new_channel_ids), 50):
        batch = genuinely_new_channel_ids[i:i + 50]
        allowed, msg = quota.can_use("youtube", GENERAL_BUCKET, planned_units=1, daily_cap=GENERAL_DAILY_CAP)
        if msg:
            print(f"[quota] {msg}")
        if not allowed:
            print("[hydrate] General quota exhausted, stopping channels.list resolution.")
            break
        try:
            resp = collector.youtube.channels().list(
                part="contentDetails,snippet",
                id=",".join(batch),
            ).execute()
            quota.record_usage(run_id, "youtube", GENERAL_BUCKET, units=1)
            for item in resp.get("items", []):
                cid = item["id"]
                uploads_playlist = item["contentDetails"]["relatedPlaylists"]["uploads"]
                doc = {
                    "_id": f"youtube:{cid}",
                    "platform": "youtube",
                    "platform_channel_id": cid,
                    "channel_title": channel_ids_seen[cid],
                    "uploads_playlist_id": uploads_playlist,
                    "platform_ref": {"uploads_playlist_id": uploads_playlist},
                    "location_tags": [LOCATION],
                    "discovered_by": [{
                        "run_id": run_id,
                        "method": "web_search",
                        "query": None,
                        "location": LOCATION,
                        "discovered_at": _now(),
                    }],
                    "last_enumerated_at": None,
                    "last_enumerated_entity_id": None,
                    "tracking_status": "active",
                    "retired_at": None,
                    "created_at": _now(),
                    "updated_at": _now(),
                }
                db["si_channels"].update_one(
                    {"_id": doc["_id"]},
                    {
                        "$setOnInsert": {k: v for k, v in doc.items() if k not in ("discovered_by", "location_tags")},
                        "$addToSet": {"location_tags": LOCATION},
                        "$push": {"discovered_by": doc["discovered_by"][0]},
                    },
                    upsert=True,
                )
                registered_channels.append(cid)
        except HttpError as e:
            if is_quota_exceeded_error(e):
                print("[hydrate] YouTube general quota confirmed exhausted -- stopping.")
                break
            print(f"[hydrate] channels.list error: {e}")

    # --- Step 5: apply the SAME relevance filter as enumerate_entities() ---
    written_entities = []
    filtered_out = []
    for vid, item in resolved_videos:
        snippet = item["snippet"]
        title = snippet["title"]
        description = snippet.get("description", "")
        haystack = f"{title} {description}".lower()
        if relevance_terms and not any(term.lower() in haystack for term in relevance_terms):
            filtered_out.append((vid, title))
            continue

        channel_id = snippet["channelId"]
        doc = {
            "_id": f"youtube:{vid}",
            "platform": "youtube",
            "platform_id": vid,
            "channel_id": f"youtube:{channel_id}",
            "title": title,
            "description": description,
            "published_at": snippet["publishedAt"],
            "location_tags": [LOCATION],
            "discovered_by": [{
                "run_id": run_id,
                "method": "web_search",
                "query": None,
                "location": LOCATION,
                "discovered_at": _now(),
            }],
            "platform_ext": {
                "duration_iso8601": item["contentDetails"].get("duration", ""),
                "category_id": snippet.get("categoryId", ""),
                "tags": snippet.get("tags", []),
                "comments_disabled": None,
            },
            "data_quality": {"thin": False, "reasons": []},
            "retired_at": None,
            "created_at": _now(),
            "updated_at": _now(),
        }
        db["si_entities"].update_one(
            {"_id": doc["_id"]},
            {
                "$setOnInsert": {k: v for k, v in doc.items() if k not in ("discovered_by", "updated_at")},
                "$push": {"discovered_by": doc["discovered_by"][0]},
                "$set": {"updated_at": _now()},
            },
            upsert=True,
        )
        written_entities.append((vid, title))

    db["si_runs"].update_one(
        {"_id": run_id},
        {"$set": {
            "status": "completed",
            "completed_at": _now(),
            "stages_completed": ["web_search_hydration"],
        }},
    )

    # --- Report ---
    print("\n=== Report ===")
    print(f"Candidates listed: {len(CANDIDATE_VIDEO_IDS)} (unique: {len(video_ids)})")
    print(f"Already known (in si_entities before this run): {len(already_known)}")
    print(f"Resolved via videos.list: {len(resolved_videos)}")
    print(f"New entities written to si_entities: {len(written_entities)}")
    for vid, title in written_entities:
        print(f"  + {vid}  {title}")
    print(f"Filtered out by relevance_terms (not written): {len(filtered_out)}")
    for vid, title in filtered_out:
        print(f"  - {vid}  {title}")
    print(f"New channels registered in si_channels (method=web_search): {len(registered_channels)}")
    for cid in registered_channels:
        print(f"  + {cid}  {channel_ids_seen[cid]}")
    print(f"\nsearch.list calls made this run: {search_list_calls} (must be 0)")
    print(f"run_id: {run_id}")


if __name__ == "__main__":
    main()
