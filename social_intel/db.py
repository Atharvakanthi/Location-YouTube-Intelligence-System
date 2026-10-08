"""
Local storage connection helper. Single point of truth for the database
location so nothing hardcodes it elsewhere.

Was MongoDB (including a "shared Atlas cluster" plan); moved to a local,
service-free SQLite file -- see social_intel/sqlite_store.py for why and
for the pymongo-compatible surface it implements. get_db() below is the
only thing that changed; every collector, the pipeline, and every script
still does db["si_channels"].find(...) / .update_one(...) / etc. exactly
as before.
"""

import os
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from social_intel.sqlite_store import Database

DEFAULT_DB_PATH = "data/social_intel.sqlite3"


def as_aware_utc(dt: datetime) -> datetime:
    """Mongo used to strip tzinfo on read even for values written as
    UTC-aware; kept for callers still relying on this normalization.
    Assumes any naive datetime is UTC, true everywhere in this codebase
    since every write uses _now() = datetime.now(timezone.utc)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


@lru_cache(maxsize=1)
def get_db() -> Database:
    path = os.environ.get("SOCIAL_INTEL_DB_PATH", DEFAULT_DB_PATH)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return Database(path)
