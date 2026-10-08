from social_intel.sqlite_store import Database
from social_intel.pipeline.readiness import check_full_tier_backfill_gate


def _insert_channel(db, cid, *, tier, history_complete, checked=0, total=None):
    db["si_channels"].insert_one({
        "_id": f"youtube:{cid}", "platform": "youtube", "location_tags": ["sakleshpur"],
        "channel_title": cid, "budget_tier": tier, "history_complete": history_complete,
        "videos_checked_lifetime": checked, "channel_total_video_count": total,
    })


def test_gate_passes_when_no_full_tier_channels_exist():
    db = Database(":memory:")
    result = check_full_tier_backfill_gate(db, "sakleshpur", "youtube")
    assert result["passed"] is True
    assert result["incomplete_channels"] == []


def test_gate_passes_when_all_full_tier_channels_are_complete():
    db = Database(":memory:")
    _insert_channel(db, "c1", tier="full", history_complete=True)
    _insert_channel(db, "c2", tier="reduced", history_complete=False)  # non-full, ignored
    result = check_full_tier_backfill_gate(db, "sakleshpur", "youtube")
    assert result["passed"] is True
    assert result["incomplete_channels"] == []


def test_gate_fails_when_a_full_tier_channel_is_incomplete():
    db = Database(":memory:")
    _insert_channel(db, "c1", tier="full", history_complete=True)
    _insert_channel(db, "c2", tier="full", history_complete=False, checked=1245, total=None)
    result = check_full_tier_backfill_gate(db, "sakleshpur", "youtube")
    assert result["passed"] is False
    assert len(result["incomplete_channels"]) == 1
    entry = result["incomplete_channels"][0]
    assert entry["channel_id"] == "youtube:c2"
    assert entry["channel_title"] == "c2"
    assert entry["videos_checked_lifetime"] == 1245
    assert entry["channel_total_video_count"] is None
    assert entry["pct_complete"] is None  # unknown total -- can't compute a %


def test_gate_computes_pct_complete_when_total_is_known():
    db = Database(":memory:")
    _insert_channel(db, "c1", tier="full", history_complete=False, checked=1505, total=3904)
    result = check_full_tier_backfill_gate(db, "sakleshpur", "youtube")
    assert result["passed"] is False
    assert result["incomplete_channels"][0]["pct_complete"] == 38.6


def test_gate_scopes_to_requested_location_and_platform():
    db = Database(":memory:")
    _insert_channel(db, "c1", tier="full", history_complete=False)
    db["si_channels"].update_one({"_id": "youtube:c1"}, {"$set": {"location_tags": ["chikmagalur"]}})
    result = check_full_tier_backfill_gate(db, "sakleshpur", "youtube")
    assert result["passed"] is True  # c1 belongs to chikmagalur, not sakleshpur
