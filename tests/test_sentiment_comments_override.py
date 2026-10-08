"""
Unit test for run_sentiment_pass()'s optional `comments` override --
mirrors categorize.py's run_categorize_pass(..., entities=...) pattern.
Synthetic/mocked only, no live calls.
"""

from unittest.mock import MagicMock, patch

from social_intel.analysis.sentiment import run_sentiment_pass


def make_fake_db():
    db = MagicMock()
    db.__getitem__.return_value.find.return_value = []
    db.__getitem__.return_value.update_one.return_value = None
    return db


def test_defaults_to_this_runs_comments_when_none_passed():
    db = make_fake_db()
    db.__getitem__.return_value.find.return_value = [
        {"_id": "c1", "comment_id": "c1", "text_original": "hi", "run_id": "run1"},
    ]
    with patch("social_intel.analysis.sentiment.get_db", return_value=db), \
         patch("social_intel.analysis.sentiment.next_live_tier", return_value=None):
        run_sentiment_pass("run1")
    db.__getitem__.return_value.find.assert_called_with({"run_id": "run1"})


def test_explicit_comments_override_skips_the_run_id_query():
    db = make_fake_db()
    explicit_comments = [
        {"_id": "c1", "comment_id": "c1", "text_original": "hi", "run_id": "old_run"},
        {"_id": "c2", "comment_id": "c2", "text_original": "bye", "run_id": "older_run"},
    ]
    with patch("social_intel.analysis.sentiment.get_db", return_value=db), \
         patch("social_intel.analysis.sentiment.next_live_tier", return_value=None):
        result = run_sentiment_pass("rescoring_run", comments=explicit_comments)
    db.__getitem__.return_value.find.assert_not_called()
    assert result["written"] == 2
