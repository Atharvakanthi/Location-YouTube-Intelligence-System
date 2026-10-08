"""
Local, service-free storage backend for social_intel.db.

Mimics the narrow slice of the pymongo Collection/Database API this
codebase actually calls (find/find_one/update_one/insert_one/
count_documents/aggregate, plus update operators $set/$setOnInsert/
$inc/$addToSet/$push and query operators $ne/$in/$gte/$lt) so that
collectors, the pipeline, and scripts need zero changes -- only
db.get_db() changed what it returns.

Each collection is one SQLite table: _id TEXT PRIMARY KEY, doc TEXT
(the full document, JSON-encoded). Filtering/updating happens in
Python against the deserialized doc rather than compiling Mongo query
dicts to SQL -- simplest correct option at this data volume (tens of
thousands of documents, not millions), and it means the matching
semantics are exactly the semantics implemented below, not a second
translation layer to keep in sync.

This is NOT a general Mongo emulator -- aggregate() in particular only
understands the one $match/$group/$push shape social_intel.quota uses.
Extend deliberately if a new call site needs a new operator; don't
pre-build for hypothetical ones.
"""

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

_MISSING = object()
_DT_KEY = "__dt__"

_UNIQUE_KEYS = {
    "si_channels": ("platform", "platform_channel_id"),
    "si_entities": ("platform", "platform_id"),
    "si_comments": ("comment_id",),
}


def _json_default(obj):
    if isinstance(obj, datetime):
        aware = obj if obj.tzinfo else obj.replace(tzinfo=timezone.utc)
        return {_DT_KEY: aware.astimezone(timezone.utc).isoformat()}
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _json_object_hook(d):
    if set(d.keys()) == {_DT_KEY}:
        return datetime.fromisoformat(d[_DT_KEY])
    return d


def dumps(doc: dict) -> str:
    return json.dumps(doc, default=_json_default)


def loads(s: str) -> dict:
    return json.loads(s, object_hook=_json_object_hook)


def _get_path(doc, path):
    """Resolves a dotted path the way Mongo does, including reaching
    into each element of an array-of-subdocuments mid-path (e.g.
    "discovered_by.run_id" against a list of discovery events) -- not
    just plain nested-dict traversal. When a list is hit before the
    path ends, collects the remaining path's value from every element
    that has it and returns that as a list (possibly of lists, for
    nested arrays)."""
    cur = doc
    parts = path.split(".")
    for i, part in enumerate(parts):
        if isinstance(cur, dict):
            if part in cur:
                cur = cur[part]
            else:
                return _MISSING
        elif isinstance(cur, list):
            remaining = ".".join(parts[i:])
            collected = [v for item in cur if (v := _get_path(item, remaining)) is not _MISSING]
            return collected if collected else _MISSING
        else:
            return _MISSING
    return cur


def _set_path(doc, path, value):
    parts = path.split(".")
    cur = doc
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def _value_matches(actual, expected):
    if isinstance(expected, dict) and expected and all(k.startswith("$") for k in expected):
        for op, val in expected.items():
            if op == "$ne":
                if actual is not _MISSING and actual == val:
                    return False
            elif op == "$in":
                if isinstance(actual, list):
                    if not any(a in val for a in actual):
                        return False
                elif actual is _MISSING or actual not in val:
                    return False
            elif op == "$gte":
                if actual is _MISSING or actual < val:
                    return False
            elif op == "$lt":
                if actual is _MISSING or not (actual < val):
                    return False
            elif op == "$exists":
                if (actual is not _MISSING) != bool(val):
                    return False
            else:
                raise NotImplementedError(f"Unsupported query operator: {op}")
        return True
    if actual is _MISSING:
        return False
    if isinstance(actual, list) and not isinstance(expected, list):
        return expected in actual
    return actual == expected


def matches(doc: dict, filt: dict) -> bool:
    return all(_value_matches(_get_path(doc, key), expected) for key, expected in filt.items())


