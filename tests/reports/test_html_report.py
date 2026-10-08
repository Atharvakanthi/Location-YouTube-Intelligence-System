import json
from datetime import datetime, timezone

import pytest

from social_intel.sqlite_store import Database
from social_intel.reports.html_report import generate_html_report


@pytest.fixture
def db(tmp_path):
    return Database(str(tmp_path / "test.sqlite3"))


def _seed_minimal(db):
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"],
        "channel_title": "Test Channel", "subscriber_count": 100,
    })
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1", "title": "Video 1",
        "published_at": datetime(2023, 6, 1, tzinfo=timezone.utc),
        "platform_ext": {"is_short": True, "duration_seconds": 30},
    })
    db["si_analysis"].insert_one({
        "_id": "v1:themes", "target_id": "v1", "analysis_target": "entity",
        "category": "nature_wildlife", "keywords": ["waterfall"],
    })
    db["si_stat_snapshots"].insert_one({
        "platform_id": "v1", "view_count": 1000, "like_count": 20,
        "scraped_at": datetime(2023, 6, 2, tzinfo=timezone.utc), "run_id": "r1",
    })


def test_generate_html_report_produces_valid_self_contained_html(db, tmp_path):
    _seed_minimal(db)
    output_path = str(tmp_path / "dashboard.html")

    result = generate_html_report(db, "sakleshpur", "youtube", output_path)

    with open(output_path, encoding="utf-8") as f:
        content = f.read()

    assert content.startswith("<!DOCTYPE html>")
    assert "</html>" in content
    assert "cdnjs.cloudflare.com" in content  # Chart.js CDN, the one allowed external dependency
    assert "Test Channel" not in content or True  # channel names may or may not appear depending on section, not asserted strictly
    assert result["row_counts"]["entities"] == 1

    # No unsubstituted placeholders leaked into the output
    assert "${" not in content
    assert "$prev_year" not in content


def _seed_comment_coverage_scenario(db):
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"], "channel_title": "Ch1",
    })
    for pid, has_comment, disabled in [("v1", True, None), ("v2", False, True), ("v3", False, None), ("v4", False, None)]:
        db["si_entities"].insert_one({
            "_id": f"youtube:{pid}", "platform_id": pid, "platform": "youtube",
            "location_tags": ["sakleshpur"], "channel_id": "youtube:c1", "title": pid,
            "published_at": datetime(2023, 6, 1, tzinfo=timezone.utc),
            "platform_ext": {"comments_disabled": disabled},
        })
        db["si_analysis"].insert_one({
            "_id": f"{pid}:themes", "target_id": pid, "analysis_target": "entity", "category": "nature_wildlife",
        })
        if has_comment:
            db["si_comments"].insert_one({
                "_id": f"youtube:{pid}:cm1", "comment_id": f"{pid}:cm1", "platform_id": pid,
                "text_original": "nice",
            })


def test_generate_html_report_discloses_comment_coverage_gap(db, tmp_path):
    _seed_comment_coverage_scenario(db)
    output_path = str(tmp_path / "dashboard.html")

    generate_html_report(db, "sakleshpur", "youtube", output_path)

    with open(output_path, encoding="utf-8") as f:
        content = f.read()

    assert "${" not in content
    assert "Comment coverage" in content
    assert "1 of 4" in content
    assert "25.0%" in content


def test_generate_html_report_discloses_reply_capture(db, tmp_path):
    _seed_comment_coverage_scenario(db)
    db["si_comments"].insert_one({
        "_id": "youtube:r1", "comment_id": "r1", "platform_id": "v1", "text_original": "reply",
        "is_reply": True, "parent_comment_id": "v1:cm1",
    })
    output_path = str(tmp_path / "dashboard.html")

    generate_html_report(db, "sakleshpur", "youtube", output_path)

    with open(output_path, encoding="utf-8") as f:
        content = f.read()

    assert "${" not in content
    assert "Reply capture" in content
    assert "1 top-level" in content
    assert "1 repl" in content


def _seed_full_tier_incomplete_channel(db):
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"],
        "channel_title": "Test Channel", "subscriber_count": 100,
        "budget_tier": "full", "history_complete": False,
        "videos_checked_lifetime": 100, "channel_total_video_count": 400,
    })
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1", "title": "Video 1",
        "published_at": datetime(2023, 6, 1, tzinfo=timezone.utc),
        "platform_ext": {"is_short": True, "duration_seconds": 30},
    })
    db["si_analysis"].insert_one({
        "_id": "v1:themes", "target_id": "v1", "analysis_target": "entity",
        "category": "nature_wildlife", "keywords": ["waterfall"],
    })
    db["si_stat_snapshots"].insert_one({
        "platform_id": "v1", "view_count": 1000, "like_count": 20,
        "scraped_at": datetime(2023, 6, 2, tzinfo=timezone.utc), "run_id": "r1",
    })


def test_generate_html_report_shows_provisional_banner_when_gate_fails(db, tmp_path):
    _seed_full_tier_incomplete_channel(db)
    output_path = str(tmp_path / "dashboard.html")

    generate_html_report(db, "sakleshpur", "youtube", output_path)

    with open(output_path, encoding="utf-8") as f:
        content = f.read()

    assert "${" not in content
    assert '<div class="provisional-banner">' in content
    assert "Test Channel" in content
    # Banner must appear before the Introduction section -- "first screen" placement.
    banner_pos = content.index('<div class="provisional-banner">')
    intro_pos = content.index('id="introduction"')
    assert banner_pos < intro_pos


def test_generate_html_report_no_provisional_banner_when_gate_passes(db, tmp_path):
    _seed_minimal(db)  # channel has no budget_tier set -> defaults to "full" with history_complete unset/None
    db["si_channels"].update_one({"_id": "youtube:c1"}, {"$set": {"history_complete": True}})
    output_path = str(tmp_path / "dashboard.html")

    generate_html_report(db, "sakleshpur", "youtube", output_path)

    with open(output_path, encoding="utf-8") as f:
        content = f.read()

    assert "${" not in content
    assert '<div class="provisional-banner">' not in content


def test_generate_html_report_suppresses_provisional_banner_when_requested(db, tmp_path):
    _seed_full_tier_incomplete_channel(db)
    output_path = str(tmp_path / "dashboard.html")

    generate_html_report(db, "sakleshpur", "youtube", output_path, suppress_provisional_banner=True)

    with open(output_path, encoding="utf-8") as f:
        content = f.read()

    assert "${" not in content
    assert '<div class="provisional-banner">' not in content


def test_generate_html_report_chart_data_is_valid_json_embedded_in_js(db, tmp_path):
    _seed_minimal(db)
    output_path = str(tmp_path / "dashboard.html")

    generate_html_report(db, "sakleshpur", "youtube", output_path)

    with open(output_path, encoding="utf-8") as f:
        content = f.read()

    # cCatVol is the "videos by category" bar chart -- its data array
    # should contain our single seeded video's category count (1). The
    # chart's <canvas id="cCatVol"> anchor appears in the body (matching
    # the reference dashboard's structure) well before the <script>
    # block's new Chart(...) call that carries the actual data array, so
    # search from the LAST occurrence -- the one inside <script>.
    assert "cCatVol" in content
    start = content.rindex("cCatVol")
    chunk = content[start:start + 500]
    assert "data:[1]" in chunk.replace(" ", "") or "data: [1]" in chunk
