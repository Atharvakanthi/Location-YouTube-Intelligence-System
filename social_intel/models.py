"""
social_intel — Pydantic V2 schema models
====================================================
Mirrors social_intelligence_schema_design.md exactly. This file is the
source of truth for collection shapes; the design doc is the rationale.

Database: local SQLite store
"""

from datetime import datetime
from typing import Literal
from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Shared sub-documents
# ---------------------------------------------------------------------------

class DiscoveryEvent(BaseModel):
    run_id: str
    method: Literal["search", "manual", "referral", "web_search"]
    query: str | None = None
    location: str | None = None
    discovered_at: datetime


class DataQuality(BaseModel):
    thin: bool
    reasons: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# si_channels
# ---------------------------------------------------------------------------

class SiChannel(BaseModel):
    id: str = Field(alias="_id")                 # "{platform}:{channel_id}"
    platform: Literal["youtube"]
    platform_channel_id: str
    channel_title: str
    uploads_playlist_id: str | None = None          # YouTube-specific
    platform_ref: dict = Field(default_factory=dict)  # platform-specific pointer (e.g. a future platform's channel handle)
    location_tags: list[str] = Field(default_factory=list)
    discovered_by: list[DiscoveryEvent] = Field(default_factory=list)
    last_enumerated_at: datetime | None = None
    # FRONTIER pointer: the newest video ID seen as of the last run --
    # NOT a "fully walked up to here" marker. Used to detect new uploads
    # since the last run regardless of whether historical backfill is
    # complete. See history_complete/backfill_cursor_id for backfill state.
    last_enumerated_entity_id: str | None = None      # renamed from *_video_id — generic across platforms
    history_complete: bool = False               # True once the FULL upload history has been walked at least once
    backfill_cursor_id: str | None = None        # where an in-progress historical backfill last stopped (depth cap), else None
    tracking_status: Literal["active", "paused", "retired"] = "active"
    retired_at: datetime | None = None
    videos_checked_lifetime: int = 0        # cumulative across all runs -- see compute_budget_update()
    relevant_videos_written: int = 0        # cumulative
    yield_ratio: float | None = None        # relevant_videos_written / videos_checked_lifetime
    budget_tier: Literal["full", "reduced", "skip"] = "full"
    notable_pattern: str | None = None      # free text, human-readable context (e.g. seasonal yield)
    subscriber_count: int | None = None           # None if never backfilled OR hidden -- see subscriber_count_hidden
    subscriber_count_hidden: bool = False          # True if the channel owner hides this (statistics.hiddenSubscriberCount)
    channel_total_view_count: int | None = None    # channel's FULL lifetime total, not just what we've collected
    channel_total_video_count: int | None = None   # ditto -- useful for "we have N of ~M videos" framing
    created_at: datetime
    updated_at: datetime

    model_config = {"populate_by_name": True}


# ---------------------------------------------------------------------------
# si_entities
# ---------------------------------------------------------------------------

class YouTubeEntityExt(BaseModel):
    duration_iso8601: str
    category_id: str
    tags: list[str] = Field(default_factory=list)
    comments_disabled: bool | None = None          # null = not yet checked
    duration_seconds: int | None = None            # parsed from duration_iso8601 -- see social_intel/analysis/duration.py; null until backfilled
    is_short: bool | None = None                   # duration-only Shorts proxy (<=183s) -- null until backfilled, see duration.py for the caveat


# platform_ext is intentionally a plain dict, not a discriminated union —
# each collector constructs it via .model_dump() on its own *Ext model
# (above) for validation at write time, but the stored shape stays
# flexible so a new platform wouldn't require a schema migration here.
PLATFORM_EXT_MODELS = {
    "youtube": YouTubeEntityExt,
}


class SiEntity(BaseModel):
    id: str = Field(alias="_id")                  # "{platform}:{entity_id}"
    platform: Literal["youtube"]
    platform_id: str
    channel_id: str                                 # FK -> si_channels._id
    title: str
    description: str
    published_at: datetime
    location_tags: list[str] = Field(default_factory=list)
    discovered_by: list[DiscoveryEvent] = Field(default_factory=list)
    platform_ext: dict = Field(default_factory=dict)   # validated via PLATFORM_EXT_MODELS[platform] at write time
    data_quality: DataQuality
    retired_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"populate_by_name": True}


# ---------------------------------------------------------------------------
# si_stat_snapshots — native time-series collection
# ---------------------------------------------------------------------------

class DislikesEstimate(BaseModel):
    value: int
    source: Literal["return_youtube_dislike"]
    confidence: Literal["low"] = "low"              # never anything but low


class SiStatSnapshot(BaseModel):
    platform_id: str                                 # metaField
    scraped_at: datetime                              # timeField
    run_id: str
    view_count: int
    like_count: int | None = None                     # null if hidden by uploader
    comment_count: int
    dislikes_estimate: DislikesEstimate | None = None   # never in the trusted stats path


# ---------------------------------------------------------------------------
# si_comments
# ---------------------------------------------------------------------------

class SiComment(BaseModel):
    id: str = Field(alias="_id")                    # "{platform}:{comment_id}"
    platform: Literal["youtube"]
    platform_id: str                                  # FK -> si_entities.platform_id
    comment_id: str
    author_hash: str                                   # hashed, never raw
    text_original: str
    text_display: str
    published_at: datetime
    like_count: int
    is_reply: bool
    parent_comment_id: str | None = None
    lang_detected: str | None = None                    # populated at analysis time
    run_id: str
    created_at: datetime

    model_config = {"populate_by_name": True}


# ---------------------------------------------------------------------------
# si_analysis
# ---------------------------------------------------------------------------

class SentimentResult(BaseModel):
    label: Literal["positive", "negative", "neutral", "mixed"]
    confidence: float                                    # 0-1
    method: Literal["llm_direct", "finetuned_classifier"]  # second value reserved for Stage 2


class SiAnalysis(BaseModel):
    id: str = Field(alias="_id")                       # target_id, scoped by analysis_target
    analysis_target: Literal["comment", "entity"]
    target_id: str
    sentiment: SentimentResult | None = None
    themes: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    category: str | None = None                           # one of config/locations.yaml's `categories`, or "off_topic"
    category_confirmed: bool = False                       # True only if Groq+Gemini agree it's relevant
    model_version: str                                    # e.g. "llm-direct-v1-groq-llama3.3-70b"
    analyzed_at: datetime
    run_id: str
    thin_flag: bool
    thin_reasons: list[str] = Field(default_factory=list)

    model_config = {"populate_by_name": True}


# ---------------------------------------------------------------------------
# si_runs — pipeline execution ledger (quota governance + LangGraph resumability)
# ---------------------------------------------------------------------------

class SiRun(BaseModel):
    id: str = Field(alias="_id")                        # run_id, e.g. "si_sakleshpur_youtube_20260807T151700Z"
    location: str
    platform: Literal["youtube"]
    started_at: datetime
    completed_at: datetime | None = None
    status: Literal["running", "completed", "failed", "partial"] = "running"
    stages_completed: list[str] = Field(default_factory=list)
    quota_used: dict[str, int] = Field(default_factory=dict)   # keyed "{platform}__{bucket}", e.g. "youtube__search"
    quota_cost_usd: float = 0.0                          # non-zero only for paid platforms (X)
    failure_reason: str | None = None

    model_config = {"populate_by_name": True}
