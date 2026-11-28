"""Official, permission-gated social platform collectors."""

from .base import CollectionBatch, CollectorError, CollectorUnavailable
from .facebook import FacebookCollector
from .instagram import InstagramCollector
from .tiktok import TikTokResearchCollector


COLLECTORS = {
    "facebook": FacebookCollector,
    "instagram": InstagramCollector,
    "tiktok": TikTokResearchCollector,
}


def get_collector(platform):
    collector_class = COLLECTORS.get(platform)
    if collector_class is None:
        raise CollectorUnavailable("Select Facebook, Instagram, or TikTok.")
    return collector_class()


def platform_capabilities():
    return [collector_class().capability() for collector_class in COLLECTORS.values()]


__all__ = [
    "CollectionBatch",
    "CollectorError",
    "CollectorUnavailable",
    "get_collector",
    "platform_capabilities",
]
