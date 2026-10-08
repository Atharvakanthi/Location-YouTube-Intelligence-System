"""
One-time (idempotent -- safe to re-run) backfill of duration_seconds and
is_short onto every si_entities.platform_ext, parsed from the existing
platform_ext.duration_iso8601 field. Read/write only against data
already in si_entities -- no API calls.

Usage:
    python scripts/backfill_duration.py
"""

import sys

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv

load_dotenv()

from social_intel.db import get_db
from social_intel.analysis.duration import parse_duration_to_seconds, is_short


def main():
    db = get_db()
    updated = 0
    parse_failures = []
    is_short_true = 0
    is_short_false = 0

    cursor = db["si_entities"].find({}, {"_id": 1, "platform_ext.duration_iso8601": 1})
    for doc in cursor:
        raw = (doc.get("platform_ext") or {}).get("duration_iso8601")
        seconds = parse_duration_to_seconds(raw)
        if seconds is None:
            parse_failures.append((doc["_id"], raw))
            continue

        short = is_short(seconds)
        db["si_entities"].update_one(
            {"_id": doc["_id"]},
            {"$set": {
                "platform_ext.duration_seconds": seconds,
                "platform_ext.is_short": short,
            }},
        )
        updated += 1
        if short:
            is_short_true += 1
        else:
            is_short_false += 1

    total = updated + len(parse_failures)
    print(f"=== Duration backfill complete ===")
    print(f"Total si_entities examined: {total}")
    print(f"Updated (duration parsed): {updated}")
    print(f"Parse failures: {len(parse_failures)}")
    if parse_failures:
        print("  Sample of failures (up to 10):")
        for _id, raw in parse_failures[:10]:
            print(f"    {_id}: duration_iso8601={raw!r}")
    print()
    print(f"is_short=True:  {is_short_true} ({100 * is_short_true / updated:.1f}% of updated)" if updated else "is_short=True:  0")
    print(f"is_short=False: {is_short_false} ({100 * is_short_false / updated:.1f}% of updated)" if updated else "is_short=False: 0")


if __name__ == "__main__":
    main()
