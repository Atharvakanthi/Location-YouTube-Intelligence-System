"""
Unit tests for social_intel.analysis.duration -- parsing YouTube's ISO
8601 duration strings (platform_ext.duration_iso8601) into total seconds,
plus the is_short() Shorts-eligibility proxy. Pure functions, no API/DB.
"""

import pytest

from social_intel.analysis.duration import (
    parse_duration_to_seconds,
    is_short,
    SHORTS_DURATION_THRESHOLD_SECONDS,
)


# ---------------------------------------------------------------------
# parse_duration_to_seconds()
# ---------------------------------------------------------------------

def test_parses_minutes_and_seconds():
    assert parse_duration_to_seconds("PT4M13S") == 4 * 60 + 13


def test_parses_seconds_only():
    assert parse_duration_to_seconds("PT45S") == 45


def test_parses_hours_minutes_seconds():
    assert parse_duration_to_seconds("PT1H2M3S") == 3600 + 120 + 3


def test_parses_hours_only():
    assert parse_duration_to_seconds("PT2H") == 7200


def test_parses_minutes_only():
    assert parse_duration_to_seconds("PT10M") == 600


def test_parses_zero_duration():
    assert parse_duration_to_seconds("PT0S") == 0


def test_parses_days_component_for_rare_long_form_content():
    # YouTube durations are almost always PT-only, but ISO 8601 allows a
    # days component (e.g. a multi-day livestream VOD) -- support it
    # rather than silently failing on a valid-but-unusual value.
    assert parse_duration_to_seconds("P1DT2H") == 86400 + 7200


def test_returns_none_for_empty_string():
    assert parse_duration_to_seconds("") is None


def test_returns_none_for_none_input():
    assert parse_duration_to_seconds(None) is None


def test_returns_none_for_malformed_string():
    assert parse_duration_to_seconds("not a duration") is None


def test_returns_none_for_bare_p_with_no_time_component():
    assert parse_duration_to_seconds("PT") is None


# ---------------------------------------------------------------------
# is_short() -- the duration-only Shorts proxy
# ---------------------------------------------------------------------

def test_threshold_constant_is_183_seconds():
    assert SHORTS_DURATION_THRESHOLD_SECONDS == 183


def test_short_video_under_threshold_is_short():
    assert is_short(45) is True


def test_video_exactly_at_threshold_is_short():
    assert is_short(183) is True  # boundary inclusive, per the <= 183s definition


def test_video_one_second_over_threshold_is_not_short():
    assert is_short(184) is False


def test_long_video_is_not_short():
    assert is_short(600) is False


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-v"]))
