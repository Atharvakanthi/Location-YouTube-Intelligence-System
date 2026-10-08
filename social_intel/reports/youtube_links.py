"""
YouTube URL resolution for report hyperlinks. Never hardcode a URL --
always derive it from the channel_id/platform_id already in the data,
same discipline the manually-built report/dashboard used.
"""


def channel_url(channel_id: str) -> str:
    """channel_id is stored as 'youtube:UCxxxx' (the si_channels._id /
    si_entities.channel_id format) -- strip the platform prefix."""
    bare = channel_id.split(":", 1)[1] if ":" in channel_id else channel_id
    return f"https://www.youtube.com/channel/{bare}"


def video_url(platform_id: str) -> str:
    return f"https://www.youtube.com/watch?v={platform_id}"
