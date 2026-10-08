"""
Parses YouTube's ISO 8601 duration strings (platform_ext.duration_iso8601,
e.g. "PT4M13S") into total seconds, and derives the Shorts-eligibility
proxy used across the pipeline.
"""

import re

# YouTube's actual Shorts eligibility limit as of their 2024+ expansion
# is <=183s (3 minutes), not the old 60-second rule. The FULL official
# definition also requires vertical/square aspect ratio, which we don't
# collect (videos.list doesn't return it without an extra part/call) --
# this is a duration-only proxy, not the complete definition. See the
# "Data completeness caveats" section of the generated report.
SHORTS_DURATION_THRESHOLD_SECONDS = 183

_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?"
    r"T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?$"
)


def parse_duration_to_seconds(duration_iso8601: str | None) -> int | None:
    """Returns total seconds, or None if duration_iso8601 is missing/
    empty/unparseable (never raises -- callers report failures rather
    than crash a backfill loop on one bad value)."""
    if not duration_iso8601:
        return None
    match = _DURATION_RE.match(duration_iso8601)
    if not match:
        return None
    days, hours, minutes, seconds = (
        int(g) if g else 0 for g in match.group("days", "hours", "minutes", "seconds")
    )
    if not any((match.group("days"), match.group("hours"), match.group("minutes"), match.group("seconds"))):
        return None  # "PT" alone -- syntactically matched but no actual duration
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def is_short(duration_seconds: int) -> bool:
    """Duration-only proxy for YouTube's Shorts eligibility -- see
    SHORTS_DURATION_THRESHOLD_SECONDS docstring above for the caveat."""
    return duration_seconds <= SHORTS_DURATION_THRESHOLD_SECONDS
