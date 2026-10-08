"""
YouTube collector — the ID-based enumeration spine.

Core principle (from the infrastructure research report): search.list is
non-deterministic and quota-capped (~100/day as of the June 2026 granular
bucket split), so it is used ONLY to seed the si_channels registry.
Everything else enumerates via channels.list -> playlistItems.list ->
videos.list, which is cheap (1 unit/call), stable, and complete for a
known channel.

Every write in this file goes through the Pydantic models in
social_intel.models so the schema doc and the actual writes can never
drift apart silently.
"""

import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from social_intel.collectors.base import PlatformCollector
from social_intel.db import get_db, as_aware_utc
from social_intel import quota

def _load_youtube_keys() -> list[str]:
    keys = []
    for i in range(1, 4):
        val = os.environ.get(f"YOUTUBE_API_KEY_{i}")
        if val and val.strip():
            keys.append(val.strip())
    return keys


YOUTUBE_API_KEYS = _load_youtube_keys()

MAX_RESULTS_PER_SEARCH = 50
SEARCH_PAGES_PER_QUERY_CAP = 2          # keep search spend predictable
COMMENTS_PER_PAGE = 100                  # YouTube's own max maxResults per commentThreads.list call
# Safety ceiling on TOTAL comments fetched per video, not a per-page
# limit -- fetch_comments() paginates via nextPageToken until the API
# is exhausted rather than stopping at one page, so this exists only to
# bound a genuinely pathological video (viral/spam-flooded), not to
# reintroduce the old 100-comment truncation for realistic videos. Set
# comfortably above the real per-video totals found during the
# truncation-scope diagnostic (max observed: ~2,764 Chikmagalur / 1,145
# Sakleshpur, across a 20-video live-checked sample per location) --
# see fetch_comments()'s docstring for what happens if a video ever
# actually hits it.
COMMENTS_SAFETY_CEILING_PER_VIDEO = 5000
MAX_ENTITIES_CHECKED_PER_CHANNEL_PER_RUN = 300  # bounds both quota burn and
                                                  # storage for channels with a
                                                  # huge backlog and no watermark yet

# Three-tier per-channel budget system, replacing a binary skip/don't-skip:
# a channel's lifetime yield_ratio (relevant_videos_written /
# videos_checked_lifetime) decides how much per-run budget it gets, once
# there's enough sample (BUDGET_MIN_SAMPLE) to judge it on.
BUDGET_MIN_SAMPLE = 300           # below this many lifetime-checked, stay "full" -- not enough data to judge
BUDGET_YIELD_FULL_THRESHOLD = 0.03  # yield_ratio >= this keeps/restores "full"
BUDGET_TIER_CAPS = {"full": MAX_ENTITIES_CHECKED_PER_CHANNEL_PER_RUN, "reduced": 40, "skip": 0}

# Quota buckets (see social_intel.quota) — YouTube-specific caps, owned here
SEARCH_BUCKET = "search"
SEARCH_DAILY_CAP = 100          # ~100 CALLS/day post June-2026 granular split (call-count cap, not a unit cap)
GENERAL_BUCKET = "general"
GENERAL_DAILY_CAP = 10_000      # units/day


def _now() -> datetime:
    return datetime.now(timezone.utc)


def is_quota_exceeded_error(e: HttpError) -> bool:
    """Real Google-side daily quota exhaustion is a 403 whose error body
    reason is "quotaExceeded" -- distinct from other 403s (e.g. a
    specific video's comments being disabled). HttpError's structured
    fields have varied across google-api-python-client versions, but
    the reason string in the error body has been stable, so string
    containment on str(e) is the reliable check here."""
    status = getattr(getattr(e, "resp", None), "status", None)
    return status == 403 and "quotaExceeded" in str(e)


@dataclass
class WalkPlan:
    """Decision output of compute_walk_plan() -- what to actually fetch
    full details for and write, plus the channel's next state."""
    to_process: list[str]
    new_last_enumerated_entity_id: str | None
    new_history_complete: bool
    new_backfill_cursor_id: str | None
    stop_reason: str   # "no_items" | "cheap_skip" | "reached_frontier" | "hit_depth_cap" | "exhausted"
    checked_count: int


