"""Covers the pymongo-compatible surface social_intel.sqlite_store
implements -- the exact operators/query shapes the collectors, pipeline,
and scripts actually call (see sqlite_store.py's module docstring)."""

from datetime import datetime, timedelta, timezone

import pytest

from social_intel.sqlite_store import Database


@pytest.fixture
def db(tmp_path):
    return Database(str(tmp_path / "test.sqlite3"))


def test_insert_and_find_one_roundtrips_datetime(db):
    now = datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc)
    db["si_runs"].insert_one({"_id": "run1", "started_at": now, "status": "running"})
    doc = db["si_runs"].find_one({"_id": "run1"})
    assert doc["started_at"] == now
    assert doc["status"] == "running"


def test_insert_one_without_id_gets_auto_id_like_mongo(db):
    # si_stat_snapshots' insert_one() calls never set _id -- relied on
    # Mongo auto-assigning an ObjectId.
    coll = db["si_stat_snapshots"]
    result = coll.insert_one({"platform_id": "v1", "view_count": 10})
    assert result.inserted_id
    doc = coll.find_one({"_id": result.inserted_id})
    assert doc["view_count"] == 10

    coll.insert_one({"platform_id": "v1", "view_count": 20})
    assert coll.count_documents({"platform_id": "v1"}) == 2


def test_find_matches_array_containment_like_mongo(db):
    db["si_channels"].insert_one({"_id": "c1", "location_tags": ["sakleshpur", "coorg"]})
    db["si_channels"].insert_one({"_id": "c2", "location_tags": ["mysore"]})
    results = db["si_channels"].find({"location_tags": "sakleshpur"})
    assert [d["_id"] for d in results] == ["c1"]


def test_find_reaches_into_array_of_subdocuments_like_mongo(db):
    # categorize.py's real query: {"discovered_by.run_id": run_id} must
    # match documents where ANY element of the discovered_by array has
    # that run_id -- not just top-level dict fields.
    db["si_entities"].insert_one({
        "_id": "e1",
        "discovered_by": [{"run_id": "run1", "method": "search"}, {"run_id": "run2", "method": "web_search"}],
    })
    db["si_entities"].insert_one({
        "_id": "e2",
        "discovered_by": [{"run_id": "run3", "method": "search"}],
    })
    results = db["si_entities"].find({"discovered_by.run_id": "run1"})
    assert [d["_id"] for d in results] == ["e1"]
    assert db["si_entities"].count_documents({"discovered_by.run_id": "run3"}) == 1
    assert db["si_entities"].count_documents({"discovered_by.run_id": "nonexistent"}) == 0


def test_ne_matches_missing_field(db):
    # discover_node relies on exactly this: budget_tier absent must NOT
    # be excluded by {"budget_tier": {"$ne": "skip"}}.
    db["si_channels"].insert_one({"_id": "c1", "tracking_status": "active"})
    db["si_channels"].insert_one({"_id": "c2", "tracking_status": "active", "budget_tier": "skip"})
    db["si_channels"].insert_one({"_id": "c3", "tracking_status": "active", "budget_tier": "full"})
    results = db["si_channels"].find({"tracking_status": "active", "budget_tier": {"$ne": "skip"}})
    assert {d["_id"] for d in results} == {"c1", "c3"}


def test_update_one_set_and_inc(db):
    db["si_runs"].insert_one({"_id": "run1", "quota_used": {}})
    db["si_runs"].update_one({"_id": "run1"}, {"$inc": {"quota_used.youtube__general": 5}})
    db["si_runs"].update_one({"_id": "run1"}, {"$inc": {"quota_used.youtube__general": 3}})
    doc = db["si_runs"].find_one({"_id": "run1"})
    assert doc["quota_used"]["youtube__general"] == 8


def test_update_one_upsert_uses_set_on_insert_and_set(db):
    coll = db["si_channels"]
    coll.update_one(
        {"_id": "youtube:abc"},
        {
            "$setOnInsert": {"_id": "youtube:abc", "platform": "youtube", "discovered_by": []},
            "$addToSet": {"location_tags": "sakleshpur"},
            "$push": {"discovered_by": {"method": "search"}},
        },
        upsert=True,
    )
    doc = coll.find_one({"_id": "youtube:abc"})
    assert doc["platform"] == "youtube"
    assert doc["location_tags"] == ["sakleshpur"]
    assert doc["discovered_by"] == [{"method": "search"}]

    # second call: existing doc, $setOnInsert must NOT re-apply, but
    # $addToSet stays idempotent and $push still appends.
    coll.update_one(
        {"_id": "youtube:abc"},
        {
            "$setOnInsert": {"_id": "youtube:abc", "platform": "SHOULD_NOT_APPLY"},
            "$addToSet": {"location_tags": "sakleshpur"},
            "$push": {"discovered_by": {"method": "search"}},
        },
        upsert=True,
    )
    doc = coll.find_one({"_id": "youtube:abc"})
    assert doc["platform"] == "youtube"
    assert doc["location_tags"] == ["sakleshpur"]
    assert len(doc["discovered_by"]) == 2


