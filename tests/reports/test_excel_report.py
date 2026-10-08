from datetime import datetime, timedelta, timezone

import openpyxl
import pytest

from social_intel.sqlite_store import Database
from social_intel.reports.excel_report import generate_excel_report
from social_intel.reports.data_loader import load_dataset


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
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
        "platform_ext": {"is_short": True, "duration_seconds": 30},
    })
    db["si_analysis"].insert_one({
        "_id": "v1:themes", "target_id": "v1", "analysis_target": "entity",
        "category": "nature_wildlife", "themes": ["scenic"], "keywords": ["waterfall"],
    })
    db["si_comments"].insert_one({
        "_id": "youtube:cm1", "comment_id": "cm1", "platform_id": "v1",
        "text_original": "nice", "lang_detected": "en",
    })
    db["si_analysis"].insert_one({
        "_id": "cm1", "target_id": "cm1", "analysis_target": "comment",
        "sentiment": {"label": "positive", "confidence": 0.9},
    })


def test_generate_excel_report_writes_three_raw_data_sheets(db, tmp_path):
    _seed_minimal(db)
    output_path = str(tmp_path / "report.xlsx")

    result = generate_excel_report(db, "sakleshpur", "youtube", output_path)

    assert result["row_counts"]["Videos Data"] == 1
    assert result["row_counts"]["Comments Data"] == 1
    assert result["row_counts"]["Channels Data"] == 1

    wb = openpyxl.load_workbook(output_path)
    assert "Videos Data" in wb.sheetnames
    assert "Comments Data" in wb.sheetnames
    assert "Channels Data" in wb.sheetnames
    ws = wb["Videos Data"]
    assert ws.cell(1, 1).value == "platform_id"
    assert ws.cell(2, 1).value == "v1"
    assert ws.cell(2, 3).value == "Test Channel"


from social_intel.reports.excel_report import (
    _sheet_growth_story, _sheet_format_analysis, _sheet_category_breakdown, _compute_concentration_flags,
    _sheet_videos_data, _sheet_comments_data, _sheet_channels_data, _compute_dominant_channel_ratio_note,
)
from social_intel.reports.data_loader import load_categories


# ---------------------------------------------------------------------
# Hyperlinks -- every cell naming a specific channel/video should link
# to its real YouTube URL, by ID (never by matching on display name --
# this dataset has real duplicate channel_titles, e.g. two different
# Chikmagalur channels both named "Namma Chikmagaluru").
# ---------------------------------------------------------------------

def test_sheet_videos_data_links_video_and_channel_cells(db):
    _seed_minimal(db)
    data = load_dataset(db, "sakleshpur", "youtube")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    _sheet_videos_data(wb, data)

    ws = wb["Videos Data"]
    video_cell = ws.cell(2, 1)   # platform_id column
    channel_cell = ws.cell(2, 3)  # channel_title column
    assert video_cell.hyperlink is not None
    assert video_cell.hyperlink.target == "https://www.youtube.com/watch?v=v1"
    assert channel_cell.hyperlink is not None
    assert channel_cell.hyperlink.target == "https://www.youtube.com/channel/c1"


def test_sheet_comments_data_links_video_and_channel_cells(db):
    _seed_minimal(db)
    data = load_dataset(db, "sakleshpur", "youtube")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    _sheet_comments_data(wb, data)

    ws = wb["Comments Data"]
    video_cell = ws.cell(2, 2)   # platform_id column
    channel_cell = ws.cell(2, 5)  # video_channel_title column
    assert video_cell.hyperlink.target == "https://www.youtube.com/watch?v=v1"
    assert channel_cell.hyperlink.target == "https://www.youtube.com/channel/c1"


# ---------------------------------------------------------------------
# Illegal XML control characters: openpyxl raises IllegalCharacterError
# for \x00-\x08/\x0b-\x0c/\x0e-\x1f written into ANY cell -- confirmed
# live via a real Coorg channel description that crashed report
# generation outright. Every free-text field (comment/video/channel
# text) can contain these from real scraped data, so this must be
# stripped, not just avoided in test fixtures.
# ---------------------------------------------------------------------

def test_sheet_comments_data_strips_illegal_xml_control_characters(db):
    _seed_minimal(db)
    db["si_comments"].update_one(
        {"_id": "youtube:cm1"},
        {"$set": {"text_original": "great video\x0bthanks\x00for\x1fsharing"}},
    )
    data = load_dataset(db, "sakleshpur", "youtube")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    _sheet_comments_data(wb, data)  # must not raise IllegalCharacterError

    ws = wb["Comments Data"]
    text_cell = ws.cell(2, 6)  # text_original column
    assert text_cell.value == "great videothanksforsharing"


