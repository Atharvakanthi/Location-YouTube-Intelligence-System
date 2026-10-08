"""
Abstract collector interface. Every platform (YouTube today) implements
this interface. The LangGraph pipeline and si_* schema stay
platform-agnostic; adding a platform means writing one new module here,
not redesigning the core.
"""

from abc import ABC, abstractmethod
from datetime import datetime


class PlatformCollector(ABC):
    """One implementation per platform. All methods are sync —
    LangGraph nodes in this pipeline are sync-only by design."""

    platform: str  # e.g. "youtube"

    @abstractmethod
    def discover(self, location: str, run_id: str) -> list[dict]:
        """Search-based discovery. Returns candidate channel/account
        references. Should be called SPARINGLY — this is the expensive,
        quota-limited, non-deterministic path. Returns a thin candidate
        list, not a census; callers must treat it as provisional."""
        ...

    @abstractmethod
    def enumerate_entities(self, channel_ref: dict, run_id: str,
                            relevance_terms: list[str] | None = None) -> list[dict]:
        """ID-based enumeration of a known channel/account's content.
        This is the cheap, stable, complete path — the durable spine
        of the collection system. Should support incremental/delta
        enumeration (stop at last-known content ID).

        relevance_terms, when provided, lets the collector filter out
        content that isn't actually about the tracked location before
        writing it — e.g. a channel that matched a search query once
        but is otherwise unrelated. Implementations should still advance
        past filtered-out content for watermark purposes."""
        ...

    @abstractmethod
    def snapshot_stats(self, entity_ids: list[str], run_id: str) -> list[dict]:
        """Refresh stats (views/likes/comments) for known entities.
        Each call produces a new immutable snapshot — never overwrites
        a prior one. This is what makes a real growth time series
        possible instead of just upload-frequency trend."""
        ...

    @abstractmethod
    def should_discover(self, location: str, staleness_days: int = 30) -> bool:
        """Whether discover() should run for this location right now, or
        whether existing tracked channels/accounts are fresh enough to
        skip straight to enumeration. Every collector implements this —
        the exact staleness logic can differ (e.g. X's version treats
        'discovered' as binary since search queries don't go stale),
        but the method must exist so the pipeline can call it uniformly."""
        ...

    @abstractmethod
    def fetch_comments(self, entity_id: str, run_id: str) -> list[dict]:
        """Fetch comments for one entity. Must distinguish
        'comments disabled' (a known, expected state) from an actual
        fetch failure (an error worth logging)."""
        ...
