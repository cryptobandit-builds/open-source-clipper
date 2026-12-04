"""Remote-source checks shared by the pipeline and the MCP server.

Nothing here opens a socket. A hostname is public when it is not an obvious
local, private, or link-local address. DNS is not resolved, so tests stay
offline; operators still should not point the clipper at networks they do not trust.
"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import parse_qs, urlparse

from .errors import ClipperError

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".wav", ".ogg"}
DIRECT_MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS

_YOUTUBE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_HOSTS = {"youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com"}
_BLOCKED_HOSTS = {"localhost", "localhost.localdomain", "metadata.google.internal"}


def extract_youtube_video_id(url: str) -> str | None:
    """Extract an exact YouTube video ID without network access."""
    if not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw:
        return None
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    candidate: str | None = None
    path_parts = [part for part in parsed.path.split("/") if part]
    if host == "youtu.be":
        if path_parts:
            candidate = path_parts[0]
    elif host in _YOUTUBE_HOSTS:
        if parsed.path.rstrip("/") == "/watch":
            candidate = (parse_qs(parsed.query).get("v") or [None])[0]
        elif len(path_parts) >= 2 and path_parts[0] in {"shorts", "embed", "live", "v"}:
            candidate = path_parts[1]
    if isinstance(candidate, str) and _YOUTUBE_VIDEO_ID_RE.fullmatch(candidate):
        return candidate
    return None


def host_is_public(hostname: str) -> bool:
    """True for a public DNS name or public IP literal. Loopback and private ranges are rejected."""
    host = (hostname or "").strip().lower().rstrip(".").strip("[]")
    if not host or host in _BLOCKED_HOSTS or host.endswith(".local") or host.endswith(".internal"):
        return False
    if re.fullmatch(r"[0-9.]+", host):
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return False
        return _ip_is_public(ip)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return _ip_is_public(ip)


def _ip_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
        or ip.is_multicast or ip.is_unspecified
    )


def classify_remote_url(url: str) -> str:
    """Return ``youtube`` or ``media``, or raise ``ClipperError`` with a short reason.

    ``media`` is a direct http(s) file ending in a video or audio extension.
    """
    if not isinstance(url, str):
        raise ClipperError("Send a link as text.")
    raw = url.strip()
    if not raw or len(raw) > 2000:
        raise ClipperError("That link is missing or too long.")
    if any(char in raw for char in "\r\n\t"):
        raise ClipperError("That link has characters I can't use.")
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"}:
        raise ClipperError("The link has to start with http or https.")
    if parsed.username or parsed.password:
        raise ClipperError("The link can't include a username or password.")
    host = parsed.hostname or ""
    if not host_is_public(host):
        raise ClipperError("That link has to be a public web address, not a local or private one.")
    if extract_youtube_video_id(raw):
        return "youtube"
    suffix = _path_suffix(parsed.path)
    if suffix in DIRECT_MEDIA_EXTENSIONS:
        return "media"
    raise ClipperError(
        "Send a YouTube video link, or a direct file ending in mp4, webm, mov, mkv, m4v, avi, mp3, m4a, or wav."
    )


def _path_suffix(path: str) -> str:
    name = (path or "").rsplit("/", 1)[-1].lower()
    if "." not in name:
        return ""
    return "." + name.rsplit(".", 1)[-1]
