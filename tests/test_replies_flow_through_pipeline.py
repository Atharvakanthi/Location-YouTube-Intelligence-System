"""
Confirms replies (is_reply=True, now actually captured -- see
fetch_comments()'s reply-capture addition) flow through the SAME
downstream pipeline stages as top-level comments, rather than silently
being excluded as an unprocessed category. Both language_id_pass and
sentiment_pass scope their queries by run_id only -- no is_reply filter
anywhere -- so a reply written under the current run's run_id is
indistinguishable from a top-level comment to either stage. Verified
here rather than just asserted from reading the source.
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from social_intel.sqlite_store import Database
from social_intel.analysis.language_id import run_language_id_pass
from social_intel.analysis.sentiment import run_sentiment_pass


def _seed_reply_and_top_level(db, run_id):
    db["si_comments"].insert_one({
        "_id": "youtube:top1", "platform": "youtube", "platform_id": "v1", "comment_id": "top1",
        "author_hash": "h1", "text_original": "This place is beautiful", "text_display": "This place is beautiful",
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc), "like_count": 0,
        "is_reply": False, "parent_comment_id": None, "lang_detected": None,
        "run_id": run_id, "created_at": datetime.now(timezone.utc),
    })
    db["si_comments"].insert_one({
        "_id": "youtube:reply1", "platform": "youtube", "platform_id": "v1", "comment_id": "reply1",
        "author_hash": "h2", "text_original": "I agree completely", "text_display": "I agree completely",
        "published_at": datetime(2024, 1, 2, tzinfo=timezone.utc), "like_count": 0,
        "is_reply": True, "parent_comment_id": "top1", "lang_detected": None,
        "run_id": run_id, "created_at": datetime.now(timezone.utc),
    })


def test_language_id_pass_detects_language_for_replies_same_as_top_level():
    db = Database(":memory:")
    run_id = "test_run"
    _seed_reply_and_top_level(db, run_id)

    with patch("social_intel.analysis.language_id.get_db", return_value=db):
        run_language_id_pass(run_id)

    top = db["si_comments"].find_one({"_id": "youtube:top1"})
    reply = db["si_comments"].find_one({"_id": "youtube:reply1"})
    assert top["lang_detected"] is not None
    assert reply["lang_detected"] is not None  # not skipped for being a reply


def test_sentiment_pass_includes_replies_in_its_run_id_scoped_batch():
    db = MagicMock()
    db.__getitem__.return_value.find.return_value = [
        {"_id": "youtube:top1", "comment_id": "top1", "text_original": "hi", "run_id": "run1", "is_reply": False},
        {"_id": "youtube:reply1", "comment_id": "reply1", "text_original": "bye", "run_id": "run1", "is_reply": True},
    ]
    with patch("social_intel.analysis.sentiment.get_db", return_value=db), \
         patch("social_intel.analysis.sentiment.next_live_tier", return_value=None):
        result = run_sentiment_pass("run1")

    # No is_reply filter in the query itself -- both rows came back from
    # the single run_id-scoped find(), and both were counted.
    db.__getitem__.return_value.find.assert_called_with({"run_id": "run1"})
    assert result["written"] == 2
