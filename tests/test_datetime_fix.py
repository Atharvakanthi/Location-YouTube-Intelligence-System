"""
Unit tests for the naive/aware datetime bug: Mongo strips tzinfo on
read even for values written as UTC-aware, so should_discover()'s
age_days = (_now() - channel["updated_at"]).days crashed with
TypeError: can't subtract offset-naive and offset-aware datetimes.

Covers both the pure fix (as_aware_utc()) and should_discover() itself
against a mocked db.find_one() returning a naive datetime -- exactly
what real pymongo reads look like -- so no live Mongo connection is
needed.
"""

from datetime import datetime, timedelta, timezone

from social_intel.db import as_aware_utc
from social_intel.collectors.youtube import YouTubeCollector


# ---------------------------------------------------------------------
# as_aware_utc() itself
# ---------------------------------------------------------------------

def test_as_aware_utc_adds_tzinfo_to_naive_datetime():
    naive = datetime(2026, 8, 1, 12, 0, 0)
    assert naive.tzinfo is None

    result = as_aware_utc(naive)

    assert result.tzinfo is not None
    assert result.tzinfo == timezone.utc
    # Same wall-clock value, just tagged as UTC -- not shifted.
    assert result.replace(tzinfo=None) == naive


def test_as_aware_utc_leaves_already_aware_datetime_unchanged():
    aware = datetime(2026, 8, 1, 12, 0, 0, tzinfo=timezone.utc)

    result = as_aware_utc(aware)

    assert result == aware
    assert result.tzinfo == timezone.utc


def test_as_aware_utc_does_not_crash_when_subtracted_from_now():
    naive = datetime.now(timezone.utc).replace(tzinfo=None)  # simulates a Mongo read
    now = datetime.now(timezone.utc)

    # This is the exact expression that used to raise TypeError.
    age = (now - as_aware_utc(naive)).total_seconds()

    assert age >= 0


# ---------------------------------------------------------------------
# should_discover() end-to-end, with a mocked db returning a naive
# datetime (what real pymongo actually hands back)
# ---------------------------------------------------------------------

class _FakeCollection:
    def __init__(self, doc):
        self._doc = doc

    def find_one(self, *args, **kwargs):
        return self._doc


class _FakeDB:
    def __init__(self, channel_doc):
        self._channel_doc = channel_doc

    def __getitem__(self, name):
        assert name == "si_channels"
        return _FakeCollection(self._channel_doc)


def _make_collector_with_fake_db(channel_doc):
    # Bypass __init__ (which requires YOUTUBE_API_KEY and a real API
    # client) -- should_discover() only touches self.db.
    collector = YouTubeCollector.__new__(YouTubeCollector)
    collector.db = _FakeDB(channel_doc)
    return collector


def test_should_discover_does_not_raise_with_naive_updated_at_stale_channel():
    stale_naive_updated_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=45)
    channel_doc = {"updated_at": stale_naive_updated_at}
    collector = _make_collector_with_fake_db(channel_doc)

    result = collector.should_discover("sakleshpur", staleness_days=30)

    assert result is True  # 45 days old > 30-day staleness threshold


def test_should_discover_does_not_raise_with_naive_updated_at_fresh_channel():
    fresh_naive_updated_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    channel_doc = {"updated_at": fresh_naive_updated_at}
    collector = _make_collector_with_fake_db(channel_doc)

    result = collector.should_discover("sakleshpur", staleness_days=30)

    assert result is False  # 1 hour old, well under the 30-day threshold


def test_should_discover_returns_true_when_no_channel_exists():
    collector = _make_collector_with_fake_db(None)

    assert collector.should_discover("sakleshpur", staleness_days=30) is True


if __name__ == "__main__":
    import sys
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
