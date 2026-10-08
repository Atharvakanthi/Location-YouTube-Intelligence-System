from datetime import datetime, timezone

import pytest

from social_intel.sqlite_store import Database
from social_intel.reports.data_loader import (
    load_dataset, load_categories, comment_coverage_summary, reply_capture_summary,
)


@pytest.fixture
def db(tmp_path):
    return Database(str(tmp_path / "test.sqlite3"))


def _now():
    return datetime.now(timezone.utc)


def test_load_dataset_joins_channels_entities_comments(db):
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"],
        "channel_title": "Test Channel",
    })
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1", "title": "Video 1",
    })
    db["si_comments"].insert_one({
        "_id": "youtube:cm1", "comment_id": "cm1", "platform_id": "v1", "text_original": "hi",
    })
    db["si_analysis"].insert_one({
        "_id": "v1:themes", "target_id": "v1", "analysis_target": "entity", "category": "nature_wildlife",
    })
    db["si_analysis"].insert_one({
        "_id": "cm1", "target_id": "cm1", "analysis_target": "comment",
        "sentiment": {"label": "positive", "confidence": 0.9, "method": "llm_direct"},
    })
    db["si_stat_snapshots"].insert_one({
        "platform_id": "v1", "view_count": 100, "like_count": 5, "comment_count": 1,
        "scraped_at": _now(), "run_id": "run1",
    })

    data = load_dataset(db, "sakleshpur", "youtube")

    assert data["channels"]["youtube:c1"]["channel_title"] == "Test Channel"
    assert data["entities"]["v1"]["title"] == "Video 1"
    assert len(data["comments"]) == 1
    assert data["entity_analysis"]["v1"]["category"] == "nature_wildlife"
    assert data["comment_analysis"]["cm1"]["sentiment"]["label"] == "positive"
    assert data["snapshots"]["v1"]["view_count"] == 100


def test_load_dataset_keeps_latest_snapshot_per_video(db):
    db["si_channels"].insert_one({"_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"]})
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1",
    })
    older = datetime(2026, 1, 1, tzinfo=timezone.utc)
    newer = datetime(2026, 6, 1, tzinfo=timezone.utc)
    db["si_stat_snapshots"].insert_one({"platform_id": "v1", "view_count": 100, "scraped_at": older, "run_id": "r1"})
    db["si_stat_snapshots"].insert_one({"platform_id": "v1", "view_count": 500, "scraped_at": newer, "run_id": "r2"})

    data = load_dataset(db, "sakleshpur", "youtube")

    assert data["snapshots"]["v1"]["view_count"] == 500


def test_load_dataset_excludes_other_locations(db):
    db["si_channels"].insert_one({"_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"]})
    db["si_channels"].insert_one({"_id": "youtube:c2", "platform": "youtube", "location_tags": ["coorg"]})
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1",
    })
    db["si_entities"].insert_one({
        "_id": "youtube:v2", "platform_id": "v2", "platform": "youtube",
        "location_tags": ["coorg"], "channel_id": "youtube:c2",
    })

    data = load_dataset(db, "sakleshpur", "youtube")

    assert list(data["channels"].keys()) == ["youtube:c1"]
    assert list(data["entities"].keys()) == ["v1"]


def test_load_categories_reads_sakleshpur_from_yaml():
    categories = load_categories("sakleshpur")
    assert "homestay_hospitality" in categories
    assert "off_topic" in categories
    assert len(categories) == 10


def _seed_entity(db, pid, category, has_comment=False, comments_disabled=None):
    db["si_entities"].insert_one({
        "_id": f"youtube:{pid}", "platform_id": pid, "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1", "title": pid,
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
        "platform_ext": {"comments_disabled": comments_disabled},
    })
    if category is not None:
        db["si_analysis"].insert_one({
            "_id": f"{pid}:themes", "target_id": pid, "analysis_target": "entity",
            "category": category,
        })
    if has_comment:
        db["si_comments"].insert_one({
            "_id": f"youtube:{pid}:cm1", "comment_id": f"{pid}:cm1", "platform_id": pid,
            "text_original": "nice",
        })


