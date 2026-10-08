"""
social_intel — local SQLite schema setup
=================================================
Tables and their unique indexes are actually created lazily, the first
time each collection is touched (see social_intel.sqlite_store.
Collection.__init__), so this script isn't strictly required. It's kept
so "run this once on a new machine" still works as documented, and so
running it prints confirmation the same way the old Mongo version did.

Usage:
    python scripts/create_indexes.py
"""

from social_intel.db import get_db

COLLECTIONS = [
    "si_channels",
    "si_entities",
    "si_stat_snapshots",
    "si_comments",
    "si_analysis",
    "si_runs",
]


def main():
    db = get_db()
    print("=== Setting up social_intel (local SQLite) ===\n")
    for name in COLLECTIONS:
        db[name]  # touching it creates the table + its unique index, if any
        print(f"{name} ready")
    print("\nAll collections and indexes ready.")


if __name__ == "__main__":
    main()