def _as_id_only_filter(filt: dict):
    """Returns the target _id if filt is an exact-_id-equality filter
    (e.g. {"_id": "youtube:abc123"}) -- the shape every update_one()
    call site in this codebase actually uses -- or _MISSING otherwise
    (not None: a filter could in principle target _id=None, so None
    must remain a valid return value, not double as "no match").
    Lets update_one() use an indexed point lookup (WHERE _id = ?)
    instead of scanning and JSON-deserializing every row in the table,
    which measured at ~800ms-1.2s on this project's comment volume (see
    scripts/diagnose_detect_language_latency.py) and was the real
    driver of the multi-hour Chikmagalur run-2 stall, not commit()
    cost. Operator-based _id filters (e.g. {"_id": {"$in": [...]}}) or
    any additional filter key fall through to the general scan path."""
    if set(filt.keys()) != {"_id"}:
        return _MISSING
    id_val = filt["_id"]
    if isinstance(id_val, dict) and id_val and all(k.startswith("$") for k in id_val):
        return _MISSING
    return id_val


# Fields safe to push into a SQL-level equality fast path: guaranteed
# to be a plain string (never a JSON array) on every document that has
# them, in every collection that stores them. Deliberately excludes
# location_tags, discovered_by, and anything else array-typed -- see
# _value_matches()'s array-membership special case (`expected in
# actual`), which a raw SQL `json_extract(doc, '$.field') = ?` would
# NOT replicate for a list-valued field.
_SCALAR_FAST_PATH_FIELDS = {"platform_id", "run_id", "comment_id", "target_id", "analysis_target"}

# Non-unique indexes for the fields above, per collection that actually
# gets queried by them at volume. Mirrors _UNIQUE_KEYS's index creation
# below but non-unique (multiple docs legitimately share a run_id, for
# instance).
_INDEXED_FIELDS = {
    "si_comments": ("platform_id", "run_id"),
    "si_analysis": ("target_id", "analysis_target"),
    "si_stat_snapshots": ("platform_id",),
    "si_entities": ("platform_id",),
}


def _as_scalar_field_filter(filt: dict):
    """Returns (field, value) if filt is exactly {field: <str>} for a
    field in _SCALAR_FAST_PATH_FIELDS -- lets find()/count_documents()
    push the equality check into SQL (WHERE json_extract(doc, '$.field')
    = ?) instead of deserializing every row in the table just to
    inspect one field. find() previously had NO indexed path at all
    (unlike update_one() -- see _as_id_only_filter()'s docstring for
    that one): categorize.py's _fetch_entity_inputs calls
    find({"platform_id": ...}) once per entity, and at Chikmagalur's
    scale (5000+ entities against a 36k+ row si_comments table) that
    was deserializing the ENTIRE comments table into fresh Python dicts
    on every single call -- confirmed via a MemoryError crash, not just
    slow. Any other filter shape (operators, multiple keys, a
    non-whitelisted field, or a non-string value) falls through to the
    general Python-side scan unchanged."""
    if len(filt) != 1:
        return None
    (field, value), = filt.items()
    if field not in _SCALAR_FAST_PATH_FIELDS or not isinstance(value, str):
        return None
    return field, value


def _equality_base(filt: dict) -> dict:
    """Seed for an upsert's new document: literal (non-operator) fields
    from the filter, mirroring what Mongo starts an upserted doc from."""
    base = {}
    for key, expected in filt.items():
        if isinstance(expected, dict) and expected and all(k.startswith("$") for k in expected):
            continue
        _set_path(base, key, expected)
    return base


