"""
Unit tests for fetch_comments()'s pagination -- the 100-comment hard
cap was removed in favor of following nextPageToken until the API is
exhausted, gated by the same general-bucket quota pattern used
elsewhere in this collector, plus a safety ceiling to protect against a
genuinely pathological video. No real API calls or Mongo connections --
same mocking pattern as test_youtube_quota_deadflag.py.
"""

from unittest.mock import MagicMock, patch

import pytest

from social_intel.collectors.youtube import YouTubeCollector, YouTubeKeyPool


@pytest.fixture(autouse=True)
def _no_real_quota_db():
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


def _fake_thread_item(comment_id: str, total_reply_count: int = 0) -> dict:
    return {
        "id": comment_id,
        "snippet": {
            "topLevelComment": {
                "snippet": {
                    "authorDisplayName": "someone", "textOriginal": "hello",
                    "textDisplay": "hello", "publishedAt": "2024-01-01T00:00:00Z", "likeCount": 0,
                }
            },
            "totalReplyCount": total_reply_count,
        },
    }


def _fake_reply_item(reply_id: str) -> dict:
    return {
        "id": reply_id,
        "snippet": {
            "authorDisplayName": "replier", "textOriginal": "reply text", "textDisplay": "reply text",
            "publishedAt": "2024-01-02T00:00:00Z", "likeCount": 0,
        },
    }


def test_fetch_comments_paginates_via_next_page_token():
    collector = make_collector()
    page1 = {"items": [_fake_thread_item(f"c{i}") for i in range(100)], "nextPageToken": "TOKEN2"}
    page2 = {"items": [_fake_thread_item(f"c{100 + i}") for i in range(30)]}  # no nextPageToken -> exhausted
    collector.youtube.commentThreads.return_value.list.return_value.execute.side_effect = [page1, page2]

    result = collector.fetch_comments("video1", "test_run")

    assert len(result) == 130
    assert collector.youtube.commentThreads.return_value.list.call_count == 2
    calls = collector.youtube.commentThreads.return_value.list.call_args_list
    assert calls[0].kwargs.get("pageToken") is None
    assert calls[1].kwargs["pageToken"] == "TOKEN2"


def test_fetch_comments_stores_all_comment_ids_across_pages():
    collector = make_collector()
    page1 = {"items": [_fake_thread_item(f"c{i}") for i in range(100)], "nextPageToken": "TOKEN2"}
    page2 = {"items": [_fake_thread_item(f"c{100 + i}") for i in range(5)]}
    collector.youtube.commentThreads.return_value.list.return_value.execute.side_effect = [page1, page2]

    result = collector.fetch_comments("video1", "test_run")

    ids = {c["comment_id"] for c in result}
    assert ids == {f"c{i}" for i in range(105)}


def test_fetch_comments_stops_at_safety_ceiling():
    collector = make_collector()
    call_state = {"n": 0}

    def make_page(*args, **kwargs):
        n = call_state["n"]
        call_state["n"] += 1
        start = n * 100
        return {"items": [_fake_thread_item(f"c{start + i}") for i in range(100)], "nextPageToken": f"TOK{n + 1}"}

    collector.youtube.commentThreads.return_value.list.return_value.execute.side_effect = make_page

    with patch("social_intel.collectors.youtube.COMMENTS_SAFETY_CEILING_PER_VIDEO", 150):
        result = collector.fetch_comments("video1", "test_run")

    # Ceiling checked after each top-level THREAD (not once per page,
    # and not mid-thread) -- these threads have no replies, so it stops
    # exactly at 150 (the 50th item of page 2) rather than finishing
    # page 2's other 50 items or pulling a 3rd page.
    assert len(result) == 150
    assert collector.youtube.commentThreads.return_value.list.call_count == 2


def test_fetch_comments_stops_gracefully_when_quota_exhausted_mid_pagination():
    collector = make_collector()
    page1_items = [_fake_thread_item(f"c{i}") for i in range(100)]
    page1 = {"items": page1_items, "nextPageToken": "TOKEN2"}
    collector._call_with_key_rotation = MagicMock(side_effect=[page1, None])

    result = collector.fetch_comments("video1", "test_run")

    assert len(result) == 100
    assert collector._call_with_key_rotation.call_count == 2


