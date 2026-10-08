"""
Confirms PART A's relevance_terms vocabulary reaches enumerate_node's
filter without ever reaching discover_node's search queries -- the whole
point of keeping it a separate YAML key/state field.

PART B (Task 3) additionally has discover_node pass a merged
discovery_queries + relevance_terms list through to collector.discover()
as a distinct `relevance_terms=` kwarg, so the new pre-registration
sample-check has vocabulary to test uploads against -- but discover()'s
own search.list calls still use ONLY the `queries=` list, never
relevance_terms. That invariant is what this test asserts on.
"""

from unittest.mock import MagicMock, patch

from social_intel.pipeline.graph import discover_node, enumerate_node


def test_discover_node_never_sees_relevance_terms_as_queries():
    state = {
        "platform": "youtube",
        "run_id": "run1",
        "location": "sakleshpur",
        "discovery_queries": ["Sakleshpur"],
        "relevance_terms": ["Manjarabad Fort"],
    }
    fake_collector = MagicMock()
    fake_collector.should_discover.return_value = True
    with patch("social_intel.pipeline.graph.build_collector", return_value=fake_collector), \
         patch("social_intel.pipeline.graph.get_db") as mock_get_db:
        mock_get_db.return_value.__getitem__.return_value.find.return_value = []
        discover_node(state)
    fake_collector.discover.assert_called_once_with(
        "sakleshpur", "run1",
        queries=["Sakleshpur"],
        relevance_terms=["Sakleshpur", "Manjarabad Fort"],
    )


def test_enumerate_node_merges_discovery_queries_and_relevance_terms():
    state = {
        "platform": "youtube",
        "run_id": "run1",
        "discovery_queries": ["Sakleshpur"],
        "relevance_terms": ["Manjarabad Fort"],
        "channels": [{"_id": "youtube:c1"}],
    }
    fake_collector = MagicMock()
    fake_collector.enumerate_entities.return_value = []
    with patch("social_intel.pipeline.graph.build_collector", return_value=fake_collector), \
         patch("social_intel.pipeline.graph.get_db") as mock_get_db:
        mock_get_db.return_value.__getitem__.return_value.update_one.return_value = None
        enumerate_node(state)
    _, kwargs = fake_collector.enumerate_entities.call_args
    assert kwargs["relevance_terms"] == ["Sakleshpur", "Manjarabad Fort"]


def test_enumerate_node_handles_missing_relevance_terms_key():
    """Backward compat -- other locations/platforms without a
    relevance_terms block must not crash."""
    state = {
        "platform": "youtube", "run_id": "run1",
        "discovery_queries": ["X"], "channels": [{"_id": "youtube:c1"}],
    }
    fake_collector = MagicMock()
    fake_collector.enumerate_entities.return_value = []
    with patch("social_intel.pipeline.graph.build_collector", return_value=fake_collector), \
         patch("social_intel.pipeline.graph.get_db") as mock_get_db:
        mock_get_db.return_value.__getitem__.return_value.update_one.return_value = None
        enumerate_node(state)
    _, kwargs = fake_collector.enumerate_entities.call_args
    assert kwargs["relevance_terms"] == ["X"]
