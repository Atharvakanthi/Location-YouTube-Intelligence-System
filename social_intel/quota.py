"""
Generic quota ledger — platform-agnostic. A platform's access model can
vary (YouTube: unit-based daily buckets) so this module doesn't hardcode
any platform's shape. Instead it
tracks arbitrary named buckets keyed "{platform}__{bucket_name}" (double
underscore -- Mongo field paths can't contain ".") against si_runs, and
each collector defines its OWN bucket names + caps + cost-per-call.

A collector calls can_use(platform, bucket, planned_units, daily_cap) before
spending quota, and record_usage(...) after a call succeeds. This mirrors
the two-bucket YouTube pattern but generalizes to any number of buckets
per platform, so differently-shaped quota models fit without
special-casing.
"""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from social_intel.db import get_db

PACIFIC = ZoneInfo("America/Los_Angeles")

WARN_THRESHOLD = 0.60
CRITICAL_THRESHOLD = 0.85


def _today_pacific_window() -> tuple[datetime, datetime]:
    now_pacific = datetime.now(PACIFIC)
    start = now_pacific.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def _bucket_key(platform: str, bucket: str, account_index: int | None = None) -> str:
    base = f"{platform}__{bucket}"
    return f"{base}__{account_index}" if account_index is not None else base


def get_today_usage(platform: str) -> dict[str, int]:
    """Aggregate all bucket usage for a platform across today's si_runs
    (Pacific day boundary -- matches Google's YouTube quota reset;
    reasonable default for other platforms too since most reset daily)."""
    db = get_db()
    start_utc, end_utc = _today_pacific_window()

    pipeline = [
        {"$match": {"started_at": {"$gte": start_utc, "$lt": end_utc}, "platform": platform}},
        {"$group": {"_id": None, "quota_used": {"$push": "$quota_used"}}},
    ]
    result = list(db["si_runs"].aggregate(pipeline))
    if not result:
        return {}

    totals: dict[str, int] = {}
    for run_quota in result[0]["quota_used"]:
        for key, value in (run_quota or {}).items():
            totals[key] = totals.get(key, 0) + value
    return totals


def can_use(platform: str, bucket: str, planned_units: int, daily_cap: int,
            account_index: int | None = None) -> tuple[bool, str]:
    """Generic check: would spending planned_units in this bucket exceed
    daily_cap? account_index, when given, tracks a SEPARATE quota per
    account (e.g. YouTube's 3 keys each have their own Google Cloud
    quota) instead of one shared bucket across all accounts of a
    platform. Returns (allowed, message) -- message is non-empty at the
    warn/critical thresholds even when allowed=True, so callers can log it."""
    usage = get_today_usage(platform)
    key = _bucket_key(platform, bucket, account_index)
    current = usage.get(key, 0)
    projected = current + planned_units

    label = f"{platform}/{bucket}" + (f" (key {account_index + 1})" if account_index is not None else "")
    if projected > daily_cap:
        return False, f"{label} would exceed daily cap: {current} used, {planned_units} requested, cap is {daily_cap}."
    ratio = projected / daily_cap if daily_cap else 0
    if ratio >= CRITICAL_THRESHOLD:
        return True, f"WARNING: {label} at {ratio:.0%} of daily cap after this call."
    if ratio >= WARN_THRESHOLD:
        return True, f"Notice: {label} at {ratio:.0%} of daily cap after this call."
    return True, ""


def record_usage(run_id: str, platform: str, bucket: str, units: int = 1, cost_usd: float = 0.0,
                  account_index: int | None = None) -> None:
    """Increment a bucket counter on a si_runs document. cost_usd is for
    paid/pay-per-use platforms (X, Sarvam) where quota isn't the
    constraint, money is -- accumulates into si_runs.quota_cost_usd."""
    db = get_db()
    key = _bucket_key(platform, bucket, account_index)
    update = {"$inc": {f"quota_used.{key}": units}}
    if cost_usd:
        update["$inc"]["quota_cost_usd"] = cost_usd
    db["si_runs"].update_one({"_id": run_id}, update)
