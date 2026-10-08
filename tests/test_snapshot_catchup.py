"""
Confirms snapshot_node (and the routing gate in front of it) catch up
previously-known entities that never got a stats snapshot -- e.g. one
enumerated by a run that crashed before reaching snapshot_stats -- not
just state["new_entities"] discovered THIS run. Found and fixed
alongside the Chikmagalur write-latency investigation: without the
routing fix, a location with zero new videos this run (fully caught
up) would short-circuit straight to package_output and never reach
snapshot_node at all, no matter how large its snapshot backlog was.
"""

from unittest.mock import MagicMock, patch

from social_intel.pipeline.graph import snapshot_node, route_after_enumerate


def _make_fake_db(entities, snapshotted_ids, off_topic_ids=()):
    """A minimal stand-in for get_db() that dispatches find() by
    collection name the way the real Mongo-shim db does, just enough
    for _find_unsnapshotted_platform_ids()'s three queries."""
    entities_coll = MagicMock()
    entities_coll.find.return_value = entities

    snapshots_coll = MagicMock()
    snapshots_coll.find.return_value = [{"platform_id": pid} for pid in snapshotted_ids]

    analysis_coll = MagicMock()
    analysis_coll.find.return_value = [
        {"target_id": pid, "category": "off_topic", "analysis_target": "entity"}
        for pid in off_topic_ids
    ]

    known = {
        "si_entities": entities_coll,
        "si_stat_snapshots": snapshots_coll,
        "si_analysis": analysis_coll,
    }

    def getitem(name):
        # si_runs (via _mark_stage_complete) isn't relevant to this
        # catch-up logic -- a plain MagicMock is enough to swallow its
        # update_one() call.
        return known.get(name, MagicMock())

    fake_db = MagicMock()
    fake_db.__getitem__.side_effect = getitem
    return fake_db


def test_route_after_enumerate_proceeds_to_snapshot_stats_for_backlog_even_with_no_new_videos():
    state = {"platform": "youtube", "location": "sakleshpur", "entity_platform_ids": []}
    fake_db = _make_fake_db(
        entities=[{"platform_id": "vid_old", "location_tags": ["sakleshpur"]}],
        snapshotted_ids=[],
    )
    with patch("social_intel.pipeline.graph.get_db", return_value=fake_db):
        result = route_after_enumerate(state)
    assert result == "snapshot_stats"


def test_route_after_enumerate_still_skips_to_package_output_when_truly_nothing_to_do():
    state = {"platform": "youtube", "location": "sakleshpur", "entity_platform_ids": []}
    fake_db = _make_fake_db(
        entities=[{"platform_id": "vid_old", "location_tags": ["sakleshpur"]}],
        snapshotted_ids=["vid_old"],  # already snapshotted -- no backlog
    )
    with patch("social_intel.pipeline.graph.get_db", return_value=fake_db):
        result = route_after_enumerate(state)
    assert result == "package_output"


def test_snapshot_node_picks_up_previously_known_unsnapshotted_entity_without_being_new():
    state = {
        "platform": "youtube", "location": "sakleshpur", "run_id": "run2",
        "entity_platform_ids": [],  # nothing new this run
    }
    fake_db = _make_fake_db(
        entities=[{"platform_id": "vid_old", "location_tags": ["sakleshpur"]}],
        snapshotted_ids=[],  # vid_old has never been snapshotted
    )
    fake_collector = MagicMock()
    with patch("social_intel.pipeline.graph.get_db", return_value=fake_db), \
         patch("social_intel.pipeline.graph.build_collector", return_value=fake_collector):
        snapshot_node(state)
    fake_collector.snapshot_stats.assert_called_once_with(["vid_old"], "run2")


def test_snapshot_node_excludes_confirmed_off_topic_entities_from_catchup():
    state = {
        "platform": "youtube", "location": "sakleshpur", "run_id": "run2",
        "entity_platform_ids": [],
    }
    fake_db = _make_fake_db(
        entities=[{"platform_id": "vid_offtopic", "location_tags": ["sakleshpur"]}],
        snapshotted_ids=[],
        off_topic_ids=["vid_offtopic"],
    )
    fake_collector = MagicMock()
    with patch("social_intel.pipeline.graph.get_db", return_value=fake_db), \
         patch("social_intel.pipeline.graph.build_collector", return_value=fake_collector):
        snapshot_node(state)
    fake_collector.snapshot_stats.assert_not_called()


def test_snapshot_node_merges_new_and_catchup_ids_without_duplicates():
    state = {
        "platform": "youtube", "location": "sakleshpur", "run_id": "run2",
        "entity_platform_ids": ["vid_new"],
    }
    fake_db = _make_fake_db(
        entities=[
            {"platform_id": "vid_new", "location_tags": ["sakleshpur"]},
            {"platform_id": "vid_old", "location_tags": ["sakleshpur"]},
        ],
        snapshotted_ids=[],  # neither has been snapshotted yet
    )
    fake_collector = MagicMock()
    with patch("social_intel.pipeline.graph.get_db", return_value=fake_db), \
         patch("social_intel.pipeline.graph.build_collector", return_value=fake_collector):
        snapshot_node(state)
    called_ids = fake_collector.snapshot_stats.call_args[0][0]
    assert sorted(called_ids) == ["vid_new", "vid_old"]
    assert len(called_ids) == len(set(called_ids))  # no duplicates