def compute_walk_plan(video_ids: Iterable[str], channel_ref: dict, max_checked: int) -> WalkPlan:
    """Pure state-machine decision for the enumerate_entities() walk --
    no API calls, no DB access, so it can be unit-tested with synthetic
    data (see tests/test_enumerate_walk.py) instead of live YouTube
    calls. video_ids is newest-to-oldest, any iterable -- a plain list
    in tests, a lazily-paginating generator in production (this
    function stops pulling from it the moment it decides to stop, so a
    lazy generator never over-fetches pages).

    Two separate pointers drive the decision (see models.py SiChannel):
      - last_enumerated_entity_id: the FRONTIER, newest video seen as of
        the last run.
      - backfill_cursor_id / history_complete: whether the FULL upload
        history has ever been fully walked. A channel can have an
        up-to-date frontier while still mid-backfill on older history.

    Videos in the "already processed in a prior run" region (before
    reaching backfill_cursor_id) are fast-forwarded WITHOUT counting
    toward checked_count and WITHOUT needing a detail-fetch -- they're
    already in si_entities. checked_count and the depth cap only apply
    to genuinely new-to-backfill territory, so each call makes real
    forward progress instead of getting stuck re-discovering the same
    boundary every time."""
    history_complete = channel_ref.get("history_complete", False)
    last_known = channel_ref.get("last_enumerated_entity_id")
    backfill_cursor_id = channel_ref.get("backfill_cursor_id")

    passed_cursor = backfill_cursor_id is None
    current_newest = None
    checked_count = 0
    to_process: list[str] = []
    last_processed_id = None
    stop_reason = "exhausted"

    for vid in video_ids:
        if current_newest is None:
            current_newest = vid
            if history_complete and current_newest == last_known:
                # Cheap-skip: nothing new since last run AND history was
                # already fully walked.
                return WalkPlan(
                    to_process=[],
                    new_last_enumerated_entity_id=last_known,
                    new_history_complete=True,
                    new_backfill_cursor_id=None,
                    stop_reason="cheap_skip",
                    checked_count=0,
                )

        if history_complete and vid == last_known:
            # (a) Legitimately caught up to the previously-known frontier.
            stop_reason = "reached_frontier"
            break

        if not passed_cursor:
            # (b) Still in the "already processed last run" fast-forward
            # region -- no checked_count, no detail-fetch.
            if vid == backfill_cursor_id:
                passed_cursor = True
            continue

        # (c) Genuinely new-to-backfill territory.
        checked_count += 1
        if checked_count > max_checked:
            stop_reason = "hit_depth_cap"
            break
        to_process.append(vid)
        last_processed_id = vid
    else:
        stop_reason = "exhausted"

    if current_newest is None:
        # Never even got a first item (empty playlist, or interrupted
        # before any progress) -- learned nothing, leave state untouched.
        return WalkPlan(
            to_process=[],
            new_last_enumerated_entity_id=None,
            new_history_complete=history_complete,
            new_backfill_cursor_id=backfill_cursor_id,
            stop_reason="no_items",
            checked_count=0,
        )

    if stop_reason == "hit_depth_cap":
        new_history_complete = False
        new_backfill_cursor_id = last_processed_id
    else:  # "reached_frontier" or "exhausted"
        new_history_complete = True
        new_backfill_cursor_id = None

    return WalkPlan(
        to_process=to_process,
        new_last_enumerated_entity_id=current_newest,
        new_history_complete=new_history_complete,
        new_backfill_cursor_id=new_backfill_cursor_id,
        stop_reason=stop_reason,
        checked_count=checked_count,
    )


@dataclass
class BudgetUpdate:
    """Decision output of compute_budget_update() -- the channel's new
    lifetime totals and the tier they resolve to."""
    videos_checked_lifetime: int
    relevant_videos_written: int
    yield_ratio: float | None
    budget_tier: str


def compute_budget_update(prior_checked: int, prior_relevant: int,
                           checked_this_run: int, relevant_this_run: int) -> BudgetUpdate:
    """Pure state-machine decision for the three-tier budget system --
    no API calls, no DB access, so it can be unit-tested with synthetic
    ints (see tests/test_budget_tier.py) the same way compute_walk_plan()
    is. Rolls this run's checked/relevant counts into the channel's
    lifetime totals, then re-derives yield_ratio and budget_tier from
    those totals.

    Below BUDGET_MIN_SAMPLE lifetime-checked, budget_tier always stays
    "full" -- a channel isn't judged on too small a sample."""
    checked = prior_checked + checked_this_run
    relevant = prior_relevant + relevant_this_run
    yield_ratio = (relevant / checked) if checked > 0 else None

    if checked < BUDGET_MIN_SAMPLE:
        tier = "full"
    elif yield_ratio >= BUDGET_YIELD_FULL_THRESHOLD:
        tier = "full"
    elif yield_ratio > 0.0:
        tier = "reduced"
    else:
        tier = "skip"

    return BudgetUpdate(
        videos_checked_lifetime=checked,
        relevant_videos_written=relevant,
        yield_ratio=yield_ratio,
        budget_tier=tier,
    )


class YouTubeKeyPool:
    """Wraps up to 3 YouTube Data API keys, each with its OWN
    search/general bucket dead-flags for this run (separate Google
    Cloud quotas per key, not shared -- see quota.py's account_index
    param). Per-instance, per-run only, same reasoning as the old
    single-key dead-flags: a new YouTubeCollector is built per run."""

    def __init__(self, api_keys: list[str]):
        if not api_keys:
            raise RuntimeError("No YOUTUBE_API_KEY_1/2/3 set.")
        self.services = [build("youtube", "v3", developerKey=k) for k in api_keys]
        self._dead = [{"search": False, "general": False} for _ in api_keys]

    def current(self, bucket: str):
        """Returns (key_index, service) for the first key not yet
        confirmed-dead this run for `bucket`, or None if all are dead."""
        for i, svc in enumerate(self.services):
            if not self._dead[i][bucket]:
                return i, svc
        return None

    def mark_dead(self, key_index: int, bucket: str) -> None:
        self._dead[key_index][bucket] = True


