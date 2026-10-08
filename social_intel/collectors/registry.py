"""
Platform registry — the ONE place that maps a platform name to its
collector class. The pipeline stays platform-agnostic so a new platform
can be added by writing collectors/<platform>.py implementing
PlatformCollector and adding one branch here. Today only YouTube is
supported.

Imports are deferred (inside get_collector_class) rather than at module
load time, so importing this registry doesn't pull in a platform's SDK
until that platform is actually requested.
"""

from social_intel.collectors.base import PlatformCollector

SUPPORTED_PLATFORMS = ["youtube"]


def get_collector_class(platform: str) -> type[PlatformCollector]:
    if platform == "youtube":
        from social_intel.collectors.youtube import YouTubeCollector
        return YouTubeCollector
    raise ValueError(
        f"Unknown platform '{platform}'. Supported: {SUPPORTED_PLATFORMS}. "
        f"To add a new one: write collectors/<platform>.py implementing "
        f"PlatformCollector, then add it here."
    )


def build_collector(platform: str) -> PlatformCollector:
    return get_collector_class(platform)()