def test_comment_coverage_summary_excludes_off_topic_from_relevant(db):
    db["si_channels"].insert_one({"_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"]})
    _seed_entity(db, "v1", "nature_wildlife", has_comment=True)
    _seed_entity(db, "v2", "off_topic", has_comment=True)

    data = load_dataset(db, "sakleshpur", "youtube")
    summary = comment_coverage_summary(data)

    assert summary["n_relevant"] == 1
    assert summary["n_with_comments"] == 1


def test_comment_coverage_summary_counts_relevant_videos_without_any_comment(db):
    db["si_channels"].insert_one({"_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"]})
    _seed_entity(db, "v1", "nature_wildlife", has_comment=True)
    _seed_entity(db, "v2", "nature_wildlife", has_comment=False)
    _seed_entity(db, "v3", "nature_wildlife", has_comment=False)

    data = load_dataset(db, "sakleshpur", "youtube")
    summary = comment_coverage_summary(data)

    assert summary["n_relevant"] == 3
    assert summary["n_with_comments"] == 1
    assert summary["pct_with_comments"] == round(100 / 3, 1)


def test_comment_coverage_summary_splits_confirmed_disabled_from_unknown(db):
    db["si_channels"].insert_one({"_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"]})
    _seed_entity(db, "v1", "nature_wildlife", has_comment=False, comments_disabled=True)
    _seed_entity(db, "v2", "nature_wildlife", has_comment=False, comments_disabled=None)
    _seed_entity(db, "v3", "nature_wildlife", has_comment=True, comments_disabled=None)

    data = load_dataset(db, "sakleshpur", "youtube")
    summary = comment_coverage_summary(data)

    assert summary["n_without_comments"] == 2
    assert summary["n_confirmed_disabled"] == 1
    assert summary["n_zero_not_confirmed_disabled"] == 1


def test_comment_coverage_summary_excludes_uncategorized_from_relevant(db):
    db["si_channels"].insert_one({"_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"]})
    _seed_entity(db, "v1", "nature_wildlife", has_comment=True)
    _seed_entity(db, "v2", None, has_comment=True)  # never classified -- category is None

    data = load_dataset(db, "sakleshpur", "youtube")
    summary = comment_coverage_summary(data)

    assert summary["n_relevant"] == 1


def test_comment_coverage_summary_handles_zero_relevant_videos(db):
    db["si_channels"].insert_one({"_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"]})
    _seed_entity(db, "v1", "off_topic", has_comment=False)

    data = load_dataset(db, "sakleshpur", "youtube")
    summary = comment_coverage_summary(data)

    assert summary["n_relevant"] == 0
    assert summary["pct_with_comments"] == 0


def _seed_comment(db, comment_id, platform_id, *, is_reply=False, parent_comment_id=None):
    db["si_comments"].insert_one({
        "_id": f"youtube:{comment_id}", "comment_id": comment_id, "platform_id": platform_id,
        "text_original": "x", "is_reply": is_reply, "parent_comment_id": parent_comment_id,
    })


def test_reply_capture_summary_counts_top_level_and_replies_separately(db):
    db["si_channels"].insert_one({"_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"]})
    _seed_entity(db, "v1", "nature_wildlife", has_comment=False)
    _seed_comment(db, "top1", "v1", is_reply=False)
    _seed_comment(db, "top2", "v1", is_reply=False)
    _seed_comment(db, "r1", "v1", is_reply=True, parent_comment_id="top1")

    data = load_dataset(db, "sakleshpur", "youtube")
    summary = reply_capture_summary(data)

    assert summary["n_top_level"] == 2
    assert summary["n_replies"] == 1
    assert summary["pct_replies_of_total"] == round(100 * 1 / 3, 1)


def test_reply_capture_summary_handles_zero_comments(db):
    db["si_channels"].insert_one({"_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"]})
    data = load_dataset(db, "sakleshpur", "youtube")
    summary = reply_capture_summary(data)

    assert summary["n_top_level"] == 0
    assert summary["n_replies"] == 0
    assert summary["pct_replies_of_total"] == 0