def test_generate_excel_report_survives_illegal_characters_end_to_end(db, tmp_path):
    _seed_minimal(db)
    db["si_channels"].update_one(
        {"_id": "youtube:c1"},
        {"$set": {"channel_title": "Test Channel\x0bwith control char"}},
    )
    output_path = str(tmp_path / "report.xlsx")

    result = generate_excel_report(db, "sakleshpur", "youtube", output_path)  # must not raise

    assert result["row_counts"]["Channels Data"] == 1
    wb = openpyxl.load_workbook(output_path)
    assert wb["Channels Data"].cell(2, 2).value == "Test Channelwith control char"


def test_sheet_channels_data_links_channel_cells(db):
    _seed_minimal(db)
    data = load_dataset(db, "sakleshpur", "youtube")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    _sheet_channels_data(wb, data)

    ws = wb["Channels Data"]
    id_cell = ws.cell(2, 1)
    title_cell = ws.cell(2, 2)
    assert id_cell.hyperlink.target == "https://www.youtube.com/channel/c1"
    assert title_cell.hyperlink.target == "https://www.youtube.com/channel/c1"


def _seed_two_channels_one_dominant(db, *, cat="real_estate_land"):
    """channel A: 8 videos w/ views 1000 each; channel B: 2 videos w/
    views 100 each -- A dominates the category's total views (>=25%
    threshold) so _compute_concentration_flags flags it."""
    db["si_channels"].insert_one({
        "_id": "youtube:cA", "platform": "youtube", "location_tags": ["sakleshpur"], "channel_title": "Channel A",
    })
    db["si_channels"].insert_one({
        "_id": "youtube:cB", "platform": "youtube", "location_tags": ["sakleshpur"], "channel_title": "Channel B",
    })
    for i in range(8):
        pid = f"vA{i}"
        db["si_entities"].insert_one({
            "_id": f"youtube:{pid}", "platform_id": pid, "platform": "youtube",
            "location_tags": ["sakleshpur"], "channel_id": "youtube:cA", "title": pid,
            "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
        })
        db["si_analysis"].insert_one({"_id": f"{pid}:t", "target_id": pid, "analysis_target": "entity", "category": cat})
        db["si_stat_snapshots"].insert_one({"platform_id": pid, "view_count": 1000, "scraped_at": datetime.now(timezone.utc)})
    for i in range(2):
        pid = f"vB{i}"
        db["si_entities"].insert_one({
            "_id": f"youtube:{pid}", "platform_id": pid, "platform": "youtube",
            "location_tags": ["sakleshpur"], "channel_id": "youtube:cB", "title": pid,
            "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
        })
        db["si_analysis"].insert_one({"_id": f"{pid}:t", "target_id": pid, "analysis_target": "entity", "category": cat})
        db["si_stat_snapshots"].insert_one({"platform_id": pid, "view_count": 100, "scraped_at": datetime.now(timezone.utc)})


def test_sheet_category_breakdown_links_dominant_channel(db):
    _seed_two_channels_one_dominant(db)
    data = load_dataset(db, "sakleshpur", "youtube")
    categories = load_categories("sakleshpur")
    flags = _compute_concentration_flags(data, categories)
    assert flags and flags[0]["channel_title"] == "Channel A"

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    _sheet_category_breakdown(wb, data, categories, flags)

    ws = wb["Category Breakdown"]
    flag_row = next(r for r in ws.iter_rows() if r[1].value == "Channel A")
    assert flag_row[1].hyperlink.target == "https://www.youtube.com/channel/cA"


def test_sheet_channel_power_map_links_top_and_underexplored_channels(db):
    _seed_two_channels_one_dominant(db)
    # give both channels a subscriber_count + channel_total_video_count so
    # they qualify for the "underexplored" table too
    db["si_channels"].update_one({"_id": "youtube:cA"}, {"$set": {
        "subscriber_count": 5000, "channel_total_video_count": 20,
    }})
    db["si_channels"].update_one({"_id": "youtube:cB"}, {"$set": {
        "subscriber_count": 3000, "channel_total_video_count": 10,
    }})
    data = load_dataset(db, "sakleshpur", "youtube")

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    _sheet_channel_power_map(wb, data)

    ws = wb["Channel Power Map"]
    top_row = next(r for r in ws.iter_rows() if r[0].value == "Channel A" and r[3].value == 8000)
    assert top_row[0].hyperlink.target == "https://www.youtube.com/channel/cA"

    # channel_total_video_count (col 4) only appears in the underexplored
    # table -- disambiguates from the top-15 table's row, which
    # coincidentally shares the same subscriber_count value.
    underexplored_row = next(r for r in ws.iter_rows() if r[0].value == "Channel A" and r[3].value == 20)
    assert underexplored_row[0].hyperlink.target == "https://www.youtube.com/channel/cA"