def apply_update(doc: dict, update: dict, is_insert: bool) -> dict:
    new_doc = json.loads(dumps(doc))  # deep copy, datetimes round-trip as datetimes
    if is_insert and "$setOnInsert" in update:
        for path, value in update["$setOnInsert"].items():
            _set_path(new_doc, path, value)
    if "$set" in update:
        for path, value in update["$set"].items():
            _set_path(new_doc, path, value)
    if "$inc" in update:
        for path, amount in update["$inc"].items():
            current = _get_path(new_doc, path)
            current = 0 if current is _MISSING or current is None else current
            _set_path(new_doc, path, current + amount)
    if "$addToSet" in update:
        for path, value in update["$addToSet"].items():
            current = _get_path(new_doc, path)
            current = list(current) if isinstance(current, list) else []
            if value not in current:
                current.append(value)
            _set_path(new_doc, path, current)
    if "$push" in update:
        for path, value in update["$push"].items():
            current = _get_path(new_doc, path)
            current = list(current) if isinstance(current, list) else []
            current.append(value)
            _set_path(new_doc, path, current)
    return new_doc


def _sort_key(value):
    """Missing values sort after present ones, regardless of direction
    (matches practical use here: sorting by a field that's always set,
    with missing only possible for not-yet-touched documents)."""
    return (1, None) if value is _MISSING else (0, value)


def _apply_projection(doc: dict, projection: dict) -> dict:
    out = {}
    if "_id" in doc:
        out["_id"] = doc["_id"]
    for path, flag in projection.items():
        if not flag:
            continue
        value = _get_path(doc, path)
        if value is not _MISSING:
            _set_path(out, path, value)
    return out


