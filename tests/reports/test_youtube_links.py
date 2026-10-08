from social_intel.reports.youtube_links import channel_url, video_url


def test_channel_url_strips_platform_prefix():
    assert channel_url("youtube:UCRHvqJJjdl-x4DeJgNhiOOw") == \
        "https://www.youtube.com/channel/UCRHvqJJjdl-x4DeJgNhiOOw"


def test_channel_url_handles_bare_id_without_prefix():
    assert channel_url("UCRHvqJJjdl-x4DeJgNhiOOw") == \
        "https://www.youtube.com/channel/UCRHvqJJjdl-x4DeJgNhiOOw"


def test_video_url():
    assert video_url("LB4bjFgUbYA") == "https://www.youtube.com/watch?v=LB4bjFgUbYA"