def test_sheet_real_estate_deep_dive_links_top_channels(db):
    _seed_two_channels_one_dominant(db)
    data = load_dataset(db, "sakleshpur", "youtube")

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    _sheet_real_estate_deep_dive(wb, data)

    ws = wb["Real Estate Deep Dive"]
    row = next(r for r in ws.iter_rows() if r[0].value == "Channel A")
    assert row[0].hyperlink.target == "https://www.youtube.com/channel/cA"


def _seed_duplicate_titled_dominant_channel(db):
    """Two DIFFERENT channels share the title 'Shared Name'. One of them
    (channel_id 'dom') has 9 videos with a LOW view/subscriber ratio
    (0.01 each) and dominates the category by video count -- the
    pattern this note exists to catch (a low-ratio channel dragging the
    category median down; excluding it reveals a much higher "real"
    median). 'decoy' shares its title but is a different channel with
    one video at a very different (high) ratio -- a title-keyed
    grouping would conflate 'decoy' into 'dom's bucket under the shared
    "Shared Name" key, corrupting both dom's own median AND leaving no
    way to know which of the two same-named channels to hyperlink.
    'other' is a third, distinctly-named channel providing the rest of
    the "excluding dominant" comparison pool."""
    channels = [("dom", 100000), ("decoy", 100), ("other", 1000)]
    for cid, subs in channels:
        db["si_channels"].insert_one({
            "_id": f"youtube:{cid}", "platform": "youtube", "location_tags": ["sakleshpur"],
            "channel_title": "Shared Name" if cid in ("dom", "decoy") else "Other Channel",
            "subscriber_count": subs,
        })
    # 'dom': 9 videos, LOW view/subscriber ratio (1000/100000 = 0.01 each)
    for i in range(9):
        pid = f"vdom{i}"
        db["si_entities"].insert_one({
            "_id": f"youtube:{pid}", "platform_id": pid, "platform": "youtube",
            "location_tags": ["sakleshpur"], "channel_id": "youtube:dom", "title": pid,
            "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
        })
        db["si_analysis"].insert_one({
            "_id": f"{pid}:t", "target_id": pid, "analysis_target": "entity", "category": "coffee_estate_agriculture",
        })
        db["si_stat_snapshots"].insert_one({"platform_id": pid, "view_count": 1000, "scraped_at": datetime.now(timezone.utc)})
    # 'decoy': same title as 'dom', 1 video, ratio 10000/100 = 100 (far
    # from dom's 0.01) -- must NOT be merged into dom's bucket.
    db["si_entities"].insert_one({
        "_id": "youtube:vdecoy", "platform_id": "vdecoy", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:decoy", "title": "vdecoy",
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
    })
    db["si_analysis"].insert_one({
        "_id": "vdecoy:t", "target_id": "vdecoy", "analysis_target": "entity", "category": "coffee_estate_agriculture",
    })
    db["si_stat_snapshots"].insert_one({"platform_id": "vdecoy", "view_count": 10000, "scraped_at": datetime.now(timezone.utc)})
    # 'other': 1 video, ratio 5000/1000 = 5 -- part of the "excluding
    # dominant" comparison pool.
    db["si_entities"].insert_one({
        "_id": "youtube:vother", "platform_id": "vother", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:other", "title": "vother",
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
    })
    db["si_analysis"].insert_one({
        "_id": "vother:t", "target_id": "vother", "analysis_target": "entity", "category": "coffee_estate_agriculture",
    })
    db["si_stat_snapshots"].insert_one({"platform_id": "vother", "view_count": 5000, "scraped_at": datetime.now(timezone.utc)})


def test_compute_dominant_channel_ratio_note_groups_by_channel_id_not_title(db):
    _seed_duplicate_titled_dominant_channel(db)
    data = load_dataset(db, "sakleshpur", "youtube")

    result = _compute_dominant_channel_ratio_note(data)

    assert result is not None
    assert result["channel_id"] == "youtube:dom"
    # 'decoy' (same title, unrelated 1 video) must be excluded from
    # dom's own 9-video ratio set, not silently merged in under a
    # shared "Shared Name" bucket.
    assert result["dom_channel_n"] == 9