def test_delete_one_removes_matching_doc_and_leaves_others(db):
    coll = db["si_entities"]
    coll.insert_one({"_id": "youtube:v1", "title": "keep"})
    coll.insert_one({"_id": "youtube:v2", "title": "remove"})
    result = coll.delete_one({"_id": "youtube:v2"})
    assert result.deleted_count == 1
    assert coll.find_one({"_id": "youtube:v2"}) is None
    assert coll.find_one({"_id": "youtube:v1"}) is not None


def test_delete_one_no_match_returns_zero_deleted(db):
    result = db["si_entities"].delete_one({"_id": "youtube:missing"})
    assert result.deleted_count == 0


def test_delete_many_removes_all_matching_docs(db):
    coll = db["si_entities"]
    coll.insert_one({"_id": "youtube:v1", "channel_id": "youtube:c1"})
    coll.insert_one({"_id": "youtube:v2", "channel_id": "youtube:c1"})
    coll.insert_one({"_id": "youtube:v3", "channel_id": "youtube:c2"})
    result = coll.delete_many({"channel_id": "youtube:c1"})
    assert result.deleted_count == 2
    assert coll.count_documents({}) == 1
    assert coll.find_one({"_id": "youtube:v3"}) is not None


def test_count_documents_and_limit(db):
    for i in range(5):
        db["si_comments"].insert_one({"_id": f"cm{i}", "platform_id": "v1"})
    assert db["si_comments"].count_documents({"platform_id": "v1"}) == 5
    assert len(db["si_comments"].find({"platform_id": "v1"}).limit(2)) == 2


def test_projection_includes_only_requested_fields(db):
    db["si_entities"].insert_one({
        "_id": "e1", "platform_ext": {"duration_iso8601": "PT5M", "tags": ["x"]}, "title": "hi",
    })
    doc = db["si_entities"].find_one({"_id": "e1"}, {"_id": 1, "platform_ext.duration_iso8601": 1})
    assert doc == {"_id": "e1", "platform_ext": {"duration_iso8601": "PT5M"}}


def test_aggregate_match_group_push_matches_quota_shape(db):
    base = datetime(2026, 8, 10, tzinfo=timezone.utc)
    db["si_runs"].insert_one({
        "_id": "r1", "platform": "youtube", "started_at": base,
        "quota_used": {"youtube__general": 100},
    })
    db["si_runs"].insert_one({
        "_id": "r2", "platform": "youtube", "started_at": base + timedelta(hours=1),
        "quota_used": {"youtube__general": 50},
    })
    db["si_runs"].insert_one({
        "_id": "r3", "platform": "other_platform", "started_at": base,
        "quota_used": {"other_platform__general": 10},
    })
    pipeline = [
        {"$match": {"started_at": {"$gte": base, "$lt": base + timedelta(days=1)}, "platform": "youtube"}},
        {"$group": {"_id": None, "quota_used": {"$push": "$quota_used"}}},
    ]
    result = list(db["si_runs"].aggregate(pipeline))
    assert len(result) == 1
    assert result[0]["quota_used"] == [{"youtube__general": 100}, {"youtube__general": 50}]


def test_find_one_sort_matches_should_discover_usage(db):
    # collectors' should_discover() calls find_one(filt, sort=[("updated_at", -1)])
    # to get the most-recently-touched matching channel.
    coll = db["si_channels"]
    coll.insert_one({"_id": "c1", "location_tags": ["sakleshpur"], "tracking_status": "active",
                      "updated_at": datetime(2026, 1, 1, tzinfo=timezone.utc)})
    coll.insert_one({"_id": "c2", "location_tags": ["sakleshpur"], "tracking_status": "active",
                      "updated_at": datetime(2026, 6, 1, tzinfo=timezone.utc)})
    coll.insert_one({"_id": "c3", "location_tags": ["sakleshpur"], "tracking_status": "active",
                      "updated_at": datetime(2026, 3, 1, tzinfo=timezone.utc)})
    doc = coll.find_one(
        {"location_tags": "sakleshpur", "tracking_status": "active"},
        sort=[("updated_at", -1)],
    )
    assert doc["_id"] == "c2"


def test_unique_index_rejects_duplicate_business_key(db):
    import sqlite3
    coll = db["si_entities"]
    coll.insert_one({"_id": "youtube:v1", "platform": "youtube", "platform_id": "v1"})
    with pytest.raises(sqlite3.IntegrityError):
        coll.insert_one({"_id": "youtube:v1-dup", "platform": "youtube", "platform_id": "v1"})
