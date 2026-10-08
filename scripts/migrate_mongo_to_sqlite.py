"""
One-time migration: copy every document from the Mongo social_intel
database into the new local SQLite store (social_intel/sqlite_store.py).

Mongo must still be reachable when this runs. Safe to re-run -- writes are
insert-or-replace keyed by _id -- but it's meant to run once during the
Mongo -> SQLite cutover, followed by a manual count comparison before
Mongo is decommissioned.

Usage:
    python scripts/migrate_mongo_to_sqlite.py
"""

import os

from dotenv import load_dotenv

load_dotenv()

from bson import ObjectId
from pymongo import MongoClient

from social_intel.db import get_db

MONGO_URI = os.environ.get("MONGODB_URI", "mongodb://localhost:27017/")
MONGO_DB_NAME = "social_intel"

COLLECTIONS = [
    "si_channels",
    "si_entities",
    "si_stat_snapshots",
    "si_comments",
    "si_analysis",
    "si_runs",
]


def main():
    mongo_db = MongoClient(MONGO_URI)[MONGO_DB_NAME]
    sqlite_db = get_db()

    print(f"=== Migrating {MONGO_DB_NAME} from Mongo ({MONGO_URI}) to SQLite ===\n")
    all_ok = True
    for name in COLLECTIONS:
        docs = list(mongo_db[name].find({}))
        target = sqlite_db[name]
        for doc in docs:
            if isinstance(doc.get("_id"), ObjectId):
                doc["_id"] = str(doc["_id"])
            target.put_raw(doc)

        mongo_count = len(docs)
        sqlite_count = target.count_documents({})
        status = "OK" if sqlite_count == mongo_count else "MISMATCH"
        if status != "OK":
            all_ok = False
        print(f"{name}: mongo={mongo_count} sqlite={sqlite_count} [{status}]")

    print("\n" + ("All collections migrated cleanly." if all_ok else
                   "MISMATCH ABOVE -- do not decommission Mongo yet."))


if __name__ == "__main__":
    main()