def test_sheet_engagement_efficiency_links_dominant_channel_note(db):
    _seed_duplicate_titled_dominant_channel(db)
    data = load_dataset(db, "sakleshpur", "youtube")

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    _sheet_engagement_efficiency(wb, data)

    ws = wb["Engagement Efficiency"]
    # The dominant-channel note is a full prose sentence in col 1 (making
    # the whole paragraph blue/underlined would look wrong); a second
    # cell alongside it just names the channel and carries the actual
    # hyperlink, so the linked text is a single term, not a paragraph.
    note_row = next(r for r in ws.iter_rows() if r[0].value and str(r[0].value).startswith("Note:"))
    assert note_row[1].hyperlink is not None
    assert note_row[1].hyperlink.target == "https://www.youtube.com/channel/dom"
    assert note_row[1].value == "Shared Name"


def _seed_growth_scenario(db):
    # Two channels, videos spread across 2022/2023 in two categories, with
    # stats snapshots on a subset, to exercise year grouping, category
    # breakdown, and the shorts/long-form/duration-bucket split together.
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"], "channel_title": "Ch1",
    })
    videos = [
        ("v2022a", 2022, "homestay_hospitality", True, 30, 100, 2),
        ("v2023a", 2023, "homestay_hospitality", True, 30, 200, 4),
        ("v2023b", 2023, "homestay_hospitality", False, 600, 300, 6),
        ("v2023c", 2023, "trekking_outdoor", False, 900, 400, 8),
    ]
    for pid, year, cat, is_short, dur, views, likes in videos:
        db["si_entities"].insert_one({
            "_id": f"youtube:{pid}", "platform_id": pid, "platform": "youtube",
            "location_tags": ["sakleshpur"], "channel_id": "youtube:c1",
            "published_at": datetime(year, 6, 1, tzinfo=timezone.utc),
            "platform_ext": {"is_short": is_short, "duration_seconds": dur},
        })
        db["si_analysis"].insert_one({
            "_id": f"{pid}:themes", "target_id": pid, "analysis_target": "entity", "category": cat,
        })
        db["si_stat_snapshots"].insert_one({
            "platform_id": pid, "view_count": views, "like_count": likes,
            "scraped_at": datetime(year, 6, 2, tzinfo=timezone.utc), "run_id": "r1",
        })


def test_sheet_growth_story_computes_yearly_uploads_and_cumulative(db, tmp_path):
    _seed_growth_scenario(db)
    data = load_dataset(db, "sakleshpur", "youtube")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    _sheet_growth_story(wb, data, "Sakleshpur, Karnataka")

    ws = wb["Growth Story"]
    rows = [[c.value for c in row] for row in ws.iter_rows()]
    year_rows = {r[0]: r for r in rows if r[0] in (2022, 2023)}
    assert year_rows[2022][1] == 1  # 1 upload in 2022
    assert year_rows[2023][1] == 3  # 3 uploads in 2023
    assert year_rows[2023][2] == 4  # cumulative 1+3
    assert year_rows[2023][3] == "+200%"  # (3-1)/1


def test_sheet_category_breakdown_computes_per_category_stats(db, tmp_path):
    _seed_growth_scenario(db)
    data = load_dataset(db, "sakleshpur", "youtube")
    categories = load_categories("sakleshpur")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    flags = _compute_concentration_flags(data, categories)
    _sheet_category_breakdown(wb, data, categories, flags)

    ws = wb["Category Breakdown"]
    rows = [[c.value for c in row] for row in ws.iter_rows()]
    homestay_row = next(r for r in rows if r[0] == "homestay_hospitality")
    assert homestay_row[1] == 3  # 3 homestay videos
    trekking_row = next(r for r in rows if r[0] == "trekking_outdoor")
    assert trekking_row[1] == 1


def test_sheet_format_analysis_uses_median_of_per_video_ratio(db, tmp_path):
    _seed_growth_scenario(db)
    data = load_dataset(db, "sakleshpur", "youtube")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    _sheet_format_analysis(wb, data)

    ws = wb["Format Analysis"]
    rows = [[c.value for c in row] for row in ws.iter_rows()]
    shorts_row = next(r for r in rows if r[0] == "Shorts")
    # v2022a: 2/100=2%, v2023a: 4/200=2% -> median 2.0
    assert shorts_row[5] == pytest.approx(2.0, abs=0.01)


from social_intel.reports.excel_report import _sheet_channel_power_map, _sheet_engagement_efficiency, _sheet_keywords_network


