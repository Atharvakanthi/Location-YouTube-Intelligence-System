"""
Unit tests for PART B's pre-registration triage:
YouTubeCollector._sample_relevance_check() and its effect on the
budget_tier a newly-discovered channel gets registered at.
"""

from unittest.mock import MagicMock, patch

import pytest

from social_intel.collectors.youtube import YouTubeCollector, YouTubeKeyPool


@pytest.fixture(autouse=True)
def _no_real_quota_db():
    """quota.can_use()/record_usage() hit a real Mongo connection via
    get_db() -- not what these tests are about. Always allow, and make
    record_usage a no-op, so the tests exercise only the pre-registration
    triage logic under test, not social_intel.quota's own DB dependency.
    Same pattern as tests/test_youtube_quota_deadflag.py."""
    with patch("social_intel.collectors.youtube.quota.can_use", return_value=(True, "")), \
         patch("social_intel.collectors.youtube.quota.record_usage", return_value=None):
        yield


def make_collector():
    collector = YouTubeCollector.__new__(YouTubeCollector)
    pool = YouTubeKeyPool.__new__(YouTubeKeyPool)
    pool.services = [MagicMock()]
    pool._dead = [{"search": False, "general": False}]
    collector.key_pool = pool
    collector.youtube = pool.services[0]
    collector.db = MagicMock()
    return collector


def _playlist_items_response(titles_and_descriptions):
    return {
        "items": [
            {"snippet": {"title": t, "description": d}} for t, d in titles_and_descriptions
        ],
    }


def test_zero_hit_sample_returns_false():
    collector = make_collector()
    collector.youtube.playlistItems.return_value.list.return_value.execute.return_value = (
        _playlist_items_response([("Random vlog", "nothing relevant"), ("Another video", "still nothing")])
    )
    result = collector._sample_relevance_check("UUxyz", "run1", ["Sakleshpur", "Manjarabad Fort"])
    assert result is False


def test_at_least_one_hit_returns_true():
    collector = make_collector()
    collector.youtube.playlistItems.return_value.list.return_value.execute.return_value = (
        _playlist_items_response([("Random vlog", "nothing relevant"), ("Manjarabad Fort Trek", "a hill fort")])
    )
    result = collector._sample_relevance_check("UUxyz", "run1", ["Sakleshpur", "Manjarabad Fort"])
    assert result is True


def test_empty_relevance_terms_fails_open():
    collector = make_collector()
    result = collector._sample_relevance_check("UUxyz", "run1", [])
    assert result is True
    collector.youtube.playlistItems.assert_not_called()


def test_api_error_fails_open():
    from googleapiclient.errors import HttpError
    collector = make_collector()
    with patch.object(collector, "_call_with_key_rotation", side_effect=HttpError(MagicMock(status=500), b"")):
        result = collector._sample_relevance_check("UUxyz", "run1", ["Sakleshpur"])
    assert result is True


def test_quota_exhausted_fails_open():
    collector = make_collector()
    with patch.object(collector, "_call_with_key_rotation", return_value=None):
        result = collector._sample_relevance_check("UUxyz", "run1", ["Sakleshpur"])
    assert result is True


# ---------------------------------------------------------------------
# End-to-end through discover(): zero-hit sample -> "reduced" tier,
# at-least-one-hit sample -> "full" tier. budget_tier must land inside
# $setOnInsert so it only ever applies on first insert (not retroactive
# to already-tracked channels).
#
# NOTE on call shape: the real discover() invokes
#   self.db["si_channels"].update_one({"_id": doc["_id"]}, {...}, upsert=True)
# i.e. the filter and update documents are POSITIONAL args, not
# keyword args -- there is no `update=` kwarg. The task brief guessed a
# `kwargs["update"]` shape; that guess doesn't match the actual code, so
# these assertions instead read `call_args.args[1]`, per the brief's own
# documented fallback for this case.
# ---------------------------------------------------------------------

def test_discover_registers_zero_hit_channel_as_reduced():
    collector = make_collector()
    collector.youtube.search.return_value.list.return_value.execute.return_value = {
        "items": [{"snippet": {"channelId": "c1", "channelTitle": "Dead Weight Channel"}}],
        "nextPageToken": None,
    }
    collector.youtube.channels.return_value.list.return_value.execute.return_value = {
        "items": [{"id": "c1", "contentDetails": {"relatedPlaylists": {"uploads": "UUc1"}}}],
    }
    with patch.object(collector, "_sample_relevance_check", return_value=False):
        collector.discover("sakleshpur", "run1", queries=["Sakleshpur"], relevance_terms=["Sakleshpur"])
    args, kwargs = collector.db.__getitem__.return_value.update_one.call_args
    assert kwargs.get("upsert") is True
    assert args[1]["$setOnInsert"]["budget_tier"] == "reduced"


def test_discover_registers_hit_channel_as_full():
    collector = make_collector()
    collector.youtube.search.return_value.list.return_value.execute.return_value = {
        "items": [{"snippet": {"channelId": "c2", "channelTitle": "Relevant Channel"}}],
        "nextPageToken": None,
    }
    collector.youtube.channels.return_value.list.return_value.execute.return_value = {
        "items": [{"id": "c2", "contentDetails": {"relatedPlaylists": {"uploads": "UUc2"}}}],
    }
    with patch.object(collector, "_sample_relevance_check", return_value=True):
        collector.discover("sakleshpur", "run1", queries=["Sakleshpur"], relevance_terms=["Sakleshpur"])
    args, kwargs = collector.db.__getitem__.return_value.update_one.call_args
    assert kwargs.get("upsert") is True
    assert args[1]["$setOnInsert"]["budget_tier"] == "full"
