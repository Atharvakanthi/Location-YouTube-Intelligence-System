"""
Unit tests for the YouTube quota-exhaustion dead-flag mechanism:
once a real quotaExceeded (403) response is seen, YouTubeCollector
must stop making further general/search-bucket calls for the rest of
this run rather than repeating the same failure against every
remaining channel/video. No real API calls or Mongo connections --
the collector's self.youtube client is mocked directly.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from googleapiclient.errors import HttpError

from social_intel.collectors.youtube import YouTubeCollector, YouTubeKeyPool, is_quota_exceeded_error


@pytest.fixture(autouse=True)
def _no_real_quota_db():
    """quota.can_use()/record_usage() hit a real Mongo connection via
    get_db() -- not what these tests are about. Always allow, and make
    record_usage a no-op, so the tests exercise only the dead-flag
    logic under test, not social_intel.quota's own DB dependency."""
    with patch("social_intel.collectors.youtube.quota.can_use", return_value=(True, "")), \
         patch("social_intel.collectors.youtube.quota.record_usage", return_value=None):
        yield


def make_http_error(status: int, reason: str = "quotaExceeded", message: str = "quota exceeded") -> HttpError:
    class _FakeResp:
        def __init__(self, status):
            self.status = status
            self.reason = "Forbidden" if status == 403 else "Error"

    content = json.dumps({
        "error": {
            "message": message,
            "errors": [{"message": message, "domain": "youtube.quota", "reason": reason}],
        }
    }).encode("utf-8")
    return HttpError(_FakeResp(status), content, uri="https://youtube.googleapis.com/fake")


def make_collector():
    # Bypass __init__ (real API key / real API client / real DB) --
    # tests only exercise the dead-flag logic and mocked call sites.
    # Single-key pool: collector.youtube is a compatibility alias for
    # the pool's only mocked service, so existing call-site assertions
    # ("collector.youtube.search.assert_not_called()") keep working.
    collector = YouTubeCollector.__new__(YouTubeCollector)
    pool = YouTubeKeyPool.__new__(YouTubeKeyPool)
    pool.services = [MagicMock()]
    pool._dead = [{"search": False, "general": False}]
    collector.key_pool = pool
    collector.youtube = pool.services[0]
    collector.db = MagicMock()
    return collector


def is_general_dead(collector) -> bool:
    return collector.key_pool._dead[0]["general"]


def is_search_dead(collector) -> bool:
    return collector.key_pool._dead[0]["search"]


# ---------------------------------------------------------------------
# is_quota_exceeded_error() itself
# ---------------------------------------------------------------------

def test_is_quota_exceeded_error_detects_real_quota_exceeded_403():
    e = make_http_error(403, reason="quotaExceeded")
    assert is_quota_exceeded_error(e) is True


def test_is_quota_exceeded_error_false_for_other_403():
    e = make_http_error(403, reason="commentsDisabled", message="comments disabled")
    assert is_quota_exceeded_error(e) is False


def test_is_quota_exceeded_error_false_for_non_403():
    e = make_http_error(500, reason="quotaExceeded")  # implausible combo, but tests status gating
    assert is_quota_exceeded_error(e) is False


# ---------------------------------------------------------------------
# fetch_comments(): dead-flag set on real quotaExceeded, NOT confused
# with the pre-existing "comments disabled" 403 handling
# ---------------------------------------------------------------------

def test_fetch_comments_sets_dead_flag_on_quota_exceeded_and_does_not_mark_comments_disabled():
    collector = make_collector()
    collector.youtube.commentThreads.return_value.list.return_value.execute.side_effect = \
        make_http_error(403, reason="quotaExceeded")

    result = collector.fetch_comments("some_video_id", "test_run")

    assert result == []
    assert collector.key_pool._dead[0]["general"] is True
    # Must NOT have incorrectly marked the entity's comments as disabled.
    collector.db["si_entities"].update_one.assert_not_called()


def test_fetch_comments_still_marks_comments_disabled_for_genuine_comments_disabled_403():
    collector = make_collector()
    collector.youtube.commentThreads.return_value.list.return_value.execute.side_effect = \
        make_http_error(403, reason="commentsDisabled", message="commentsDisabled")

    result = collector.fetch_comments("some_video_id", "test_run")

    assert result == []
    assert collector.key_pool._dead[0]["general"] is False
    collector.db["si_entities"].update_one.assert_called_once()