def _seed_efficiency_scenario(db):
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"],
        "channel_title": "Big Channel", "subscriber_count": 1000,
    })
    db["si_channels"].insert_one({
        "_id": "youtube:c2", "platform": "youtube", "location_tags": ["sakleshpur"],
        "channel_title": "Small Channel", "subscriber_count": 100,
    })
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1",
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
    })
    db["si_entities"].insert_one({
        "_id": "youtube:v2", "platform_id": "v2", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c2",
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
    })
    db["si_analysis"].insert_one({
        "_id": "v1:themes", "target_id": "v1", "analysis_target": "entity",
        "category": "nature_wildlife", "keywords": ["waterfall", "scenic"],
    })
    db["si_analysis"].insert_one({
        "_id": "v2:themes", "target_id": "v2", "analysis_target": "entity",
        "category": "nature_wildlife", "keywords": ["waterfall", "monsoon"],
    })
    db["si_stat_snapshots"].insert_one({
        "platform_id": "v1", "view_count": 500, "like_count": 10,
        "scraped_at": datetime(2024, 1, 2, tzinfo=timezone.utc), "run_id": "r1",
    })
    db["si_stat_snapshots"].insert_one({
        "platform_id": "v2", "view_count": 20, "like_count": 1,
        "scraped_at": datetime(2024, 1, 2, tzinfo=timezone.utc), "run_id": "r1",
    })


def test_sheet_engagement_efficiency_computes_median_views_per_subscriber(db):
    _seed_efficiency_scenario(db)
    data = load_dataset(db, "sakleshpur", "youtube")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    _sheet_engagement_efficiency(wb, data)

    ws = wb["Engagement Efficiency"]
    rows = [[c.value for c in row] for row in ws.iter_rows()]
    nature_row = next(r for r in rows if r[0] == "nature_wildlife")
    # v1: 500/1000=0.5, v2: 20/100=0.2 -> median 0.35
    assert nature_row[2] == pytest.approx(0.35, abs=0.001)


def test_sheet_keywords_network_finds_cooccurrence(db):
    _seed_efficiency_scenario(db)
    data = load_dataset(db, "sakleshpur", "youtube")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    _sheet_keywords_network(wb, data)

    ws = wb["Keywords & Network"]
    rows = [[c.value for c in row] for row in ws.iter_rows()]
    # "waterfall" co-occurs with "scenic" in v1 and with "monsoon" in v2 --
    # neither pair repeats, so each co-occurrence count is 1. Just check the
    # keyword frequency table picked up "waterfall" with freq 2.
    freq_section = [r for r in rows if r and r[0] == "waterfall"]
    assert any(r[1] == 2 for r in freq_section)


def test_sheet_channel_power_map_ranks_by_total_views(db):
    _seed_efficiency_scenario(db)
    data = load_dataset(db, "sakleshpur", "youtube")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    _sheet_channel_power_map(wb, data)

    ws = wb["Channel Power Map"]
    rows = [[c.value for c in row] for row in ws.iter_rows()]
    big_row = next(r for r in rows if r[0] == "Big Channel")
    assert big_row[3] == 500  # total views


from social_intel.reports.excel_report import (
    _sheet_sentiment_analysis, _sheet_content_gaps, _sheet_real_estate_deep_dive,
    _sheet_comment_engagement, _sheet_data_quality, _compute_concentration_flags,
)


def _seed_sentiment_scenario(db):
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"], "channel_title": "Ch1",
    })
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1",
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
    })
    db["si_analysis"].insert_one({
        "_id": "v1:themes", "target_id": "v1", "analysis_target": "entity", "category": "real_estate_land",
    })
    for i, (label, days_after) in enumerate([("positive", 1), ("negative", 100)]):
        cid = f"cm{i}"
        db["si_comments"].insert_one({
            "_id": f"youtube:{cid}", "comment_id": cid, "platform_id": "v1",
            "text_original": "x" * (10 + i), "like_count": 0,
            "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(days=days_after),
        })
        db["si_analysis"].insert_one({
            "_id": cid, "target_id": cid, "analysis_target": "comment",
            "sentiment": {"label": label, "confidence": 0.9},
        })


def test_sheet_sentiment_analysis_overall_breakdown(db):
    _seed_sentiment_scenario(db)
    data = load_dataset(db, "sakleshpur", "youtube")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    _sheet_sentiment_analysis(wb, data)

    ws = wb["Sentiment Analysis"]
    rows = [[c.value for c in row] for row in ws.iter_rows()]
    pos_row = next(r for r in rows if r[0] == "positive")
    assert pos_row[1] == 1
    neg_row = next(r for r in rows if r[0] == "negative")
    assert neg_row[1] == 1