# ---------------------------------------------------------------------
# Reply capture -- previously nonexistent (part="snippet" only, replies
# never requested or stored). Now: for every top-level thread with
# totalReplyCount > 0, walk comments.list(parentId=...) and store each
# reply as its own si_comments doc with is_reply=True and
# parent_comment_id set to the owning thread's ID.
# ---------------------------------------------------------------------

def test_fetch_comments_fetches_replies_for_threads_with_replies():
    collector = make_collector()
    thread_page = {"items": [_fake_thread_item("top1", total_reply_count=2)]}
    reply_page = {"items": [_fake_reply_item("r1"), _fake_reply_item("r2")]}
    collector.youtube.commentThreads.return_value.list.return_value.execute.side_effect = [thread_page]
    collector.youtube.comments.return_value.list.return_value.execute.side_effect = [reply_page]

    result = collector.fetch_comments("video1", "test_run")

    by_id = {c["comment_id"]: c for c in result}
    assert set(by_id) == {"top1", "r1", "r2"}
    assert by_id["top1"]["is_reply"] is False
    assert by_id["top1"]["parent_comment_id"] is None
    assert by_id["r1"]["is_reply"] is True
    assert by_id["r1"]["parent_comment_id"] == "top1"
    assert by_id["r2"]["is_reply"] is True
    assert by_id["r2"]["parent_comment_id"] == "top1"
    # confirms comments.list was called scoped to the owning thread
    collector.youtube.comments.return_value.list.assert_called_once()
    assert collector.youtube.comments.return_value.list.call_args.kwargs["parentId"] == "top1"


def test_fetch_comments_skips_reply_fetch_when_no_replies():
    collector = make_collector()
    thread_page = {"items": [_fake_thread_item("top1", total_reply_count=0)]}
    collector.youtube.commentThreads.return_value.list.return_value.execute.side_effect = [thread_page]

    result = collector.fetch_comments("video1", "test_run")

    assert len(result) == 1
    collector.youtube.comments.assert_not_called()


def test_fetch_comments_paginates_replies_within_a_single_thread():
    collector = make_collector()
    thread_page = {"items": [_fake_thread_item("top1", total_reply_count=150)]}
    reply_page1 = {"items": [_fake_reply_item(f"r{i}") for i in range(100)], "nextPageToken": "RTOK2"}
    reply_page2 = {"items": [_fake_reply_item(f"r{100 + i}") for i in range(50)]}
    collector.youtube.commentThreads.return_value.list.return_value.execute.side_effect = [thread_page]
    collector.youtube.comments.return_value.list.return_value.execute.side_effect = [reply_page1, reply_page2]

    result = collector.fetch_comments("video1", "test_run")

    replies = [c for c in result if c["is_reply"]]
    assert len(replies) == 150
    assert collector.youtube.comments.return_value.list.call_count == 2
    calls = collector.youtube.comments.return_value.list.call_args_list
    assert calls[0].kwargs.get("pageToken") is None
    assert calls[1].kwargs["pageToken"] == "RTOK2"


def test_fetch_comments_reply_fetch_stops_gracefully_on_quota_exhaustion():
    collector = make_collector()
    thread_page = {"items": [_fake_thread_item("top1", total_reply_count=150)]}
    reply_page1 = {"items": [_fake_reply_item(f"r{i}") for i in range(100)], "nextPageToken": "RTOK2"}
    # First call (thread page) and second call (reply page 1) succeed;
    # the third call (reply page 2) returns None, simulating quota
    # exhaustion mid-reply-walk.
    call_log = {"n": 0}

    def fake_call(*args, **kwargs):
        call_log["n"] += 1
        if call_log["n"] == 1:
            return thread_page
        if call_log["n"] == 2:
            return reply_page1
        return None

    collector._call_with_key_rotation = MagicMock(side_effect=fake_call)

    result = collector.fetch_comments("video1", "test_run")

    top_level = [c for c in result if not c["is_reply"]]
    replies = [c for c in result if c["is_reply"]]
    assert len(top_level) == 1
    assert len(replies) == 100  # only the first reply page made it through
    assert collector._call_with_key_rotation.call_count == 3