class Collection:
    def __init__(self, conn: sqlite3.Connection, lock: threading.Lock, name: str):
        self._conn = conn
        self._lock = lock
        self._name = name
        self._batch_depth = 0  # >0 while inside batch_write() -- see that method
        with self._lock:
            self._conn.execute(
                f'CREATE TABLE IF NOT EXISTS "{self._name}" (_id TEXT PRIMARY KEY, doc TEXT NOT NULL)'
            )
            unique_fields = _UNIQUE_KEYS.get(self._name)
            if unique_fields:
                exprs = ", ".join(f"json_extract(doc, '$.{f}')" for f in unique_fields)
                idx_name = f"uniq_{self._name}_{'_'.join(unique_fields)}"
                self._conn.execute(
                    f'CREATE UNIQUE INDEX IF NOT EXISTS "{idx_name}" ON "{self._name}"({exprs})'
                )
            for field in _INDEXED_FIELDS.get(self._name, ()):
                idx_name = f"idx_{self._name}_{field}"
                self._conn.execute(
                    f'CREATE INDEX IF NOT EXISTS "{idx_name}" ON "{self._name}"(json_extract(doc, \'$.{field}\'))'
                )
            self._conn.commit()

    def _all(self):
        cur = self._conn.execute(f'SELECT doc FROM "{self._name}"')
        return [loads(row[0]) for row in cur.fetchall()]

    def _scalar_field_lookup(self, field: str, value: str) -> list[dict]:
        cur = self._conn.execute(
            f'SELECT doc FROM "{self._name}" WHERE json_extract(doc, \'$.{field}\') = ?', (value,)
        )
        return [loads(row[0]) for row in cur.fetchall()]

    def find(self, filt: dict | None = None, projection: dict | None = None,
              sort: list[tuple[str, int]] | None = None):
        filt = filt or {}
        scalar = _as_scalar_field_filter(filt)
        if scalar is not None:
            docs = self._scalar_field_lookup(*scalar)
        else:
            docs = [d for d in self._all() if matches(d, filt)]
        if sort:
            for field, direction in reversed(sort):
                docs.sort(key=lambda d: _sort_key(_get_path(d, field)), reverse=(direction == -1))
        if projection:
            docs = [_apply_projection(d, projection) for d in docs]
        return Cursor(docs)

    def find_one(self, filt: dict | None = None, projection: dict | None = None,
                  sort: list[tuple[str, int]] | None = None):
        results = self.find(filt, projection, sort=sort)
        return results[0] if results else None

    def count_documents(self, filt: dict | None = None) -> int:
        filt = filt or {}
        scalar = _as_scalar_field_filter(filt)
        if scalar is not None:
            field, value = scalar
            cur = self._conn.execute(
                f'SELECT COUNT(*) FROM "{self._name}" WHERE json_extract(doc, \'$.{field}\') = ?', (value,)
            )
            return cur.fetchone()[0]
        return sum(1 for d in self._all() if matches(d, filt))

    def _commit(self):
        """No-op while inside batch_write() -- the batch's __exit__
        commits once for the whole block instead. See batch_write()."""
        if self._batch_depth == 0:
            self._conn.commit()

    def batch_write(self):
        """Context manager: every insert_one/update_one/delete_one/
        delete_many/put_raw call made on this collection while inside
        the `with` block executes its SQL immediately (so later reads
        within the same batch, if any, still see earlier writes) but
        defers the commit() until the block exits, instead of paying a
        commit per call. Nestable -- an inner batch_write() just
        extends the outer one's deferral instead of committing early.

        Partial-failure behavior: if the `with` block raises partway
        through, whatever writes already executed before the exception
        are still COMMITTED (not rolled back) before the exception
        propagates. This matches the pre-batching behavior these call
        sites already had (each write was individually committed, so a
        crash after N of M writes always kept those N) -- rolling back
        the whole batch on a late failure would be a REGRESSION, newly
        discarding earlier writes that were never at risk before.
        Callers that need all-or-nothing semantics should not use this
        for that batch."""
        return _BatchWrite(self)

    def insert_one(self, doc: dict):
        # si_stat_snapshots never sets its own _id -- relied on Mongo
        # auto-assigning one, same as every insert_one() call site here.
        if "_id" not in doc:
            doc = dict(doc, _id=uuid.uuid4().hex)
        with self._lock:
            self._conn.execute(
                f'INSERT INTO "{self._name}" (_id, doc) VALUES (?, ?)', (doc["_id"], dumps(doc))
            )
            self._commit()
        return SimpleNamespace(inserted_id=doc["_id"])

    def update_one(self, filt: dict, update: dict, upsert: bool = False):
        id_val = _as_id_only_filter(filt)
        if id_val is not _MISSING:
            # Indexed point lookup/update -- see _as_id_only_filter()'s
            # docstring for why this matters. Covers every update_one()
            # call site in this codebase as of this pass.
            with self._lock:
                cur = self._conn.execute(f'SELECT doc FROM "{self._name}" WHERE _id = ?', (id_val,))
                row = cur.fetchone()
                if row is not None:
                    d = loads(row[0])
                    new_doc = apply_update(d, update, is_insert=False)
                    self._conn.execute(
                        f'UPDATE "{self._name}" SET doc = ? WHERE _id = ?', (dumps(new_doc), new_doc["_id"])
                    )
                    self._commit()
                    return SimpleNamespace(matched_count=1, modified_count=1, upserted_id=None)
                if not upsert:
                    return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=None)
                new_doc = apply_update({"_id": id_val}, update, is_insert=True)
                if "_id" not in new_doc:
                    raise ValueError(f"upsert on {self._name} needs a resolvable _id; filter was {filt}")
                self._conn.execute(
                    f'INSERT INTO "{self._name}" (_id, doc) VALUES (?, ?)', (new_doc["_id"], dumps(new_doc))
                )
                self._commit()
                return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=new_doc["_id"])

        with self._lock:
            for d in self._all():
                if matches(d, filt):
                    new_doc = apply_update(d, update, is_insert=False)
                    self._conn.execute(
                        f'UPDATE "{self._name}" SET doc = ? WHERE _id = ?', (dumps(new_doc), new_doc["_id"])
                    )
                    self._commit()
                    return SimpleNamespace(matched_count=1, modified_count=1, upserted_id=None)
            if not upsert:
                return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=None)
            new_doc = apply_update(_equality_base(filt), update, is_insert=True)
            if "_id" not in new_doc:
                raise ValueError(f"upsert on {self._name} needs a resolvable _id; filter was {filt}")
            self._conn.execute(
                f'INSERT INTO "{self._name}" (_id, doc) VALUES (?, ?)', (new_doc["_id"], dumps(new_doc))
            )
            self._commit()
            return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=new_doc["_id"])

    def delete_one(self, filt: dict):
        with self._lock:
            for d in self._all():
                if matches(d, filt):
                    self._conn.execute(f'DELETE FROM "{self._name}" WHERE _id = ?', (d["_id"],))
                    self._commit()
                    return SimpleNamespace(deleted_count=1)
            return SimpleNamespace(deleted_count=0)

    def delete_many(self, filt: dict):
        with self._lock:
            matched_ids = [d["_id"] for d in self._all() if matches(d, filt)]
            for _id in matched_ids:
                self._conn.execute(f'DELETE FROM "{self._name}" WHERE _id = ?', (_id,))
            self._commit()
            return SimpleNamespace(deleted_count=len(matched_ids))

    def aggregate(self, pipeline: list[dict]):
        docs = self._all()
        for stage in pipeline:
            if "$match" in stage:
                docs = [d for d in docs if matches(d, stage["$match"])]
            elif "$group" in stage:
                group = stage["$group"]
                if group.get("_id") is not None:
                    raise NotImplementedError("aggregate() here only supports $group._id: None")
                result = {"_id": None}
                for out_field, accumulator in group.items():
                    if out_field == "_id":
                        continue
                    if "$push" not in accumulator:
                        raise NotImplementedError(f"Unsupported accumulator: {accumulator}")
                    src = accumulator["$push"]
                    if not (isinstance(src, str) and src.startswith("$")):
                        raise NotImplementedError(f"Unsupported $push source: {src}")
                    path = src[1:]
                    result[out_field] = [
                        None if (v := _get_path(d, path)) is _MISSING else v for d in docs
                    ]
                docs = [result]
            else:
                raise NotImplementedError(f"Unsupported aggregation stage: {list(stage)[0]}")
        return docs

    def put_raw(self, doc: dict):
        """Insert-or-replace the full document as-is, bypassing update
        operators. Used only by the Mongo->SQLite migration script."""
        with self._lock:
            self._conn.execute(
                f'INSERT OR REPLACE INTO "{self._name}" (_id, doc) VALUES (?, ?)',
                (doc["_id"], dumps(doc)),
            )
            self._commit()


