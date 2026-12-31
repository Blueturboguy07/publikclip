"""yt-dlp info dict -> VideoMeta."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .rank import canonical_url, host_of, youtube_id
from .models import VideoMeta, parse_ts

PLATFORMS = {"youtube.com": "youtube", "twitch.tv": "twitch", "kick.com": "kick", "tiktok.com": "tiktok", "instagram.com": "instagram"}


def platform_of(url: str) -> str:
    return PLATFORMS.get(host_of(url), "other")


def _int(v: Any) -> int | None:
    try:
        if v is None or v == "":
            return None
        return int(float(v))
    except (TypeError, ValueError):
        return None


def upload_time(d: dict[str, Any]) -> datetime | None:
    ts = d.get("timestamp")
    if ts not in (None, ""):
        t = parse_ts(ts)
        if t is not None:
            return t
    ud = str(d.get("upload_date") or "")
    if len(ud) == 8 and ud.isdigit():
        try:
            return datetime(int(ud[:4]), int(ud[4:6]), int(ud[6:8]), tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def to_meta(d: dict[str, Any], observed_at: datetime | None = None) -> VideoMeta:
    vid = str(d.get("id") or "")
    raw_url = str(d.get("webpage_url") or d.get("url") or "")
    if not raw_url.startswith("http") and vid and (d.get("ie_key", "") or "").lower().startswith("youtube"):
        raw_url = f"https://www.youtube.com/watch?v={vid}"
    if not raw_url.startswith("http") and vid and len(vid) == 11:
        raw_url = f"https://www.youtube.com/watch?v={vid}"
    url = canonical_url(raw_url) if raw_url else ""
    if not vid and url:
        vid = youtube_id(url) or ""
    title = str(d.get("title") or "")
    availability = str(d.get("availability") or "public")
    low = title.strip().lower()
    if low in ("[private video]", "[deleted video]"):
        availability = "private"
    handle = str(d.get("uploader_id") or "").strip().lstrip("@").lower()
    dur = d.get("duration")
    try:
        dur_f = float(dur) if dur is not None else 0.0
    except (TypeError, ValueError):
        dur_f = 0.0
    return VideoMeta(
        id=vid, url=url, title=title, channel_id=str(d.get("channel_id") or ""),
        channel=str(d.get("channel") or d.get("uploader") or ""), duration_s=dur_f,
        view_count=_int(d.get("view_count")), upload_ts=upload_time(d), observed_at=observed_at,
        platform=platform_of(url), availability=availability, language=(str(d["language"]) if d.get("language") else None),
        age_limit=_int(d.get("age_limit")) or 0, followers=_int(d.get("channel_follower_count")),
        chapters=list(d.get("chapters") or []), heatmap=list(d.get("heatmap") or []),
        description=str(d.get("description") or "")[:1000], thumbnail=str(d.get("thumbnail") or ""),
        live_status=str(d.get("live_status") or ""), handle=handle, like_count=_int(d.get("like_count")))
