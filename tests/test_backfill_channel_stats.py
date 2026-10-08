"""
Unit tests for backfill_channel_stats.py's key rotation fix -- this
script used to build a single raw googleapiclient service pinned to
YOUTUBE_API_KEYS[0], never rotating or checking quota (see commit
5348887 "docs: flag backfill_channel_stats.py's single-API-key quota
bug" for the original diagnosis: with key 0 exhausted, nearly every
batch failed and was logged identically to a genuinely deleted
channel). Now routes through YouTubeCollector's key_pool/
_call_with_key_rotation, same as the main pipeline collector.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from googleapiclient.errors import HttpError

from social_intel.sqlite_store import Database
from social_intel.collectors.youtube import YouTubeCollector, YouTubeKeyPool
from scripts.backfill_channel_stats import backfill_channel_stats


@pytest.fixture(autouse=True)
def _no_real_quota_db():
    with patch("social_intel.collectors.youtube.quota.can_use", return_value=(True, "")), \
         patch("social_intel.collectors.youtube.quota.record_usage", return_value=None):
        yield


def make_http_error(status: int, reason: str = "quotaExceeded", message: str = "quota exceeded") -> HttpError:
    class _FakeResp:
        def __init__(self, status):
            self.status = status
            self.reason = "Forbidden" if status == 403 else "Error"

    content = json.dumps({
        "error": {"message": message, "errors": [{"message": message, "domain": "youtube.quota", "reason": reason}]}
    }).encode("utf-8")
    return HttpError(_FakeResp(status), content, uri="https://youtube.googleapis.com/fake")


def make_collector_with_keys(n: int):
    collector = YouTubeCollector.__new__(YouTubeCollector)
    pool = YouTubeKeyPool.__new__(YouTubeKeyPool)
    pool.services = [MagicMock() for _ in range(n)]
    pool._dead = [{"search": False, "general": False} for _ in range(n)]
    collector.key_pool = pool
    collector.db = MagicMock()
    return collector, pool


def _seed_active_channel(db, cid):
    db["si_channels"].insert_one({
        "_id": f"youtube:{cid}", "platform": "youtube", "platform_channel_id": cid,
        "tracking_status": "active",
    })


def test_backfill_rotates_to_next_key_when_first_is_quota_exhausted():
    collector, pool = make_collector_with_keys(2)
    pool.services[0].channels.return_value.list.return_value.execute.side_effect = make_http_error(403, "quotaExceeded")
    pool.services[1].channels.return_value.list.return_value.execute.return_value = {
        "items": [{"id": "UCabc", "statistics": {
            "subscriberCount": "100", "viewCount": "1000", "videoCount": "10",
        }}],
    }

    db = Database(":memory:")
    _seed_active_channel(db, "UCabc")

    result = backfill_channel_stats(db, collector, "test_run")

    assert result["real_count"] == 1
    ch = db["si_channels"].find_one({"_id": "youtube:UCabc"})
    assert ch["subscriber_count"] == 100
    assert ch["channel_total_video_count"] == 10
    # Confirms rotation actually happened -- key0 was tried, hit real
    # quota exhaustion, got marked dead, and key1 picked up the call.
    assert pool._dead[0]["general"] is True
    pool.services[0].channels.return_value.list.assert_called_once()
    pool.services[1].channels.return_value.list.assert_called_once()


def test_backfill_stops_gracefully_when_all_keys_exhausted():
    collector, pool = make_collector_with_keys(1)
    pool.services[0].channels.return_value.list.return_value.execute.side_effect = make_http_error(403, "quotaExceeded")

    db = Database(":memory:")
    _seed_active_channel(db, "UCabc")

    result = backfill_channel_stats(db, collector, "test_run")

    assert result["real_count"] == 0
    assert result["unresolved"] == 1
    ch = db["si_channels"].find_one({"_id": "youtube:UCabc"})
    assert ch.get("subscriber_count") is None  # left untouched, not corrupted


def test_backfill_populates_hidden_subscriber_count_correctly():
    collector, pool = make_collector_with_keys(1)
    pool.services[0].channels.return_value.list.return_value.execute.return_value = {
        "items": [{"id": "UCabc", "statistics": {
            "hiddenSubscriberCount": True, "viewCount": "500", "videoCount": "5",
        }}],
    }

    db = Database(":memory:")
    _seed_active_channel(db, "UCabc")

    result = backfill_channel_stats(db, collector, "test_run")

    assert result["hidden_count"] == 1
    ch = db["si_channels"].find_one({"_id": "youtube:UCabc"})
    assert ch["subscriber_count"] is None
    assert ch["subscriber_count_hidden"] is True