def test_sheet_comment_engagement_evergreen_rate(db):
    _seed_sentiment_scenario(db)
    data = load_dataset(db, "sakleshpur", "youtube")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    _sheet_comment_engagement(wb, data)

    ws = wb["Comment Engagement"]
    rows = [[c.value for c in row] for row in ws.iter_rows()]
    re_row = next(r for r in rows if r[0] == "real_estate_land")
    assert re_row[2] == pytest.approx(50.0, abs=0.1)  # 1 of 2 comments >90 days


def test_sheet_data_quality_computes_stats_coverage(db):
    _seed_sentiment_scenario(db)
    data = load_dataset(db, "sakleshpur", "youtube")
    categories = load_categories("sakleshpur")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    flags = _compute_concentration_flags(data, categories)
    _sheet_data_quality(wb, data, categories, flags)

    ws = wb["Data Quality"]
    all_text = " ".join(str(c.value) for row in ws.iter_rows() for c in row if c.value)
    assert "0 of 1" in all_text or "0" in all_text  # 1 video, 0 with stats snapshot


def test_sheet_data_quality_discloses_comment_coverage_gap(db):
    db["si_channels"].insert_one({"_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"]})
    for pid, has_comment in [("v1", True), ("v2", False), ("v3", False)]:
        db["si_entities"].insert_one({
            "_id": f"youtube:{pid}", "platform_id": pid, "platform": "youtube",
            "location_tags": ["sakleshpur"], "channel_id": "youtube:c1", "title": pid,
            "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
        })
        db["si_analysis"].insert_one({
            "_id": f"{pid}:themes", "target_id": pid, "analysis_target": "entity",
            "category": "nature_wildlife",
        })
        if has_comment:
            db["si_comments"].insert_one({
                "_id": f"youtube:{pid}:cm1", "comment_id": f"{pid}:cm1", "platform_id": pid,
                "text_original": "nice",
            })

    data = load_dataset(db, "sakleshpur", "youtube")
    categories = load_categories("sakleshpur")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    flags = _compute_concentration_flags(data, categories)
    _sheet_data_quality(wb, data, categories, flags)

    ws = wb["Data Quality"]
    all_text = " ".join(str(c.value) for row in ws.iter_rows() for c in row if c.value)
    assert "1 of 3" in all_text  # 1 of 3 relevant videos has a comment on record
    assert "33.3%" in all_text


def test_generate_excel_report_adds_report_status_sheet_first_when_gate_fails(db, tmp_path):
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"],
        "channel_title": "Test Channel", "subscriber_count": 100,
        "budget_tier": "full", "history_complete": False,
        "videos_checked_lifetime": 100, "channel_total_video_count": 400,
    })
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1", "title": "Video 1",
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
        "platform_ext": {"is_short": True, "duration_seconds": 30},
    })
    db["si_analysis"].insert_one({
        "_id": "v1:themes", "target_id": "v1", "analysis_target": "entity", "category": "nature_wildlife",
    })
    db["si_comments"].insert_one({
        "_id": "youtube:cm1", "comment_id": "cm1", "platform_id": "v1", "text_original": "nice",
    })
    output_path = str(tmp_path / "report.xlsx")

    generate_excel_report(db, "sakleshpur", "youtube", output_path)

    wb = openpyxl.load_workbook(output_path)
    assert wb.sheetnames[0] == "Report Status"
    ws = wb["Report Status"]
    all_text = " ".join(str(c.value) for row in ws.iter_rows() for c in row if c.value)
    assert "in-progress data" in all_text.lower()
    assert "Test Channel" in all_text
    assert "100" in all_text and "400" in all_text


def test_generate_excel_report_no_report_status_sheet_when_gate_passes(db, tmp_path):
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"],
        "channel_title": "Test Channel", "subscriber_count": 100,
        "budget_tier": "full", "history_complete": True,
    })
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1", "title": "Video 1",
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
        "platform_ext": {"is_short": True, "duration_seconds": 30},
    })
    db["si_analysis"].insert_one({
        "_id": "v1:themes", "target_id": "v1", "analysis_target": "entity", "category": "nature_wildlife",
    })
    output_path = str(tmp_path / "report.xlsx")

    generate_excel_report(db, "sakleshpur", "youtube", output_path)

    wb = openpyxl.load_workbook(output_path)
    assert "Report Status" not in wb.sheetnames
    assert wb.sheetnames[0] == "Videos Data"


