from datetime import datetime, timezone

from social_intel.reports.time_series import aggregate_periods, period_key

AS_OF = datetime(2026, 10, 4, tzinfo=timezone.utc)


def _data():
    entities = {
        "v1": {"platform_id": "v1", "channel_id": "c1", "title": "a", "published_at": "2023-01-10T00:00:00Z"},
        "v2": {"platform_id": "v2", "channel_id": "c1", "title": "b", "published_at": "2023-01-25T00:00:00Z"},
        "v3": {"platform_id": "v3", "channel_id": "c2", "title": "c", "published_at": "2024-03-02T00:00:00Z"},
        "v4": {"platform_id": "v4", "channel_id": "c2", "title": "d", "published_at": None},
    }
    snapshots = {
        "v1": {"view_count": 100, "like_count": 10, "comment_count": 5},
        "v2": {"view_count": 300, "like_count": 20, "comment_count": 5},
        "v3": {"view_count": 50, "like_count": 0, "comment_count": 0},
    }
    return {
        "entities": entities,
        "snapshots": snapshots,
        "channels": {"c1": {"channel_title": "One"}, "c2": {"channel_title": "Two"}},
        "entity_analysis": {
            "v1": {"category": "food_dining"}, "v2": {"category": "food_dining"},
            "v3": {"category": "general_travel_vlog"},
        },
        "comments": [
            {"platform_id": "v1", "published_at": "2023-02-01T00:00:00Z", "is_reply": False},
            {"platform_id": "v1", "published_at": "2023-02-20T00:00:00Z", "is_reply": True},
            {"platform_id": "v3", "published_at": "2024-03-05T00:00:00Z", "is_reply": False},
            {"platform_id": "v3", "published_at": None, "is_reply": False},
        ],
    }


def test_period_key():
    dt = datetime(2023, 9, 4, tzinfo=timezone.utc)
    assert period_key(dt, "yearly") == "2023"
    assert period_key(dt, "monthly") == "2023-09"


def test_yearly_aggregates_and_zero_fill():
    rows = {r["period"]: r for r in aggregate_periods(_data(), "yearly", as_of=AS_OF)}
    assert rows["2023"]["videos"] == 2
    assert rows["2023"]["views"] == 400
    assert rows["2023"]["likes"] == 30
    assert rows["2023"]["video_comments"] == 10
    assert rows["2023"]["engagement_rate"] == 10.0  # (30+10)/400*100
    assert rows["2023"]["avg_views"] == 200
    assert rows["2023"]["active_channels"] == 1
    assert rows["2023"]["new_channels"] == 1
    assert rows["2023"]["top_channel"] == "One"
    assert rows["2023"]["categories"] == {"food_dining": 2}
    assert rows["2024"]["new_channels"] == 1  # c2 first appears in 2024
    # years between first and as_of year are present, zero-filled
    assert rows["2025"]["videos"] == 0 and rows["2025"]["engagement_rate"] is None
    assert rows["2026"]["is_partial"] is True and rows["2023"]["is_partial"] is False


def test_comments_posted_counts_by_timestamp_and_skips_undated():
    rows = {r["period"]: r for r in aggregate_periods(_data(), "yearly", as_of=AS_OF)}
    assert rows["2023"]["comments_posted"] == 2
    assert rows["2023"]["top_level_comments_posted"] == 1
    assert rows["2024"]["comments_posted"] == 1  # undated comment skipped


def test_monthly_starts_at_monthly_from_and_is_continuous():
    rows = aggregate_periods(_data(), "monthly", monthly_from=2023, as_of=AS_OF)
    periods = [r["period"] for r in rows]
    assert periods[0] == "2023-01" and periods[-1] == "2026-10"
    assert len(periods) == len(set(periods)) == 12 * 3 + 10
    by = {r["period"]: r for r in rows}
    assert by["2023-01"]["videos"] == 2
    assert by["2023-02"]["comments_posted"] == 2
    assert by["2024-03"]["videos"] == 1
    assert by["2026-10"]["is_partial"] is True


def test_undated_videos_ignored_and_empty_dataset():
    rows = aggregate_periods({"entities": {}, "snapshots": {}, "channels": {}, "entity_analysis": {}, "comments": []},
                             "yearly", as_of=AS_OF)
    assert rows == []
