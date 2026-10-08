"""
Unit tests for YouTubeCollector.recheck_relevance() (PART A.2). No real
API/DB calls -- key_pool and db are mocked directly.
"""

from unittest.mock import MagicMock, patch

from social_intel.collectors.youtube import YouTubeCollector, YouTubeKeyPool


def make_collector():
    collector = YouTubeCollector.__new__(YouTubeCollector)
    pool = YouTubeKeyPool.__new__(YouTubeKeyPool)
    pool.services = [MagicMock()]
    pool._dead = [{"search": False, "general": False}]
    collector.key_pool = pool
    collector.youtube = pool.services[0]
    collector.db = MagicMock()
    return collector


CHANNEL_REF = {
    "_id": "youtube:c1", "uploads_playlist_id": "UUxyz",
    "location_tags": ["sakleshpur"], "channel_title": "Test Channel",
}


def test_skips_videos_already_in_si_entities():
    collector = make_collector()
    with patch.object(collector, "_iter_playlist_video_ids", return_value=iter(["v1"])):
        collector.db.__getitem__.return_value.find_one.return_value = {"_id": "youtube:v1"}  # already have it
        recovered = collector.recheck_relevance(CHANNEL_REF, "run1", ["Manjarabad Fort"])
    assert recovered == []
    collector.youtube.videos.assert_not_called()


def test_recovers_video_matching_expanded_vocabulary():
    collector = make_collector()
    collector.youtube.videos.return_value.list.return_value.execute.return_value = {
        "items": [{
            "id": "v2",
            "snippet": {
                "title": "Manjarabad Fort Trek", "description": "A trek near a hill station",
                "publishedAt": "2026-01-01T00:00:00Z", "categoryId": "19", "tags": [],
            },
            "contentDetails": {"duration": "PT10M"},
        }],
    }
    with patch.object(collector, "_iter_playlist_video_ids", return_value=iter(["v2"])), \
         patch("social_intel.collectors.youtube.HttpError", Exception):
        collector.db.__getitem__.return_value.find_one.return_value = None  # not yet written
        recovered = collector.recheck_relevance(CHANNEL_REF, "run1", ["Manjarabad Fort"])
    assert len(recovered) == 1
    assert recovered[0]["platform_id"] == "v2"
    collector.db.__getitem__.return_value.update_one.assert_called_once()


def test_still_filters_video_not_matching_expanded_vocabulary():
    collector = make_collector()
    collector.youtube.videos.return_value.list.return_value.execute.return_value = {
        "items": [{
            "id": "v3",
            "snippet": {
                "title": "Unrelated video", "description": "nothing relevant here",
                "publishedAt": "2026-01-01T00:00:00Z", "categoryId": "19", "tags": [],
            },
            "contentDetails": {"duration": "PT5M"},
        }],
    }
    with patch.object(collector, "_iter_playlist_video_ids", return_value=iter(["v3"])):
        collector.db.__getitem__.return_value.find_one.return_value = None
        recovered = collector.recheck_relevance(CHANNEL_REF, "run1", ["Manjarabad Fort"])
    assert recovered == []


def test_never_touches_channel_frontier_or_backfill_state():
    # Deliberately drives a real recovery (video found, matches vocabulary,
    # gets upserted) rather than an empty walk -- with nothing recovered,
    # update_one would never be called at all and the assertions below
    # would pass vacuously without exercising the code path they're meant
    # to guard.
    collector = make_collector()
    collector.youtube.videos.return_value.list.return_value.execute.return_value = {
        "items": [{
            "id": "v4",
            "snippet": {
                "title": "Manjarabad Fort views", "description": "scenic fort visit",
                "publishedAt": "2026-01-01T00:00:00Z", "categoryId": "19", "tags": [],
            },
            "contentDetails": {"duration": "PT10M"},
        }],
    }
    with patch.object(collector, "_iter_playlist_video_ids", return_value=iter(["v4"])), \
         patch("social_intel.collectors.youtube.HttpError", Exception):
        collector.db.__getitem__.return_value.find_one.return_value = None
        recovered = collector.recheck_relevance(CHANNEL_REF, "run1", ["Manjarabad Fort"])

    # Sanity check that this test actually exercised the update_one path
    # (otherwise the loop below would be an empty, vacuously-true no-op).
    update_calls = collector.db.__getitem__.return_value.update_one.call_args_list
    assert len(recovered) == 1
    assert len(update_calls) >= 1
    for call in update_calls:
        set_fields = call.args[1].get("$set", {}) if len(call.args) > 1 else {}
        assert "last_enumerated_entity_id" not in set_fields
        assert "backfill_cursor_id" not in set_fields
        assert "history_complete" not in set_fields

    # si_channels is where frontier/backfill state lives -- recheck_relevance
    # must never even open that collection, let alone write to it.
    accessed_collections = {c.args[0] for c in collector.db.__getitem__.call_args_list if c.args}
    assert "si_channels" not in accessed_collections