def test_fetch_comments_short_circuits_once_dead_flag_already_set():
    collector = make_collector()
    collector.key_pool._dead[0]["general"] = True

    result = collector.fetch_comments("some_video_id", "test_run")

    assert result == []
    # The real client must never have been touched.
    collector.youtube.commentThreads.assert_not_called()


# ---------------------------------------------------------------------
# snapshot_stats(): dead-flag set mid-loop stops subsequent batches
# ---------------------------------------------------------------------

def test_snapshot_stats_stops_after_quota_exceeded_mid_loop():
    collector = make_collector()
    collector.youtube.videos.return_value.list.return_value.execute.side_effect = \
        make_http_error(403, reason="quotaExceeded")

    entity_ids = [f"v{i}" for i in range(120)]  # 3 batches of 50/50/20
    result = collector.snapshot_stats(entity_ids, "test_run")

    assert result == []
    assert collector.key_pool._dead[0]["general"] is True
    # Only the first batch should have actually attempted a call --
    # the flag must stop it before a second/third batch is attempted.
    assert collector.youtube.videos.return_value.list.call_count == 1


def test_snapshot_stats_short_circuits_when_already_dead():
    collector = make_collector()
    collector.key_pool._dead[0]["general"] = True

    result = collector.snapshot_stats(["v1", "v2"], "test_run")

    assert result == []
    collector.youtube.videos.assert_not_called()


# ---------------------------------------------------------------------
# enumerate_entities(): entry check short-circuits once dead
# ---------------------------------------------------------------------

def test_enumerate_entities_short_circuits_when_general_bucket_already_dead():
    collector = make_collector()
    collector.key_pool._dead[0]["general"] = True
    channel_ref = {
        "_id": "youtube:UCabc",
        "uploads_playlist_id": "UUabc",
        "channel_title": "Some Channel",
        "history_complete": False,
        "backfill_cursor_id": None,
        "last_enumerated_entity_id": None,
    }

    result = collector.enumerate_entities(channel_ref, "test_run")

    assert result == []
    collector.youtube.playlistItems.assert_not_called()
    collector.youtube.videos.assert_not_called()


def test_enumerate_entities_sets_dead_flag_on_quota_exceeded_during_walk():
    collector = make_collector()
    collector.youtube.playlistItems.return_value.list.return_value.execute.side_effect = \
        make_http_error(403, reason="quotaExceeded")
    channel_ref = {
        "_id": "youtube:UCabc",
        "uploads_playlist_id": "UUabc",
        "channel_title": "Some Channel",
        "history_complete": False,
        "backfill_cursor_id": None,
        "last_enumerated_entity_id": None,
    }

    result = collector.enumerate_entities(channel_ref, "test_run")

    assert result == []
    assert collector.key_pool._dead[0]["general"] is True
    # Should not have advanced to the metadata-fetch phase at all.
    collector.youtube.videos.assert_not_called()


# ---------------------------------------------------------------------
# discover(): search bucket dead-flag stops both the page loop and the
# query loop; general bucket dead-flag stops the channel-resolve loop
# ---------------------------------------------------------------------

def test_discover_sets_search_dead_flag_and_stops_remaining_queries():
    collector = make_collector()
    collector.youtube.search.return_value.list.return_value.execute.side_effect = \
        make_http_error(403, reason="quotaExceeded")

    collector.discover("sakleshpur", "test_run", queries=["query one", "query two", "query three"])

    assert collector.key_pool._dead[0]["search"] is True
    # Only the first query should have actually attempted a search call.
    assert collector.youtube.search.return_value.list.call_count == 1


def test_discover_short_circuits_channel_resolve_when_general_bucket_already_dead():
    collector = make_collector()
    collector.key_pool._dead[0]["general"] = True
    # Search succeeds and finds a channel, but the resolve phase (general
    # bucket) must not even attempt channels.list once already dead.
    collector.youtube.search.return_value.list.return_value.execute.return_value = {
        "items": [{"snippet": {"channelId": "UCxyz", "channelTitle": "Some Channel"}}],
    }

    collector.discover("sakleshpur", "test_run", queries=["query"])

    collector.youtube.channels.assert_not_called()


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-v"]))
