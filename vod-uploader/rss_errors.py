"""Plattform-Erkennung, URL-Filter und Fehlerklassifizierung fuer das RSS-Archiv."""

from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import urlparse

VIDEO_HOSTS = (
    "youtube.com", "youtu.be", "youtube-nocookie.com",
    "x.com", "twitter.com",
    "tiktok.com",
    "instagram.com",
    "twitch.tv",
    "facebook.com", "fb.watch",
    "vimeo.com",
    "reddit.com", "redd.it",
    "streamable.com",
    "odysee.com",
    "rumble.com",
    "bitchute.com",
    "dailymotion.com", "dai.ly",
    "vk.com", "vkvideo.ru",
    "bilibili.com",
    "kick.com",
)

PROBE_HOSTS = ("x.com", "twitter.com", "facebook.com", "instagram.com", "reddit.com", "redd.it", "vk.com")

PLATFORM_MAP = (
    (("youtube.com", "youtu.be", "youtube-nocookie.com"), "youtube"),
    (("x.com", "twitter.com"), "x"),
    (("tiktok.com",), "tiktok"),
    (("instagram.com",), "instagram"),
    (("twitch.tv",), "twitch"),
    (("facebook.com", "fb.watch"), "facebook"),
    (("vimeo.com",), "vimeo"),
    (("reddit.com", "redd.it"), "reddit"),
    (("streamable.com",), "streamable"),
    (("odysee.com",), "odysee"),
    (("rumble.com",), "rumble"),
    (("bitchute.com",), "bitchute"),
    (("dailymotion.com", "dai.ly"), "dailymotion"),
    (("vk.com", "vkvideo.ru"), "vk"),
    (("bilibili.com",), "bilibili"),
    (("kick.com",), "kick"),
)


class NotAVideo(Exception):
    """Item enthaelt kein abspielbares Video (Text-Post, Bild, ...)."""


class LiveStream(Exception):
    """URL ist ein laufender/angekuendigter Livestream oder eine Premiere."""


NO_VIDEO_HINTS = (
    "no video",
    "there is no video",
    "no media found",
    "unsupported url",
    "is not a video",
    "not a video",
)

BOT_CHECK_HINTS = (
    "confirm you're not a bot",
    "confirm you’re not a bot",
    "not a bot",
    "too many requests",
    "http error 429",
)

MEMBERS_ONLY_HINTS = (
    "available to this channel's members",
    "available to this channel’s members",
    "members-only",
    "member-only",
    "join this channel",
    "channel members",
)

AGE_RESTRICTED_HINTS = (
    "confirm your age",
    "age-restricted",
    "inappropriate for some users",
)

PERMANENT_HINTS = NO_VIDEO_HINTS + MEMBERS_ONLY_HINTS + (
    "video unavailable",
    "this video is unavailable",
    "private video",
    "this video is private",
    "removed by the uploader",
    "has been removed",
    "account has been terminated",
    "account associated with this video has been terminated",
    "copyright grounds",
    "blocked it on copyright grounds",
    "not available in your country",
    "not made this video available in your country",
    "live stream recording is not available",
    "this live stream recording is not available",
    "http 404",
    "http 410",
    "http 451",
)

LIVE_HINTS = (
    "live event will begin",
    "premieres in",
    "premiere in",
    "is live",
    "live stream",
    "live-stream",
    "is_upcoming",
    "will begin in",
    "stream is live",
    "live event",
)


def is_no_video_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(hint in message for hint in NO_VIDEO_HINTS)


def is_permanent_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(hint in message for hint in PERMANENT_HINTS)


def is_bot_check_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(hint in message for hint in BOT_CHECK_HINTS)


def is_members_only_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(hint in message for hint in MEMBERS_ONLY_HINTS)


def is_age_restricted_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(hint in message for hint in AGE_RESTRICTED_HINTS)


def is_live_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(hint in message for hint in LIVE_HINTS)


def _host(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return ""
    return host[4:] if host.startswith("www.") else host


def host_matches(url: str, hosts: Iterable[str]) -> bool:
    host = _host(url)
    if not host:
        return False
    return any(host == h or host.endswith("." + h) for h in hosts)


def is_video_url(url: str) -> bool:
    return host_matches(url, VIDEO_HOSTS)


def needs_probe(url: str) -> bool:
    return host_matches(url, PROBE_HOSTS)


def detect_platform(url: str) -> str:
    for hosts, name in PLATFORM_MAP:
        if host_matches(url, hosts):
            return name
    return "rss"


def clean_text(value: str | None, limit: int = 500) -> str:
    if not value:
        return ""
    text = re.sub(r"<[^>]+>", " ", str(value))
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]