class YouTubeCollector(PlatformCollector):
    platform = "youtube"

    def __init__(self):
        self.key_pool = YouTubeKeyPool(YOUTUBE_API_KEYS)
        self.db = get_db()

    def _call_with_key_rotation(self, bucket: str, run_id: str, daily_cap: int, make_call):
        """make_call(service) -> executes the API call with the given
        key's service object. Tries the current live key for `bucket`;
        on a real quotaExceeded 403 OR the local daily-cap check
        failing, marks that key dead for this bucket THIS RUN and
        retries with the next live key. Returns the API response, or
        None if every key is exhausted/dead for this bucket -- callers
        treat that exactly like the old single-key "general/search
        bucket dead" case (graceful degradation, not a crash)."""
        while True:
            current = self.key_pool.current(bucket)
            if current is None:
                return None
            key_index, service = current

            allowed, msg = quota.can_use("youtube", bucket, planned_units=1, daily_cap=daily_cap, account_index=key_index)
            if msg:
                print(f"[quota] key{key_index + 1}: {msg}")
            if not allowed:
                self.key_pool.mark_dead(key_index, bucket)
                print(f"[youtube] key{key_index + 1} {bucket} bucket exhausted for today (cap), rotating to next key.")
                continue

            try:
                resp = make_call(service)
                quota.record_usage(run_id, "youtube", bucket, units=1, account_index=key_index)
                return resp
            except HttpError as e:
                if is_quota_exceeded_error(e):
                    self.key_pool.mark_dead(key_index, bucket)
                    print(f"[youtube] key{key_index + 1} {bucket} quota confirmed exhausted via real API response, rotating to next key.")
                    continue
                raise

    # -----------------------------------------------------------------
    # DISCOVER — search.list, quota-gated, seeds si_channels only
    # -----------------------------------------------------------------

    SAMPLE_CHECK_SIZE = 15

    def _sample_relevance_check(self, uploads_playlist: str, run_id: str,
                                  relevance_terms: list[str], sample_size: int = 15) -> bool:
        """PART B: cheap pre-registration triage. Fetches only the most
        recent `sample_size` uploads (single playlistItems.list page,
        part=snippet -- no videos.list call needed) and checks
        title+description against relevance_terms. Returns True if at
        least one hit. Fails OPEN (returns True) on any error or empty
        vocabulary -- a channel should never be wrongly downgraded just
        because this cheap check itself couldn't run."""
        if not relevance_terms:
            return True
        try:
            resp = self._call_with_key_rotation(GENERAL_BUCKET, run_id, GENERAL_DAILY_CAP,
                lambda svc: svc.playlistItems().list(
                    part="snippet", playlistId=uploads_playlist, maxResults=sample_size,
                ).execute())
        except HttpError as e:
            print(f"[discover] pre-registration sample check error: {e}")
            return True
        if resp is None:
            return True
        for item in resp.get("items", []):
            snippet = item.get("snippet", {})
            title = snippet.get("title", "")
            description = snippet.get("description", "")
            haystack = f"{title} {description}".lower()
            if any(term.lower() in haystack for term in relevance_terms):
                return True
        return False

    def discover(self, location: str, run_id: str, queries: list[str] | None = None,
                 relevance_terms: list[str] | None = None) -> list[dict]:
        """Seed si_channels for a location. Only called when si_channels
        has no/stale entries for this location — see should_discover().
        Treats search results as a thin, provisional candidate set:
        every discovered channel is written with a full DiscoveryEvent
        for provenance, never silently trusted as complete."""
        queries = queries or [location]
        discovered_channels = {}

        for query in queries:
            if self.key_pool.current(SEARCH_BUCKET) is None:
                break
            next_page_token = None
            pages = 0
            while pages < SEARCH_PAGES_PER_QUERY_CAP:
                if self.key_pool.current(SEARCH_BUCKET) is None:
                    break

                try:
                    resp = self._call_with_key_rotation(SEARCH_BUCKET, run_id, SEARCH_DAILY_CAP,
                        lambda svc: svc.search().list(
                            part="snippet", q=query, type="video",
                            maxResults=MAX_RESULTS_PER_SEARCH, pageToken=next_page_token,
                        ).execute())
                except HttpError as e:
                    print(f"[discover] search error for '{query}': {e}")
                    break

                if resp is None:
                    print(f"[discover] Search budget exhausted on all keys, stopping discovery for '{location}'. "
                          f"Falling back to enumeration of already-known channels only.")
                    break

                pages += 1
                for item in resp.get("items", []):
                    channel_id = item["snippet"]["channelId"]
                    channel_title = item["snippet"]["channelTitle"]
                    discovered_channels[channel_id] = channel_title

                next_page_token = resp.get("nextPageToken")
                if not next_page_token:
                    break
                time.sleep(0.2)

        # Resolve uploads-playlist ID for each newly discovered channel
        # and upsert into si_channels with provenance.
        results = []
        channel_ids = list(discovered_channels.keys())
        for i in range(0, len(channel_ids), 50):
            if self.key_pool.current(GENERAL_BUCKET) is None:
                print("[discover] General quota exhausted on all keys mid-resolve, stopping.")
                break
            batch = channel_ids[i:i + 50]
            try:
                resp = self._call_with_key_rotation(GENERAL_BUCKET, run_id, GENERAL_DAILY_CAP,
                    lambda svc: svc.channels().list(
                        part="contentDetails,snippet", id=",".join(batch),
                    ).execute())
                if resp is None:
                    print("[discover] General quota exhausted on all keys mid-resolve, stopping.")
                    break

                for item in resp.get("items", []):
                    cid = item["id"]
                    uploads_playlist = item["contentDetails"]["relatedPlaylists"]["uploads"]

                    # PART B: cheap pre-registration triage -- a zero-hit
                    # sample of the channel's most recent uploads gets
                    # registered at reduced tier instead of paying the
                    # full 300-video diagnostic walk from the start.
                    # Trade-off (deliberately not hidden): a channel with
                    # one good video outside its most recent 15 gets
                    # wrongly throttled early -- acceptable since
                    # "reduced" is a slower walk, not a permanent skip.
                    has_relevant_sample = self._sample_relevance_check(
                        uploads_playlist, run_id, relevance_terms or [],
                    )
                    initial_budget_tier = "full" if has_relevant_sample else "reduced"

                    doc = {
                        "_id": f"youtube:{cid}",
                        "platform": "youtube",
                        "platform_channel_id": cid,
                        "channel_title": discovered_channels[cid],
                        "uploads_playlist_id": uploads_playlist,
                        "platform_ref": {"uploads_playlist_id": uploads_playlist},
                        "location_tags": [location],
                        "budget_tier": initial_budget_tier,
                        "discovered_by": [{
                            "run_id": run_id,
                            "method": "search",
                            "query": location,
                            "location": location,
                            "discovered_at": _now(),
                        }],
                        "last_enumerated_at": None,
                        "last_enumerated_entity_id": None,
                        "tracking_status": "active",
                        "retired_at": None,
                        "created_at": _now(),
                        "updated_at": _now(),
                    }
                    self.db["si_channels"].update_one(
                        {"_id": doc["_id"]},
                        {
                            "$setOnInsert": {k: v for k, v in doc.items() if k not in ("discovered_by", "location_tags")},
                            "$addToSet": {"location_tags": location},
                            "$push": {"discovered_by": doc["discovered_by"][0]},
                        },
                        upsert=True,
                    )
                    results.append(doc)

            except HttpError as e:
                print(f"[discover] channels.list error: {e}")
                break

        print(f"[discover] '{location}': seeded/confirmed {len(results)} channels")
        return results

    def should_discover(self, location: str, staleness_days: int = 30) -> bool:
        """Only run search-based discovery if we have no channels for
        this location, or the newest discovery is stale. Keeps the
        scarce search bucket for genuinely new-channel discovery."""
        channel = self.db["si_channels"].find_one(
            {"location_tags": location, "tracking_status": "active"},
            sort=[("updated_at", -1)],
        )
        if not channel:
            return True
        age_days = (_now() - as_aware_utc(channel["updated_at"])).days
        return age_days > staleness_days

    # -----------------------------------------------------------------
    # ENUMERATE — playlistItems.list walk, stops at last-known video
    # -----------------------------------------------------------------

    def _iter_playlist_video_ids(self, uploads_playlist: str, run_id: str, interrupt: dict):
        """Lazily yields video IDs newest-to-oldest, fetching pages on
        demand. compute_walk_plan() stops pulling from this the moment
        it decides to stop, so pages beyond that point are never
        fetched. Sets interrupt["interrupted"] = True if it had to stop
        early due to quota exhaustion or an API error (as opposed to
        genuinely running out of playlist items), so the caller can
        avoid treating that as a real completion."""
        next_page_token = None
        while True:
            if self.key_pool.current(GENERAL_BUCKET) is None:
                print("[enumerate] General quota exhausted on all keys mid-walk.")
                interrupt["interrupted"] = True
                return
            try:
                resp = self._call_with_key_rotation(GENERAL_BUCKET, run_id, GENERAL_DAILY_CAP,
                    lambda svc: svc.playlistItems().list(
                        part="contentDetails", playlistId=uploads_playlist,
                        maxResults=50, pageToken=next_page_token,
                    ).execute())
            except HttpError as e:
                print(f"[enumerate] playlistItems error: {e}")
                interrupt["interrupted"] = True
                return

            if resp is None:
                print("[enumerate] General quota exhausted on all keys mid-walk.")
                interrupt["interrupted"] = True
                return

            items = resp.get("items", [])
            if not items:
                return
            for item in items:
                yield item["contentDetails"]["videoId"]

            next_page_token = resp.get("nextPageToken")
            if not next_page_token:
                return
            time.sleep(0.2)

    def _build_youtube_entity_doc(self, item: dict, channel_id: str, location_tags: list[str],
                                    run_id: str, method: str = "manual") -> dict:
        """Shared by enumerate_entities() and recheck_relevance() (PART A.2)
        -- same si_entities doc shape either way, only discovered_by.method
        differs by caller if ever needed."""
        vid = item["id"]
        snippet = item["snippet"]
        title = snippet["title"]
        description = snippet.get("description", "")
        return {
            "_id": f"youtube:{vid}",
            "platform": "youtube",
            "platform_id": vid,
            "channel_id": channel_id,
            "title": title,
            "description": description,
            "published_at": snippet["publishedAt"],
            "location_tags": location_tags,
            "discovered_by": [{
                "run_id": run_id,
                "method": method,
                "query": None,
                "location": location_tags[0] if location_tags else None,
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

    def enumerate_entities(self, channel_ref: dict, run_id: str,
                            relevance_terms: list[str] | None = None) -> list[dict]:
        """Walk a channel's uploads playlist newest-first. The actual
        walk decision (what to fast-forward past, what to process, when
        to stop) is delegated to compute_walk_plan() -- a pure function
        kept separate so it can be unit-tested with synthetic data (see
        tests/test_enumerate_walk.py) rather than live API calls. This
        method just supplies the lazy paginated video-ID stream, does
        the phase-2 detail-fetch + relevance filter + write for whatever
        compute_walk_plan() decides needs it, and persists the resulting
        channel state.

        relevance_terms (from the location's discovery_queries, passed
        through state — never hardcoded here) filters what gets WRITTEN
        to si_entities."""
        channel_id = channel_ref["_id"]
        uploads_playlist = channel_ref["uploads_playlist_id"]
        location_tags = channel_ref.get("location_tags", [])
        channel_name = channel_ref.get("channel_title", channel_id)

        if self.key_pool.current(GENERAL_BUCKET) is None:
            print(f"[enumerate] {channel_name}: general quota already confirmed exhausted on all keys this run, skipping.")
            return []

        max_checked = BUDGET_TIER_CAPS.get(
            channel_ref.get("budget_tier", "full"), MAX_ENTITIES_CHECKED_PER_CHANNEL_PER_RUN
        )

        interrupt = {"interrupted": False}
        video_id_stream = self._iter_playlist_video_ids(uploads_playlist, run_id, interrupt)
        plan = compute_walk_plan(video_id_stream, channel_ref, max_checked)

        if plan.stop_reason == "no_items":
            if interrupt["interrupted"]:
                print(f"[enumerate] {channel_name}: interrupted before any progress, skipping.")
            else:
                print(f"[enumerate] {channel_name}: no videos found.")
            return []

        if plan.stop_reason == "cheap_skip":
            print(f"[enumerate] {channel_name}: caught up, no new videos since last run (0 checked).")
            return []

        if interrupt["interrupted"] and plan.stop_reason == "exhausted":
            # The generator was cut short by quota/an API error, not a
            # genuine "reached the true end of the playlist" -- don't
            # let that masquerade as a completed backfill.
            plan.new_history_complete = False
            plan.new_backfill_cursor_id = plan.to_process[-1] if plan.to_process \
                else channel_ref.get("backfill_cursor_id")

        # Fetch full metadata for the videos the plan says need it (batched)
        entities = []
        for i in range(0, len(plan.to_process), 50):
            if self.key_pool.current(GENERAL_BUCKET) is None:
                break
            batch = plan.to_process[i:i + 50]
            try:
                resp = self._call_with_key_rotation(GENERAL_BUCKET, run_id, GENERAL_DAILY_CAP,
                    lambda svc: svc.videos().list(
                        part="snippet,contentDetails,statistics", id=",".join(batch),
                    ).execute())
                if resp is None:
                    break

                for item in resp.get("items", []):
                    vid = item["id"]
                    snippet = item["snippet"]
                    title = snippet["title"]
                    description = snippet.get("description", "")

                    if relevance_terms:
                        haystack = f"{title} {description}".lower()
                        if not any(term.lower() in haystack for term in relevance_terms):
                            # Not relevant -- skip the write, but it's
                            # already counted in checked_count (from the
                            # walk above) and its ID was already walked
                            # past for frontier/backfill purposes, so it's
                            # never re-checked.
                            continue

                    doc = self._build_youtube_entity_doc(item, channel_id, location_tags, run_id)
                    self.db["si_entities"].update_one(
                        {"_id": doc["_id"]},
                        {
                            "$setOnInsert": {k: v for k, v in doc.items() if k not in ("discovered_by", "updated_at")},
                            "$push": {"discovered_by": doc["discovered_by"][0]},
                            "$set": {"updated_at": _now()},
                        },
                        upsert=True,
                    )
                    entities.append(doc)

            except HttpError as e:
                print(f"[enumerate] videos.list error: {e}")

        # Roll this run's checked/relevant counts into the channel's
        # lifetime totals and re-derive yield_ratio/budget_tier from them.
        budget = compute_budget_update(
            channel_ref.get("videos_checked_lifetime", 0),
            channel_ref.get("relevant_videos_written", 0),
            plan.checked_count,
            len(entities),
        )

        # Persist the channel state the plan decided on.
        self.db["si_channels"].update_one(
            {"_id": channel_id},
            {"$set": {
                "last_enumerated_entity_id": plan.new_last_enumerated_entity_id,
                "backfill_cursor_id": plan.new_backfill_cursor_id,
                "history_complete": plan.new_history_complete,
                "last_enumerated_at": _now(),
                "updated_at": _now(),
                "videos_checked_lifetime": budget.videos_checked_lifetime,
                "relevant_videos_written": budget.relevant_videos_written,
                "yield_ratio": budget.yield_ratio,
                "budget_tier": budget.budget_tier,
            }},
        )

        if interrupt["interrupted"] and plan.stop_reason != "hit_depth_cap":
            print(f"[enumerate] {channel_name} ({channel_id}): interrupted mid-walk, "
                  f"{plan.checked_count} checked, {len(entities)} written this run. "
                  f"Resuming from {plan.new_backfill_cursor_id} next run.")
        elif plan.stop_reason == "hit_depth_cap":
            print(f"[enumerate] {channel_name} ({channel_id}): {plan.checked_count} checked, "
                  f"{len(entities)} written this run. "
                  f"Backfill incomplete, resuming from {plan.new_backfill_cursor_id} next run.")
        elif plan.stop_reason == "exhausted":
            print(f"[enumerate] {channel_name} ({channel_id}): history fully backfilled, "
                  f"{plan.checked_count} total videos processed this run.")
        else:  # "reached_frontier"
            print(f"[enumerate] {channel_name} ({channel_id}): {plan.checked_count} checked, "
                  f"{len(entities)} written")

        return entities

    def recheck_relevance(self, channel_ref: dict, run_id: str, relevance_terms: list[str],
                           max_checked: int = MAX_ENTITIES_CHECKED_PER_CHANNEL_PER_RUN) -> list[dict]:
        """PART A.2 one-time recovery pass: re-walks a channel's uploads
        playlist and re-checks videos NOT already in si_entities against
        an expanded relevance_terms list. Recovering the ORIGINAL
        filtered-out videos from history is impossible -- a rejected
        video's ID/title was never persisted anywhere (see
        enumerate_entities' relevance filter, which just `continue`s) --
        so this re-fetches and re-checks instead. Deliberately does NOT
        touch last_enumerated_entity_id/backfill_cursor_id/
        history_complete: this is a recheck, not a normal enumeration
        walk, and must never perturb the frontier/backfill state the
        regular pipeline relies on."""
        channel_id = channel_ref["_id"]
        uploads_playlist = channel_ref["uploads_playlist_id"]
        location_tags = channel_ref.get("location_tags", [])
        channel_name = channel_ref.get("channel_title", channel_id)

        interrupt = {"interrupted": False}
        checked = 0
        to_fetch = []
        for vid in self._iter_playlist_video_ids(uploads_playlist, run_id, interrupt):
            if checked >= max_checked:
                break
            checked += 1
            if self.db["si_entities"].find_one({"_id": f"youtube:{vid}"}):
                continue  # already written -- not a recovery candidate
            to_fetch.append(vid)

        recovered = []
        for i in range(0, len(to_fetch), 50):
            if self.key_pool.current(GENERAL_BUCKET) is None:
                print(f"[recheck_relevance] {channel_name}: general quota exhausted, stopping.")
                break
            batch = to_fetch[i:i + 50]
            try:
                resp = self._call_with_key_rotation(GENERAL_BUCKET, run_id, GENERAL_DAILY_CAP,
                    lambda svc: svc.videos().list(
                        part="snippet,contentDetails,statistics", id=",".join(batch),
                    ).execute())
                if resp is None:
                    print(f"[recheck_relevance] {channel_name}: general quota exhausted, stopping.")
                    break
                for item in resp.get("items", []):
                    title = item["snippet"]["title"]
                    description = item["snippet"].get("description", "")
                    haystack = f"{title} {description}".lower()
                    if not any(term.lower() in haystack for term in relevance_terms):
                        continue  # still not relevant even with the expanded vocabulary
                    doc = self._build_youtube_entity_doc(item, channel_id, location_tags, run_id)
                    self.db["si_entities"].update_one(
                        {"_id": doc["_id"]},
                        {
                            "$setOnInsert": {k: v for k, v in doc.items() if k not in ("discovered_by", "updated_at")},
                            "$push": {"discovered_by": doc["discovered_by"][0]},
                            "$set": {"updated_at": _now()},
                        },
                        upsert=True,
                    )
                    recovered.append(doc)
            except HttpError as e:
                print(f"[recheck_relevance] {channel_name}: videos.list error: {e}")
                continue

        print(f"[recheck_relevance] {channel_name}: checked {checked} previously-unwritten "
              f"videos, recovered {len(recovered)}")
        return recovered

    # -----------------------------------------------------------------
    # SNAPSHOT_STATS — batched videos.list, append-only time series
    # -----------------------------------------------------------------

    def snapshot_stats(self, entity_ids: list[str], run_id: str) -> list[dict]:
        """entity_ids are bare YouTube video IDs (not the 'youtube:' prefixed
        si_entities._id). Writes one immutable snapshot per video into the
        si_stat_snapshots time-series collection."""
        if self.key_pool.current(GENERAL_BUCKET) is None:
            print("[snapshot_stats] general quota already confirmed exhausted on all keys this run, skipping.")
            return []

        snapshots = []
        for i in range(0, len(entity_ids), 50):
            if self.key_pool.current(GENERAL_BUCKET) is None:
                break
            batch = entity_ids[i:i + 50]
            try:
                resp = self._call_with_key_rotation(GENERAL_BUCKET, run_id, GENERAL_DAILY_CAP,
                    lambda svc: svc.videos().list(part="statistics", id=",".join(batch)).execute())
                if resp is None:
                    print("[snapshot_stats] General quota exhausted on all keys, stopping.")
                    break

                scraped_at = _now()
                # One commit for this call's whole batch (up to 50
                # videos) instead of one per snapshot -- see
                # Collection.batch_write() in sqlite_store.py.
                snapshots_coll = self.db["si_stat_snapshots"]
                with snapshots_coll.batch_write():
                    for item in resp.get("items", []):
                        stats = item.get("statistics", {})
                        snap = {
                            "platform_id": item["id"],
                            "scraped_at": scraped_at,
                            "run_id": run_id,
                            "view_count": int(stats.get("viewCount", 0)),
                            "like_count": int(stats["likeCount"]) if "likeCount" in stats else None,
                            "comment_count": int(stats.get("commentCount", 0)),
                            "dislikes_estimate": None,  # not implemented — see schema doc note
                        }
                        snapshots_coll.insert_one(snap)
                        snapshots.append(snap)

            except HttpError as e:
                print(f"[snapshot_stats] videos.list error: {e}")

        print(f"[snapshot_stats] wrote {len(snapshots)} snapshots")
        return snapshots

    # -----------------------------------------------------------------
    # FETCH_COMMENTS — commentThreads.list, disabled-comments aware
    # -----------------------------------------------------------------

    def _fetch_replies_for_thread(self, parent_comment_id: str, entity_id: str, run_id: str,
                                    current_total: int) -> list[dict]:
        """Paginated comments.list(parentId=...) walk for a single
        top-level thread's replies -- only called when that thread's
        totalReplyCount > 0. Same general-bucket quota pattern and same
        graceful-stop-on-exhaustion behavior as fetch_comments()'s own
        top-level pagination: returns whatever replies were collected
        so far rather than crashing or discarding them.

        current_total is the count of comments already collected for
        this video BEFORE this thread's replies (top-level comments +
        replies from earlier threads in this same fetch_comments()
        call) -- checked against COMMENTS_SAFETY_CEILING_PER_VIDEO
        after each reply page, so one reply-flooded thread can't blow
        past the ceiling on its own regardless of how many pages its
        own replies would otherwise take."""
        replies = []
        page_token = None
        while True:
            resp = self._call_with_key_rotation(GENERAL_BUCKET, run_id, GENERAL_DAILY_CAP,
                lambda svc, pt=page_token: svc.comments().list(
                    part="snippet", parentId=parent_comment_id, maxResults=COMMENTS_PER_PAGE,
                    textFormat="plainText", pageToken=pt,
                ).execute())
            if resp is None:
                print(f"[fetch_comments] General quota exhausted mid-reply-walk for parent "
                      f"{parent_comment_id}, stopping at {len(replies)} replies collected.")
                break

            for item in resp.get("items", []):
                c = item["snippet"]
                comment_id = item["id"]
                replies.append({
                    "_id": f"youtube:{comment_id}",
                    "platform": "youtube",
                    "platform_id": entity_id,
                    "comment_id": comment_id,
                    "author_hash": _hash_author(c.get("authorDisplayName", "")),
                    "text_original": c.get("textOriginal", c.get("textDisplay", "")),
                    "text_display": c.get("textDisplay", ""),
                    "published_at": c.get("publishedAt"),
                    "like_count": c.get("likeCount", 0),
                    "is_reply": True,
                    "parent_comment_id": parent_comment_id,
                    "lang_detected": None,  # filled by language_id analysis stage, same as top-level
                    "run_id": run_id,
                    "created_at": _now(),
                })

            if current_total + len(replies) >= COMMENTS_SAFETY_CEILING_PER_VIDEO:
                print(f"[fetch_comments] {entity_id} hit the {COMMENTS_SAFETY_CEILING_PER_VIDEO}-comment safety "
                      f"ceiling while paginating replies for parent {parent_comment_id} "
                      f"({current_total + len(replies)} collected) -- stopping early.")
                break

            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return replies

    def fetch_comments(self, entity_id: str, run_id: str) -> list[dict]:
        """entity_id is a bare YouTube video ID. Returns [] and marks
        comments_disabled=True on the entity if comments are off —
        this is an expected state, not an error.

        Paginates via nextPageToken until ONE of three things happens:
          - the API itself is exhausted (no nextPageToken) -- the
            normal, complete case;
          - the general quota bucket is exhausted mid-pagination (same
            graceful-degradation pattern as snapshot_stats()/
            enumerate_entities() elsewhere in this file) -- returns
            whatever was collected on prior pages rather than crashing
            or discarding it, and a later run picks the video up again
            from page 1 (no pageToken is persisted across runs);
          - COMMENTS_SAFETY_CEILING_PER_VIDEO is crossed -- checked
            after each top-level thread (including that thread's own
            replies), so the actual stored count can exceed the ceiling
            by up to one thread's worth. Logged loudly with the video
            ID so a genuinely pathological video (or a ceiling that
            turns out to be set too low) is visible rather than
            silently truncating like the old fixed 100-cap did. The
            ceiling counts replies too -- it bounds total per-video API
            cost, not just top-level comment count.

        For every top-level thread with totalReplyCount > 0, also walks
        and stores its replies (is_reply=True, parent_comment_id set to
        the owning thread's ID) via _fetch_replies_for_thread() --
        previously nonexistent (part="snippet" only was requested from
        commentThreads.list, and no reply data was ever read or
        stored, regardless of totalReplyCount)."""
        if self.key_pool.current(GENERAL_BUCKET) is None:
            print(f"[fetch_comments] general quota already confirmed exhausted on all keys this run, skipping {entity_id}.")
            return []

        comments = []
        page_token = None
        try:
            while True:
                resp = self._call_with_key_rotation(GENERAL_BUCKET, run_id, GENERAL_DAILY_CAP,
                    lambda svc, pt=page_token: svc.commentThreads().list(
                        part="snippet", videoId=entity_id, maxResults=COMMENTS_PER_PAGE,
                        order="relevance", textFormat="plainText", pageToken=pt,
                    ).execute())
                if resp is None:
                    print(f"[fetch_comments] General quota exhausted on all keys, stopping pagination "
                          f"for {entity_id} at {len(comments)} comments collected so far.")
                    break

                # One commit per page (up to COMMENTS_PER_PAGE=100)
                # instead of one per comment -- see Collection.batch_write()
                # in sqlite_store.py. Combined with update_one()'s indexed
                # _id lookup (the real fix -- see
                # scripts/diagnose_detect_language_latency.py), this is
                # what was silently stalling for hours during Chikmagalur
                # run 2's comment-write tail.
                comments_coll = self.db["si_comments"]
                ceiling_hit = False
                with comments_coll.batch_write():
                    for item in resp.get("items", []):
                        c = item["snippet"]["topLevelComment"]["snippet"]
                        comment_id = item["id"]
                        doc = {
                            "_id": f"youtube:{comment_id}",
                            "platform": "youtube",
                            "platform_id": entity_id,
                            "comment_id": comment_id,
                            "author_hash": _hash_author(c.get("authorDisplayName", "")),
                            "text_original": c.get("textOriginal", c.get("textDisplay", "")),
                            "text_display": c.get("textDisplay", ""),
                            "published_at": c.get("publishedAt"),
                            "like_count": c.get("likeCount", 0),
                            "is_reply": False,
                            "parent_comment_id": None,
                            "lang_detected": None,  # filled by language_id analysis stage
                            "run_id": run_id,
                            "created_at": _now(),
                        }
                        comments_coll.update_one(
                            {"_id": doc["_id"]}, {"$setOnInsert": doc}, upsert=True,
                        )
                        comments.append(doc)

                        # totalReplyCount is on the THREAD's own snippet
                        # (item["snippet"]), not the topLevelComment's
                        # nested snippet used above.
                        total_reply_count = item["snippet"].get("totalReplyCount", 0)
                        if total_reply_count > 0:
                            for reply_doc in self._fetch_replies_for_thread(
                                comment_id, entity_id, run_id, len(comments)
                            ):
                                comments_coll.update_one(
                                    {"_id": reply_doc["_id"]}, {"$setOnInsert": reply_doc}, upsert=True,
                                )
                                comments.append(reply_doc)

                        # Checked after each THREAD (top-level comment +
                        # all of ITS replies), not just once per page --
                        # a single reply-heavy thread could otherwise
                        # paginate past the ceiling unbounded within one
                        # top-level page, since _fetch_replies_for_thread
                        # has its own inner pagination loop.
                        if len(comments) >= COMMENTS_SAFETY_CEILING_PER_VIDEO:
                            print(f"[fetch_comments] {entity_id} hit the {COMMENTS_SAFETY_CEILING_PER_VIDEO}-comment "
                                  f"safety ceiling ({len(comments)} collected) -- stopping early. This video may "
                                  "have more comments than were collected.")
                            ceiling_hit = True
                            break

                if ceiling_hit:
                    break

                page_token = resp.get("nextPageToken")
                if not page_token:
                    break

        except HttpError as e:
            # A real quota-exhaustion 403 is already absorbed by
            # _call_with_key_rotation (which rotates keys internally and
            # only re-raises non-quota errors) -- must NOT be mistaken
            # for a comments-disabled 403 here (both are status 403),
            # which would incorrectly and permanently mark this entity's
            # comments as disabled when the truth is just "not checked
            # yet". Only genuine non-quota errors reach this point.
            reason = str(e)
            if "commentsDisabled" in reason or e.resp.status == 403:
                self.db["si_entities"].update_one(
                    {"_id": f"youtube:{entity_id}"},
                    {"$set": {"platform_ext.comments_disabled": True, "updated_at": _now()}},
                )
                print(f"[fetch_comments] {entity_id}: comments disabled")
            else:
                print(f"[fetch_comments] error for {entity_id}: {e}")

        return comments


def _hash_author(name: str) -> str:
    import hashlib
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
