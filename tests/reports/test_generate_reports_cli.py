import os
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from social_intel.sqlite_store import Database


@pytest.fixture
def seeded_db_path(tmp_path):
    db_path = str(tmp_path / "test.sqlite3")
    db = Database(db_path)
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["testloc"],
        "channel_title": "Test Channel", "subscriber_count": 100,
    })
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["testloc"], "channel_id": "youtube:c1", "title": "Video 1",
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
    })
    return db_path


def test_cli_reports_missing_location_clearly(tmp_path, monkeypatch):
    empty_db_path = str(tmp_path / "empty.sqlite3")
    Database(empty_db_path)  # creates the file, no data

    result = subprocess.run(
        [sys.executable, "scripts/generate_reports.py", "--location", "nowhere", "--platform", "youtube",
         "--output-dir", str(tmp_path / "out")],
        capture_output=True, text=True, cwd=".",
        env={**os.environ, "SOCIAL_INTEL_DB_PATH": empty_db_path, "PYTHONPATH": "."},
    )

    assert "No data found" in result.stdout
    assert result.returncode == 1


def _seed_incomplete_full_tier_channel(db_path):
    db = Database(db_path)
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"],
        "channel_title": "Incomplete Channel", "budget_tier": "full", "history_complete": False,
        "videos_checked_lifetime": 1505, "channel_total_video_count": 3904,
    })
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1", "title": "Video 1",
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
    })
    return db


def test_cli_blocks_report_generation_when_full_tier_channel_incomplete(tmp_path):
    db_path = str(tmp_path / "gated.sqlite3")
    _seed_incomplete_full_tier_channel(db_path)

    result = subprocess.run(
        [sys.executable, "scripts/generate_reports.py", "--location", "sakleshpur", "--platform", "youtube",
         "--output-dir", str(tmp_path / "out")],
        capture_output=True, text=True, cwd=".",
        env={**os.environ, "SOCIAL_INTEL_DB_PATH": db_path, "PYTHONPATH": "."},
    )

    assert result.returncode == 1
    assert "Incomplete Channel" in result.stdout
    assert "38.6" in result.stdout  # pct_complete: 1505/3904
    assert "--force" in result.stdout
    assert not (tmp_path / "out" / "sakleshpur_youtube_report.xlsx").exists()


def test_cli_force_flag_bypasses_gate(tmp_path):
    db_path = str(tmp_path / "gated.sqlite3")
    _seed_incomplete_full_tier_channel(db_path)

    result = subprocess.run(
        [sys.executable, "scripts/generate_reports.py", "--location", "sakleshpur", "--platform", "youtube",
         "--output-dir", str(tmp_path / "out"), "--force"],
        capture_output=True, text=True, cwd=".",
        env={**os.environ, "SOCIAL_INTEL_DB_PATH": db_path, "PYTHONPATH": "."},
    )

    assert result.returncode == 0
    assert "WARNING" in result.stdout
    assert (tmp_path / "out" / "sakleshpur_youtube_report.xlsx").exists()


def test_cli_force_flag_suppresses_provisional_banner_in_output(tmp_path):
    db_path = str(tmp_path / "gated.sqlite3")
    _seed_incomplete_full_tier_channel(db_path)

    result = subprocess.run(
        [sys.executable, "scripts/generate_reports.py", "--location", "sakleshpur", "--platform", "youtube",
         "--output-dir", str(tmp_path / "out"), "--force"],
        capture_output=True, text=True, cwd=".",
        env={**os.environ, "SOCIAL_INTEL_DB_PATH": db_path, "PYTHONPATH": "."},
    )

    assert result.returncode == 0
    import openpyxl
    wb = openpyxl.load_workbook(str(tmp_path / "out" / "sakleshpur_youtube_report.xlsx"))
    assert "Report Status" not in wb.sheetnames
    with open(tmp_path / "out" / "sakleshpur_youtube_dashboard.html", encoding="utf-8") as f:
        html = f.read()
    assert '<div class="provisional-banner">' not in html


def test_cli_proceeds_normally_when_gate_passes(tmp_path):
    db_path = str(tmp_path / "clean.sqlite3")
    db = Database(db_path)
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"],
        "channel_title": "Complete Channel", "budget_tier": "full", "history_complete": True,
    })
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1", "title": "Video 1",
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
    })

    result = subprocess.run(
        [sys.executable, "scripts/generate_reports.py", "--location", "sakleshpur", "--platform", "youtube",
         "--output-dir", str(tmp_path / "out")],
        capture_output=True, text=True, cwd=".",
        env={**os.environ, "SOCIAL_INTEL_DB_PATH": db_path, "PYTHONPATH": "."},
    )

    assert result.returncode == 0
    assert (tmp_path / "out" / "sakleshpur_youtube_report.xlsx").exists()


def test_cli_timeseries_report_writes_separate_files_and_leaves_standard_names_alone(tmp_path):
    db_path = str(tmp_path / "ts.sqlite3")
    db = Database(db_path)
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["auroville"], "channel_title": "Chan One",
        "budget_tier": "full", "history_complete": True,
    })
    for i, ts in enumerate(["2023-01-10T00:00:00Z", "2024-03-02T00:00:00Z"]):
        db["si_entities"].insert_one({
            "_id": f"youtube:v{i}", "platform_id": f"v{i}", "platform": "youtube",
            "location_tags": ["auroville"], "channel_id": "youtube:c1", "title": f"Video {i}",
            "published_at": ts,
        })
        db["si_stat_snapshots"].insert_one({
            "platform_id": f"v{i}", "scraped_at": datetime(2026, 10, 3, tzinfo=timezone.utc),
            "view_count": 100, "like_count": 5, "comment_count": 2,
        })
    db["si_comments"].insert_one({
        "_id": "youtube:k1", "platform": "youtube", "platform_id": "v0", "comment_id": "k1",
        "published_at": "2023-02-01T00:00:00Z", "is_reply": False,
    })
    out = tmp_path / "out"

    result = subprocess.run(
        [sys.executable, "scripts/generate_reports.py", "--location", "auroville", "--platform", "youtube",
         "--report-type", "timeseries", "--monthly-from", "2023", "--output-dir", str(out)],
        capture_output=True, text=True, cwd=".",
        env={**os.environ, "SOCIAL_INTEL_DB_PATH": db_path, "PYTHONPATH": "."},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert (out / "auroville_youtube_timeseries_report.xlsx").exists()
    assert (out / "auroville_youtube_timeseries_dashboard.html").exists()
    assert not (out / "auroville_youtube_report.xlsx").exists()
    assert not (out / "auroville_youtube_dashboard.html").exists()

    import openpyxl
    wb = openpyxl.load_workbook(out / "auroville_youtube_timeseries_report.xlsx")
    assert wb.sheetnames == ["Summary", "Yearly", "Monthly", "Category by Year", "Category by Month"]
    yearly = {row[0].replace(" (partial)", ""): row for row in wb["Yearly"].iter_rows(min_row=2, values_only=True)}
    assert yearly["2023"][1] == 1 and yearly["2023"][10] == 1  # 1 video, 1 comment posted
    assert "Sentiment" not in "".join(wb.sheetnames)