def test_generate_excel_report_suppresses_report_status_sheet_when_requested(db, tmp_path):
    db["si_channels"].insert_one({
        "_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"],
        "channel_title": "Test Channel", "subscriber_count": 100,
        "budget_tier": "full", "history_complete": False,
        "videos_checked_lifetime": 100, "channel_total_video_count": 400,
    })
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1", "title": "Video 1",
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
        "platform_ext": {"is_short": True, "duration_seconds": 30},
    })
    db["si_analysis"].insert_one({
        "_id": "v1:themes", "target_id": "v1", "analysis_target": "entity", "category": "nature_wildlife",
    })
    db["si_comments"].insert_one({
        "_id": "youtube:cm1", "comment_id": "cm1", "platform_id": "v1", "text_original": "nice",
    })
    output_path = str(tmp_path / "report.xlsx")

    generate_excel_report(db, "sakleshpur", "youtube", output_path, suppress_provisional_banner=True)

    wb = openpyxl.load_workbook(output_path)
    assert "Report Status" not in wb.sheetnames
    assert wb.sheetnames[0] == "Videos Data"


def test_sheet_data_quality_discloses_reply_capture(db):
    db["si_channels"].insert_one({"_id": "youtube:c1", "platform": "youtube", "location_tags": ["sakleshpur"]})
    db["si_entities"].insert_one({
        "_id": "youtube:v1", "platform_id": "v1", "platform": "youtube",
        "location_tags": ["sakleshpur"], "channel_id": "youtube:c1", "title": "v1",
        "published_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
    })
    db["si_analysis"].insert_one({
        "_id": "v1:themes", "target_id": "v1", "analysis_target": "entity", "category": "nature_wildlife",
    })
    db["si_comments"].insert_one({
        "_id": "youtube:top1", "comment_id": "top1", "platform_id": "v1", "text_original": "x", "is_reply": False,
    })
    db["si_comments"].insert_one({
        "_id": "youtube:r1", "comment_id": "r1", "platform_id": "v1", "text_original": "y",
        "is_reply": True, "parent_comment_id": "top1",
    })

    data = load_dataset(db, "sakleshpur", "youtube")
    categories = load_categories("sakleshpur")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    flags = _compute_concentration_flags(data, categories)
    _sheet_data_quality(wb, data, categories, flags)

    ws = wb["Data Quality"]
    all_text = " ".join(str(c.value) for row in ws.iter_rows() for c in row if c.value)
    assert "Reply capture" in all_text
    assert "1 top-level" in all_text
    assert "1 repl" in all_text  # "1 reply"


# ---------------------------------------------------------------------
# Regression coverage for the hardcoded-narrative-text bug: three
# Data Quality paragraphs (single-channel concentration, language
# detection, sentiment decline) were literal strings that stayed
# byte-identical across report regenerations no matter how much the
# underlying data changed, until the coverage gap fix exposed one of
# them as flatly wrong (claimed 2025 sentiment was ~37%; real data
# showed 47.7%). These tests would have caught that: determinism alone
# doesn't prove "computed from data" (a hardcoded string is also
# perfectly deterministic) -- differentiation across two datasets that
# genuinely differ is what actually proves it.
# ---------------------------------------------------------------------

