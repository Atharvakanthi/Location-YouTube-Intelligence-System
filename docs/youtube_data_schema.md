# YouTube Data Schema

Reference for the YouTube data in the `social_intel` store. Field types, fill rates and counts below were
measured from the live database on **2026-10-05**, not copied from the design docs. Where reality differs from
[`social_intel/models.py`](../social_intel/models.py) (the declared source of truth), it is called out under
[Known quirks](#known-quirks).

## 1. Where it lives

| | |
|---|---|
| File | `data/social_intel.sqlite3` (SQLite, ~640 MB) |
| Override | env var `SOCIAL_INTEL_DB_PATH` |
| Access | `from social_intel.db import get_db; db = get_db()` then `db["si_entities"].find({...})` |
| Storage model | One SQLite table per collection: `_id TEXT PRIMARY KEY, doc TEXT` where `doc` is the full JSON document. The API mimics pymongo (`find`, `find_one`, `update_one`, `count_documents`, `$set/$inc/$addToSet`, `$in/$ne/$gte/$lt`). |
| Datetimes | Encoded in JSON as `{"__dt__": "<ISO-8601 UTC>"}` and returned as timezone-aware `datetime`. |
| Platforms | Rows carry a `platform` field; only `youtube` is populated. |

Six tables: `si_channels`, `si_entities` (videos), `si_stat_snapshots`, `si_comments`, `si_analysis`, `si_runs`.

## 2. Entity relationships

```
si_channels ──1:N──> si_entities (videos) ──1:N──> si_stat_snapshots   (views/likes/comments, 1-2 per video)
 _id                  channel_id -> si_channels._id                      platform_id -> si_entities.platform_id
                           │
                           ├──1:N──> si_comments        platform_id -> si_entities.platform_id
                           └──1:1──> si_analysis        target_id   -> si_entities.platform_id   (analysis_target="entity")
                                      si_comments ──1:1──> si_analysis   target_id -> si_comments.comment_id (analysis_target="comment")

si_runs: pipeline execution ledger. Referenced by run_id from entities.discovered_by[], snapshots, comments, analysis.
```

**Key join gotcha:** `si_entities.channel_id` is the *prefixed* id (`youtube:UC...`) and matches `si_channels._id`.
Every other foreign key (`platform_id`, `target_id`) uses the **bare** video / comment id with no `youtube:` prefix.

## 3. Current volume (all locations combined)

| Table | Rows | Notes |
|---|---|---|
| `si_entities` | 55,579 | videos |
| `si_channels` | 2,956 | |
| `si_stat_snapshots` | 55,665 | 1 per video, plus 90 videos with a second snapshot |
| `si_comments` | 276,618 | 73,966 are replies |
| `si_analysis` | 331,004 | entity-level and comment-level rows mixed |
| `si_runs` | 87 | 72 completed, 12 failed, 3 left in `running` |

Videos per tracked location (a video can carry several tags, see [location tags](#location-tags)):

| Location | Videos |
|---|---|
| coorg | 11,966 |
| pondicherry | 10,978 |
| sakleshpur | 9,884 |
| auroville | 8,901 |
| chikmagalur | 7,987 |
| karjat | 6,962 |

949 videos carry more than one location tag.

## 4. Tables

"Filled" is the share of sampled rows where the field is present and non-empty.

### 4.1 `si_entities` (one row per video)

`_id` = `youtube:{videoId}`. Unique on (`platform`, `platform_id`).

| Field | Type | Filled | Notes |
|---|---|---|---|
| `_id` | str | 100% | `youtube:{videoId}` |
| `platform` | str | 100% | always `youtube` |
| `platform_id` | str | 100% | bare YouTube video id (the join key used elsewhere) |
| `channel_id` | str | 100% | FK to `si_channels._id` (prefixed) |
| `title` | str | 100% | |
| `description` | str | ~76% | empty string when the uploader left it blank |
| `published_at` | **str** | 100% | ISO-8601, e.g. `2025-01-13T05:39:53Z`. See quirks: stored as a string, not a datetime |
| `location_tags` | list[str] | 100% | which tracked locations this video is relevant to |
| `discovered_by` | list[object] | 100% | audit trail: `{run_id, method, query, location, discovered_at}` |
| `platform_ext` | object | 100% | YouTube-specific fields, see below |
| `data_quality` | object | 100% | `{thin: bool, reasons: list[str]}` |
| `retired_at` | datetime / null | 0% | never set so far |
| `created_at`, `updated_at` | datetime | 100% | |

`platform_ext` (YouTube):

| Field | Type | Notes |
|---|---|---|
| `duration_iso8601` | str | e.g. `PT9M22S` |
| `category_id` | str | YouTube's own category id, not the project's category taxonomy |
| `tags` | list[str] | uploader tags |
| `comments_disabled` | bool / null | null = not checked |
| `duration_seconds` | int / null | parsed from the ISO duration, see quirks for coverage |
| `is_short` | bool / null | duration-only Shorts proxy (<= 183 s), see quirks for coverage |

`discovered_by[].method` values seen: `manual` (61,348; this is the normal uploads-playlist enumeration, despite the
name), `backfill_comments_recovered` (5,786), `backfill_categorize_recovered` (4,665),
`backfill_categorize_recovered_reconcile` (810), `web_search` (30).

### 4.2 `si_channels` (one row per channel)

`_id` = `youtube:{channelId}`. Unique on (`platform`, `platform_channel_id`).

| Field | Type | Filled | Notes |
|---|---|---|---|
| `_id` | str | 100% | `youtube:UC...` |
| `platform_channel_id` | str | 100% | bare channel id |
| `channel_title` | str | 100% | |
| `uploads_playlist_id` | str | 100% | used to enumerate a channel's videos |
| `location_tags` | list[str] | 100% | |
| `discovered_by` | list[object] | 100% | same shape as entities |
| `tracking_status` | str | 100% | `active` / `paused` / `retired`; all are `active` |
| `last_enumerated_at` | datetime | 100% | |
| `last_enumerated_entity_id` | str | 100% | frontier pointer: newest video seen last run, **not** a "walked up to here" marker |
| `history_complete` | bool | 100% | true once the full upload history has been walked |
| `backfill_cursor_id` | str / null | 26% | where an in-progress backfill stopped |
| `budget_tier` | str | 93% | `full` (2,074), `reduced` (412), `skip` (255), missing (215) |
| `videos_checked_lifetime` | int | 93% | videos inspected across all runs |
| `relevant_videos_written` | int | 93% | |
| `yield_ratio` | float | 93% | `relevant_videos_written / videos_checked_lifetime`; drives `budget_tier` |
| `subscriber_count` | int / null | **35%** | null if hidden; absent for most channels, see quirks |
| `subscriber_count_hidden` | bool | 35% | |
| `channel_total_video_count` | int | 35% | channel's lifetime total, useful for "we have N of ~M" |
| `channel_total_view_count` | int | 35% | lifetime total |
| `platform_ref` | object | 100% | platform pointer (unused for YouTube beyond the playlist id) |
| `retired_at` | datetime / null | 0% | |
| `created_at`, `updated_at` | datetime | 100% | |

### 4.3 `si_stat_snapshots` (point-in-time stats per video)

`_id` = random 24-char hex (no semantic meaning). Index on `platform_id`.

| Field | Type | Filled | Notes |
|---|---|---|---|
| `platform_id` | str | 100% | bare video id, FK to `si_entities.platform_id` |
| `scraped_at` | datetime | 100% | when the numbers were read |
| `run_id` | str | 100% | |
| `view_count` | int | 100% | |
| `like_count` | int / null | 99% | null when the uploader hides likes |
| `comment_count` | int | 100% | YouTube's own comment total for the video, independent of how many comments were fetched |
| `dislikes_estimate` | object / null | 0% | never populated |

Almost every video has exactly one snapshot (90 of 55,575 have two). **To get "current" stats, take the snapshot with
the latest `scraped_at` per `platform_id`.** The reports do this. Snapshots are current totals, not a time series of
growth: a 2019 video's `view_count` is its lifetime views at collection time.

### 4.4 `si_comments`

`_id` = `youtube:{commentId}`. Unique on `comment_id`. Indexes on `platform_id`, `run_id`.

| Field | Type | Filled | Notes |
|---|---|---|---|
| `comment_id` | str | 100% | bare YouTube comment id |
| `platform_id` | str | 100% | FK to `si_entities.platform_id` |
| `author_hash` | str | 100% | hashed, never the raw author |
| `text_original`, `text_display` | str | ~100% | |
| `published_at` | **str** | 100% | ISO-8601 string, e.g. `2026-02-08T07:25:53Z` |
| `like_count` | int | 100% | |
| `is_reply` | bool | 100% | 73,966 of 276,618 are replies |
| `parent_comment_id` | str / null | replies only | set on replies (verified), null on top-level comments |
| `lang_detected` | str | 100% | ISO code from the language-id pass |
| `run_id`, `created_at` | str / datetime | 100% | |

**Coverage:** comments are only fetched for videos collected by a full pipeline run. Several locations' videos were
added later by the no-comments backfill, so `si_comments` covers only part of the videos. For Auroville the report
found comments for 1,545 of 8,224 videos; for Pondicherry, none. Use `si_stat_snapshots.comment_count` for complete
per-video comment volume.

### 4.5 `si_analysis` (LLM output: categories, themes, sentiment)

One table, two kinds of row, told apart by `analysis_target`.

| `analysis_target` | `_id` | `target_id` points to | What it holds |
|---|---|---|---|
| `entity` | `{videoId}:themes` | `si_entities.platform_id` | `category`, `themes`, `keywords`; `sentiment` is null |
| `comment` | `{commentId}` | `si_comments.comment_id` | `sentiment` object; `category`/`themes` empty |

Indexes on `target_id`, `analysis_target`.

| Field | Type | Notes |
|---|---|---|
| `category` | str / null | one value from the location's category list in `config/locations.yaml`, or `off_topic`. Null when categorization failed |
| `category_confirmed` | bool | true only if two providers agreed it is relevant. |
| `themes`, `keywords` | list[str] | LLM-extracted, entity rows only |
| `sentiment` | object / null | `{label, confidence (0-1), method}`; comment rows only. `method` is `llm_direct` |
| `model_version` | str | provenance string, e.g. `llm-direct-v1-groq-gemini-categorize-nvidia_fallback`; says which provider produced it |
| `thin_flag` | bool | true = result is low-trust; see below |
| `thin_reasons` | list[str] | why it is thin |
| `analyzed_at`, `run_id` | datetime / str | |

The 10 categories (shared by all locations): `homestay_hospitality`, `trekking_outdoor`, `real_estate_land`,
`coffee_estate_agriculture`, `festivals_culture`, `nature_wildlife`, `food_dining`, `news_current_events`,
`general_travel_vlog`, `off_topic`.

`thin_reasons` values on entity rows: `llm_relevance_check_failed` (2,034), `llm_call_failed_or_unparseable` (265),
`category_disagreement` (12). **`llm_relevance_check_failed` is misleading:** the code applies it to every
`off_topic` label by design (a model's "this is off-topic" is trusted but never double-checked). Those rows *do* have a
category; they are not failures. Only `llm_call_failed_or_unparseable` rows lack a category.

`sentiment.label` should be one of `positive`, `negative`, `neutral`, `mixed`. See quirks: not every stored value is.

### 4.6 `si_runs` (pipeline execution ledger)

`_id` = `si_{location}_{platform}_{YYYYMMDDTHHMMSSZ}` (some carry extra labels such as `nocomments`, `recovery`).

| Field | Type | Notes |
|---|---|---|
| `location`, `platform` | str | |
| `started_at`, `completed_at` | datetime / null | |
| `status` | str | `running` / `completed` / `failed` / `partial` |
| `stages_completed` | list[str] | subset of `discover, enumerate, snapshot_stats, fetch_comments, detect_language, sentiment, theme, package_output` |
| `quota_used` | object | keyed `{platform}__{bucket}[__{keyIndex}]`, e.g. `youtube__general__0`, `youtube__search__0`; also `sarvam__account_N` |
| `quota_cost_usd` | float | 0 for YouTube |
| `failure_reason` | str / null | |

YouTube quota buckets: `search` (the scarce, costly bucket used for discovery) and `general` (cheaper reads, used for enumeration, stats and comments). Each
API key has its own bucket, hence the key-index suffix.

## 5. Location tags

`location_tags` is a list on both channels and videos. A video appears once in `si_entities` and carries every
location it was found relevant for, so **the same video counts toward more than one location** (949 videos do).
Always filter with `{"location_tags": "<slug>"}` (list membership), never equality. A channel's tags are not a guarantee that
all its videos are relevant: a channel tagged for a location can have videos that are not.

Per-location *relevance* is set at enumeration time by matching a video's title and description against that
location's `discovery_queries` and `relevance_terms` in `config/locations.yaml`. A location's video count can also rise after its own
run has finished: Auroville grew from 8,224 to 8,901 videos while Pondicherry was being collected.

## 6. Derived metrics used by the reports

| Metric | Definition |
|---|---|
| Views, likes, comments (per video) | latest `si_stat_snapshots` row for that `platform_id` |
| Upload period | `si_entities.published_at` (parsed from the ISO string) |
| Engagement rate % | `(likes + comment_count) / views * 100` |
| Videos "by month/year" | grouped by **publish date**, so a month's views are the current lifetime totals of videos uploaded that month |
| Comments posted (by month) | grouped by `si_comments.published_at`, only for fetched comments |
| New channels (period) | channels whose earliest video in the dataset falls in that period |

## 7. Known quirks

1. **`published_at` is a string** on both `si_entities` and `si_comments` (ISO-8601 with `Z`), although `models.py`
   declares a datetime. Other timestamps (`created_at`, `scraped_at`, `analyzed_at`, ...) are real datetimes. Parse
   with `datetime.fromisoformat(s.replace("Z", "+00:00"))` (see `_parse_dt` in `reports/data_loader.py`).
2. **`duration_seconds` and `is_short` are missing for most videos.** About 41,000 of 55,579 videos have
   `is_short = null`, mainly the newer locations whose duration backfill (`scripts/backfill_duration.py`) has not run.
   Do not compute a Shorts share from these fields without checking coverage first.
3. **Channel subscriber and lifetime totals are only filled for ~35% of channels** (`subscriber_count`,
   `channel_total_video_count`, `channel_total_view_count`). They come from a one-off backfill that has not been
   re-run for newer channels. A null here means "not fetched", not "hidden" (hidden is `subscriber_count_hidden`).
4. **Malformed sentiment labels.** Of 276,618 comment-analysis rows, most are clean, but 4,108 carry
   non-standard labels such as `positive|negative|neutral|mixed` (a model echoing the options), `positive|high`,
   `surprise`, `sad`. 3,818 have a null sentiment. Filter to the four valid labels before aggregating.
5. **`category_confirmed` is effectively always false** at the moment (see 4.5); do not use it as a quality filter.
6. **`thin_flag` on `off_topic` rows is by design**, not a failure (see 4.5).
7. **Backfill completeness gate.** A channel with `budget_tier = full` and `history_complete = false` has not had its
   full upload history walked, so counts for that location can undercount older years. `pipeline/readiness.py`
   checks this and the standard report generator refuses to run until it passes (`--force` overrides, and the
   timeseries report then stamps a PARTIAL DATA notice).
8. **Videos are walked newest-first per channel**, so an incomplete backfill typically misses *older* uploads.
9. **Stale runs.** Three `si_runs` rows are stuck at `running` from processes that were stopped; treat `status` as
   advisory.

## 8. Example queries

Python (pymongo-style):

```python
from social_intel.db import get_db
db = get_db()

# videos for a location
vids = list(db["si_entities"].find({"location_tags": "auroville", "platform": "youtube"}))

# latest snapshot per video
snap = {}
for s in db["si_stat_snapshots"].find({}):
    p = s["platform_id"]
    if p not in snap or s["scraped_at"] > snap[p]["scraped_at"]:
        snap[p] = s

# category of one video
db["si_analysis"].find_one({"_id": "PBxyhX7x20M:themes"})["category"]
```

Raw SQL against the file (documents are JSON, so use `json_extract`):

```sql
-- videos per location tag
SELECT j.value AS location, COUNT(*) AS videos
FROM si_entities e, json_each(json_extract(e.doc, '$.location_tags')) j
GROUP BY j.value ORDER BY videos DESC;

-- top 10 videos by latest views for one location (latest snapshot only)
SELECT json_extract(e.doc, '$.title') AS title,
       json_extract(s.doc, '$.view_count') AS views
FROM si_entities e
JOIN si_stat_snapshots s ON json_extract(s.doc, '$.platform_id') = json_extract(e.doc, '$.platform_id')
WHERE e.doc LIKE '%"auroville"%'
  AND json_extract(s.doc, '$.scraped_at.__dt__') =
      (SELECT MAX(json_extract(s2.doc, '$.scraped_at.__dt__')) FROM si_stat_snapshots s2
       WHERE json_extract(s2.doc, '$.platform_id') = json_extract(e.doc, '$.platform_id'))
ORDER BY views DESC LIMIT 10;
```

Close other processes that are writing before querying the file directly: the pipeline holds it open while it runs.

## 9. Light CSV exports

`scripts/export_video_level_csv.py --location <slug>` writes compact, chat-friendly extracts to
`reports/csv_exports/<slug>/`: `<slug>_videos_full.csv`, `<slug>_videos_light.csv` and `<slug>_top_channels.csv`.
Columns: `video_id, month, title, channel, views, likes, comments, category, themes` (themes are filled only for
land/real-estate and stay/homestay videos). Views, likes and comments are the latest-snapshot totals described above.
