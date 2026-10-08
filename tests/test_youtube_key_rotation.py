from unittest.mock import patch

from social_intel import quota
from social_intel.collectors.youtube import YouTubeKeyPool


def test_can_use_keys_usage_by_account_index_when_given():
    with patch.object(quota, "get_today_usage", return_value={"youtube__search__0": 99, "youtube__search__1": 0}):
        allowed_key0, _ = quota.can_use("youtube", "search", planned_units=5, daily_cap=100, account_index=0)
        allowed_key1, _ = quota.can_use("youtube", "search", planned_units=5, daily_cap=100, account_index=1)
    assert allowed_key0 is False   # 99 + 5 > 100
    assert allowed_key1 is True    # 0 + 5 <= 100, separate quota


def test_can_use_without_account_index_unchanged_shared_bucket():
    with patch.object(quota, "get_today_usage", return_value={"youtube__videos": 10}):
        allowed, _ = quota.can_use("youtube", "videos", planned_units=5, daily_cap=100)
    assert allowed is True


def test_general_bucket_rotates_to_second_key_when_first_exhausted():
    pool = YouTubeKeyPool(["k1", "k2", "k3"])
    assert pool.current("general")[0] == 0
    pool.mark_dead(0, "general")
    assert pool.current("general")[0] == 1
    pool.mark_dead(1, "general")
    assert pool.current("general")[0] == 2
    pool.mark_dead(2, "general")
    assert pool.current("general") is None


def test_search_and_general_buckets_are_independent_per_key():
    pool = YouTubeKeyPool(["k1"])
    pool.mark_dead(0, "search")
    assert pool.current("search") is None
    assert pool.current("general")[0] == 0


if __name__ == "__main__":
    import pytest
    import sys
    sys.exit(pytest.main([__file__, "-v"]))