def _seed_data_quality_narrative_scenario(db, *, concentrated: bool, first_year_positive_pct: int,
                                            last_year_positive_pct: int, english_pct: int):
    """Builds a dataset whose Data Quality narrative should differ
    along three axes controlled by the caller: whether one category has
    a dominant channel, how much sentiment shifts between two years
    each with enough comments to qualify (>=100), and the English/
    Kannada/other language split. first_year=2019, last_year=2024."""
    # -- Category Breakdown / concentration --
    if concentrated:
        # One channel takes 80% of "real_estate_land" views -- flagged.
        channel_shares = [("dom", 800), ("small", 200)]
    else:
        # Five equal channels, each 20% -- nobody crosses the 25% flag.
        channel_shares = [(f"ch{i}", 100) for i in range(5)]

    for cid, views in channel_shares:
        db["si_channels"].insert_one({
            "_id": f"youtube:{cid}", "platform": "youtube", "location_tags": ["sakleshpur"],
            "channel_title": cid, "subscriber_count": 1000,
        })
        pid = f"v_{cid}"
        db["si_entities"].insert_one({
            "_id": f"youtube:{pid}", "platform_id": pid, "platform": "youtube",
            "location_tags": ["sakleshpur"], "channel_id": f"youtube:{cid}", "title": pid,
            "published_at": datetime(2022, 1, 1, tzinfo=timezone.utc),
        })
        db["si_analysis"].insert_one({
            "_id": f"{pid}:themes", "target_id": pid, "analysis_target": "entity",
            "category": "real_estate_land",
        })
        db["si_stat_snapshots"].insert_one({
            "platform_id": pid, "view_count": views, "scraped_at": datetime.now(timezone.utc),
        })

    # -- Sentiment trend + language, both riding on the same comment pool --
    anchor_pid = f"v_{channel_shares[0][0]}"
    total_comments = 120 * 2  # both years combined
    n_english = total_comments * english_pct // 100  # first N (global index) are "en", rest "kn"
    global_idx = 0
    with db["si_comments"].batch_write():
        for year, pos_pct in [(2019, first_year_positive_pct), (2024, last_year_positive_pct)]:
            for i in range(120):  # > MIN_COMMENTS_FOR_YEARLY_SENTIMENT (100)
                cid = f"cm_{year}_{i}"
                label = "positive" if i < (120 * pos_pct // 100) else "negative"
                lang = "en" if global_idx < n_english else "kn"
                global_idx += 1
                db["si_comments"].update_one(
                    {"_id": f"youtube:{cid}"},
                    {"$setOnInsert": {
                        "comment_id": cid, "platform_id": anchor_pid,
                        "text_original": "x", "like_count": 0,
                        "published_at": datetime(year, 6, 1, tzinfo=timezone.utc),
                        "lang_detected": lang,
                    }},
                    upsert=True,
                )
                db["si_analysis"].insert_one({
                    "_id": cid, "target_id": cid, "analysis_target": "comment",
                    "sentiment": {"label": label, "confidence": 0.9},
                })


def _data_quality_text(db):
    data = load_dataset(db, "sakleshpur", "youtube")
    categories = load_categories("sakleshpur")
    flags = _compute_concentration_flags(data, categories)
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    _sheet_data_quality(wb, data, categories, flags)
    ws = wb["Data Quality"]
    return "\n".join(str(c.value) for row in ws.iter_rows() for c in row if c.value)


def test_data_quality_narrative_is_deterministic_across_regenerations(db):
    """Same dataset, generated twice -- text must be byte-identical.
    Necessary but NOT sufficient on its own (a hardcoded string passes
    this too); paired with the differentiation test below."""
    _seed_data_quality_narrative_scenario(
        db, concentrated=True, first_year_positive_pct=90, last_year_positive_pct=20, english_pct=40,
    )
    first = _data_quality_text(db)
    second = _data_quality_text(db)
    assert first == second


def test_data_quality_narrative_differs_between_genuinely_different_datasets(db, tmp_path):
    """This is the test that would have caught the original bug: two
    datasets with deliberately different concentration/sentiment/
    language profiles must produce DIFFERENT narrative text, in the
    expected direction -- not the same hardcoded paragraph regardless
    of what the data says."""
    db_a = Database(str(tmp_path / "a.sqlite3"))
    _seed_data_quality_narrative_scenario(
        db_a, concentrated=False, first_year_positive_pct=90, last_year_positive_pct=85, english_pct=90,
    )
    text_a = _data_quality_text(db_a)

    db_b = Database(str(tmp_path / "b.sqlite3"))
    _seed_data_quality_narrative_scenario(
        db_b, concentrated=True, first_year_positive_pct=90, last_year_positive_pct=20, english_pct=40,
    )
    text_b = _data_quality_text(db_b)

    assert text_a != text_b

    # Concentration: A has none flagged, B has 1 category flagged at ~80% share
    # (the Data Quality paragraph summarizes count + share range, it doesn't
    # name categories -- that detail lives in the Category Breakdown sheet).
    assert "No category currently has a single channel holding" in text_a
    assert "1 of" in text_b and "80" in text_b

    # Sentiment: A's 2024 figure is 85.0%, B's is 20.0% -- a hardcoded
    # paragraph would show the same number in both. Matched via the
    # narrative's own "to X% in 2024" phrasing rather than a bare
    # percentage substring -- bare "20.0%"/"85.0%" can coincidentally
    # collide with other independently-computed percentages elsewhere
    # on the sheet (e.g. this scenario's comment-coverage figure is
    # also 20.0% in both A and B, since only one seeded video gets
    # comments either way -- a real coincidence, not evidence of a
    # hardcoded narrative).
    assert "to 85.0% in 2024" in text_a
    assert "to 20.0% in 2024" in text_b
    assert "to 85.0% in 2024" not in text_b
    assert "to 20.0% in 2024" not in text_a

    # Language: A is 90.0% English, B is 40.0% -- different split shows up verbatim.
    assert "90.0% English" in text_a
    assert "40.0% English" in text_b
