"""
Unit tests for the three-tier per-channel budget system (full/reduced/
skip), replacing the old binary "enumerate or don't" decision.

compute_budget_update() is a pure function (mirrors compute_walk_plan()'s
role/testing approach in test_enumerate_walk.py) -- rolls this run's
checked/relevant counts into a channel's lifetime totals and re-derives
yield_ratio/budget_tier from those totals, no API/DB access needed.

The remaining tests exercise the two integration points a pure function
can't cover: enumerate_entities() actually respecting the per-tier cap
and persisting cumulative (not overwritten) totals, and discover_node()
actually excluding skip-tier channels from the channels it loads.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from googleapiclient.errors import HttpError

from social_intel.collectors.youtube import (
    YouTubeCollector,
    YouTubeKeyPool,
    compute_budget_update,
    BUDGET_TIER_CAPS,
    BUDGET_MIN_SAMPLE,
)


@pytest.fixture(autouse=True)
def _no_real_quota_db():
    """quota.can_use()/record_usage() hit a real Mongo connection via
    get_db() -- not what these tests are about."""
    with patch("social_intel.collectors.youtube.quota.can_use", return_value=(True, "")), \
         patch("social_intel.collectors.youtube.quota.record_usage", return_value=None):
        yield


class _FakeDB:
    """Bare MagicMock() would make db["si_channels"] and db["si_entities"]
    alias to the same mock (MagicMock's __getitem__ return_value doesn't
    vary by argument), which would conflate channel-persist calls with
    entity-write calls in call_args_list. This gives each collection name
    its own stable mock instead."""
    def __init__(self):
        self._collections = {}

    def __getitem__(self, name):
        if name not in self._collections:
            self._collections[name] = MagicMock()
        return self._collections[name]


def make_collector():
    collector = YouTubeCollector.__new__(YouTubeCollector)
    pool = YouTubeKeyPool.__new__(YouTubeKeyPool)
    pool.services = [MagicMock()]
    pool._dead = [{"search": False, "general": False}]
    collector.key_pool = pool
    collector.youtube = pool.services[0]
    collector.db = _FakeDB()
    return collector


def video_item(vid, title, channel_id="UCabc", published_at="2026-01-01T00:00:00Z"):
    return {
        "id": vid,
        "snippet": {
            "title": title,
            "description": "",
            "publishedAt": published_at,
            "channelId": channel_id,
            "categoryId": "22",
            "tags": [],
        },
        "contentDetails": {"duration": "PT1M"},
        "statistics": {},
    }


# ---------------------------------------------------------------------
# compute_budget_update() -- pure function, synthetic ints only
# ---------------------------------------------------------------------

def test_high_yield_after_min_sample_stays_full():
    update = compute_budget_update(prior_checked=0, prior_relevant=0,
                                    checked_this_run=300, relevant_this_run=10)  # 3.33%

    assert update.videos_checked_lifetime == 300
    assert update.relevant_videos_written == 10
    assert update.yield_ratio == pytest.approx(10 / 300)
    assert update.budget_tier == "full"


def test_low_but_nonzero_yield_after_min_sample_becomes_reduced():
    update = compute_budget_update(prior_checked=0, prior_relevant=0,
                                    checked_this_run=300, relevant_this_run=5)  # 1.67%

    assert update.yield_ratio == pytest.approx(5 / 300)
    assert update.budget_tier == "reduced"


def test_zero_yield_after_min_sample_becomes_skip():
    update = compute_budget_update(prior_checked=0, prior_relevant=0,
                                    checked_this_run=300, relevant_this_run=0)

    assert update.yield_ratio == 0.0
    assert update.budget_tier == "skip"


def test_small_sample_stays_full_regardless_of_yield():
    # 0% yield but well under BUDGET_MIN_SAMPLE -- not enough data to judge.
    zero_yield_small_sample = compute_budget_update(0, 0, 250, 0)
    assert zero_yield_small_sample.videos_checked_lifetime < BUDGET_MIN_SAMPLE
    assert zero_yield_small_sample.budget_tier == "full"

    # High yield but also under the threshold -- still "full", for the
    # right reason (sample size), not because the yield happens to be high.
    high_yield_small_sample = compute_budget_update(0, 0, 100, 50)
    assert high_yield_small_sample.budget_tier == "full"


def test_tier_caps_are_the_specified_deterministic_values():
    assert BUDGET_TIER_CAPS == {"full": 300, "reduced": 40, "skip": 0}


def test_yield_ratio_boundary_exactly_3_percent_is_full_not_reduced():
    # >= 0.03 -> full, per spec (boundary inclusive on the "full" side).
    update = compute_budget_update(0, 0, 300, 9)  # exactly 3.0%
    assert update.yield_ratio == pytest.approx(0.03)
    assert update.budget_tier == "full"


# ---------------------------------------------------------------------
# enumerate_entities(): reduced tier caps the per-run walk at 40, not 300
# ---------------------------------------------------------------------

def test_enumerate_entities_respects_reduced_tier_cap_of_40():
    collector = make_collector()
    channel_ref = {
        "_id": "youtube:UCabc",
        "uploads_playlist_id": "UUabc",
        "channel_title": "Some Channel",
        "history_complete": False,
        "backfill_cursor_id": None,
        "last_enumerated_entity_id": None,
        "budget_tier": "reduced",
        "videos_checked_lifetime": 300,
        "relevant_videos_written": 5,
    }
    # 50 videos in the playlist -- more than the 40 cap, fewer than the 300 full cap.
    items = [{"contentDetails": {"videoId": f"v{i}"}} for i in range(50)]
    collector.youtube.playlistItems.return_value.list.return_value.execute.return_value = {"items": items}
    collector.youtube.videos.return_value.list.return_value.execute.return_value = {"items": []}

    collector.enumerate_entities(channel_ref, "test_run")

    called_ids = collector.youtube.videos.return_value.list.call_args.kwargs["id"]
    assert len(called_ids.split(",")) == 40


# ---------------------------------------------------------------------
# discover_node(): skip-tier channels excluded from the channel-load query
# ---------------------------------------------------------------------

def test_discover_node_excludes_skip_tier_channels_from_query():
    from social_intel.pipeline.graph import discover_node

    fake_collector = MagicMock()
    fake_collector.should_discover.return_value = False
    fake_find_result = MagicMock()
    fake_find_result.__iter__ = lambda self: iter([])
    fake_db = MagicMock()
    fake_db.__getitem__.return_value.find.return_value = fake_find_result

    with patch("social_intel.pipeline.graph.build_collector", return_value=fake_collector), \
         patch("social_intel.pipeline.graph.get_db", return_value=fake_db):
        discover_node({"run_id": "r1", "platform": "youtube", "location": "sakleshpur"})

    filter_arg = fake_db.__getitem__.return_value.find.call_args[0][0]
    assert filter_arg.get("budget_tier") == {"$ne": "skip"}


# ---------------------------------------------------------------------
# Cumulative counting: two separate enumerate_entities() calls on the
# same channel SUM into lifetime totals rather than overwriting them.
# ---------------------------------------------------------------------

def test_two_enumerate_calls_sum_lifetime_totals_not_overwrite():
    collector = make_collector()

    channel_ref = {
        "_id": "youtube:UCabc",
        "uploads_playlist_id": "UUabc",
        "channel_title": "Some Channel",
        "history_complete": False,
        "backfill_cursor_id": None,
        "last_enumerated_entity_id": None,
        "budget_tier": "full",
        "videos_checked_lifetime": 0,
        "relevant_videos_written": 0,
    }

    # --- Run 1: fresh channel, 2 videos ["b", "a"] newest-first. "a" is
    # relevant, "b" is not. checked_this_run=2, relevant_this_run=1.
    collector.youtube.playlistItems.return_value.list.return_value.execute.side_effect = [
        {"items": [{"contentDetails": {"videoId": "b"}}, {"contentDetails": {"videoId": "a"}}]},
        {"items": [
            {"contentDetails": {"videoId": "c"}},
            {"contentDetails": {"videoId": "b"}},
            {"contentDetails": {"videoId": "a"}},
        ]},
    ]
    collector.youtube.videos.return_value.list.return_value.execute.side_effect = [
        {"items": [video_item("b", "unrelated video"), video_item("a", "something keyword something")]},
        {"items": [video_item("c", "another keyword video")]},
    ]

    result1 = collector.enumerate_entities(channel_ref, "run_1", relevance_terms=["keyword"])
    assert len(result1) == 1  # only "a" matched

    # First $set call to si_channels should reflect run 1's totals.
    first_set = collector.db["si_channels"].update_one.call_args_list[0].args[1]["$set"]
    assert first_set["videos_checked_lifetime"] == 2
    assert first_set["relevant_videos_written"] == 1

    # --- Run 2: simulates the pipeline re-reading the channel doc after
    # run 1 persisted it -- history_complete now True, frontier is "b",
    # lifetime totals carried forward. One new video "c" appears.
    channel_ref_after_run1 = {
        **channel_ref,
        "history_complete": True,
        "last_enumerated_entity_id": "b",
        "backfill_cursor_id": None,
        "videos_checked_lifetime": first_set["videos_checked_lifetime"],
        "relevant_videos_written": first_set["relevant_videos_written"],
    }

    result2 = collector.enumerate_entities(channel_ref_after_run1, "run_2", relevance_terms=["keyword"])
    assert len(result2) == 1  # "c" matched

    second_set = collector.db["si_channels"].update_one.call_args_list[1].args[1]["$set"]
    # 2+1=3 checked, 1+1=2 relevant -- proves summation, not overwrite
    # (an overwrite bug would show 1 checked / 1 relevant here instead).
    assert second_set["videos_checked_lifetime"] == 3
    assert second_set["relevant_videos_written"] == 2


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-v"]))