class _BatchWrite:
    """Context manager backing Collection.batch_write() -- see that
    method's docstring for the deferred-commit and partial-failure
    semantics. Depth-counted so nested batch_write() calls (e.g. a
    helper that opens its own batch while already inside a caller's
    batch) just extend the outer batch instead of committing early."""

    def __init__(self, collection: "Collection"):
        self._coll = collection

    def __enter__(self):
        self._coll._batch_depth += 1
        return self._coll

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._coll._batch_depth -= 1
        if self._coll._batch_depth == 0:
            with self._coll._lock:
                self._coll._conn.commit()
        return False  # never swallow the exception


class Cursor(list):
    def limit(self, n: int):
        return Cursor(self[:n])


class Database:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        # NORMAL is safe (not just fast) under WAL: WAL's own log is
        # always fsync'd on checkpoint, so the database file can never
        # be left corrupt by a NORMAL-mode crash -- the only risk is
        # losing the last handful of not-yet-checkpointed commits if
        # the OS/machine itself crashes or loses power at that exact
        # moment (an application crash or a Python-level kill does NOT
        # lose them, since the WAL file itself is already fsync'd by
        # the OS write-back cache well before that). FULL (the default)
        # additionally fsyncs on every single commit, which is the
        # difference that was actually measured here -- see
        # scripts/diagnose_detect_language_latency.py. Never set this
        # to OFF: that drops the WAL-checkpoint fsync too and *can*
        # corrupt the database on a crash.
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._lock = threading.Lock()
        self._collections: dict[str, Collection] = {}

    def __getitem__(self, name: str) -> Collection:
        if name not in self._collections:
            self._collections[name] = Collection(self._conn, self._lock, name)
        return self._collections[name]
