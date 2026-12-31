"""Allowed sources of a campaign (docs/RESEARCH.md 6.2). No guessing: nothing is derived from titles or brief wording."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

from .params import params as _params
from .rank import canonical_url, host_of, youtube_id
from .models import VideoMeta

_URL = re.compile(r"https?://[^\s<>\"')\]]+", re.I)
_TABS = {"videos", "streams", "shorts", "featured", "live", "playlists", "about", "community", "releases", "podcasts"}
_MEDIA_EXT = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".mpg", ".mpeg", ".ts", ".mp3", ".wav", ".m4a"}
_IG_RESERVED = {"p", "reel", "reels", "explore", "stories", "tv", "accounts", "directory", "about", "direct", "web"}


def _norm_name(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


@dataclass
class AllowedEntry:
    kind: str  # channel | playlist | video | opaque
    url: str  # the URL as the campaign gave it (tab suffix removed for channels)
    platform: str = "other"
    handle: str = ""  # lowercase, no @
    channel_id: str = ""
    playlist_id: str = ""
    video_id: str = ""
    ids: set[str] = field(default_factory=set)  # playlist: ids of its videos once read
    unavailable: bool = False
    creator_name: str = ""

    def tab_url(self, tab: str) -> str:
        return self.url.rstrip("/") + "/" + tab

    def matches(self, v: VideoMeta) -> bool:
        if self.kind == "video":
            if not self.video_id:
                return False
            if v.id == self.video_id:
                return True
            if self.platform == "twitch" and v.id.lstrip("v") == self.video_id.lstrip("v"):
                return True
            return False
        if self.kind == "playlist":
            return v.id in self.ids
        if self.kind == "channel":
            if self.channel_id and v.channel_id == self.channel_id:
                return True
            if self.handle and v.handle and v.handle == self.handle:
                return True
            if not self.channel_id and self.handle and not v.handle and v.channel and _norm_name(v.channel) == _norm_name(self.handle):
                return True
        return False


@dataclass
class AllowedSources:
    entries: list[AllowedEntry] = field(default_factory=list)
    origin: str = "none"  # override | footage_urls | brief | none
    authoritative: bool = False

    @property
    def usable(self) -> list[AllowedEntry]:
        return [e for e in self.entries if e.kind != "opaque" and not e.unavailable]

    @property
    def opaque(self) -> list[AllowedEntry]:
        return [e for e in self.entries if e.kind == "opaque"]

    def contains(self, video: VideoMeta) -> bool:
        return any(e.matches(video) for e in self.entries if e.kind != "opaque" and not e.unavailable)

    def entry_for(self, url: str) -> AllowedEntry | None:
        c = canonical_url(url)
        for e in self.entries:
            if canonical_url(e.url) == c or e.url.rstrip("/") == url.rstrip("/"):
                return e
        return None

    def allows_url(self, url: str, meta: VideoMeta | None = None) -> tuple[bool, str]:
        """Compliance check for a candidate or priority seed URL against resolved allowed entries.
        Returns (True, reason) when verified allowed, or (False, reason) fail-closed."""
        raw = (url or "").strip()
        if not raw or "://" not in raw:
            return False, "invalid_url"
        usable = self.usable
        if not usable:
            return False, "no_allowed_sources"
        parsed = classify(raw)
        if parsed.kind == "opaque":
            if self.entry_for(raw) is not None:
                return True, "exact_url"
            return False, "opaque_url"
        # Direct match against an explicit allowed video / playlist / channel entry
        for e in usable:
            if parsed.kind == "video" and e.kind == "video" and parsed.video_id and parsed.video_id == e.video_id:
                return True, "allowed_video"
            if parsed.kind == "video" and e.kind == "playlist" and parsed.video_id and parsed.video_id in e.ids:
                return True, "allowed_playlist_video"
            if parsed.kind == "playlist" and e.kind == "playlist" and parsed.playlist_id and parsed.playlist_id == e.playlist_id:
                return True, "allowed_playlist"
            if parsed.kind == "channel" and e.kind == "channel" and parsed.platform == e.platform:
                if (e.channel_id and parsed.channel_id == e.channel_id) or (e.handle and parsed.handle == e.handle):
                    return True, "allowed_channel"
            if parsed.kind == "video" and e.kind == "channel" and parsed.platform == e.platform:
                if parsed.handle and e.handle and parsed.handle == e.handle:
                    return True, "allowed_channel_handle"
        # Metadata-backed verification (e.g., YouTube video URL checked against allowed YouTube channel/playlist)
        if meta is not None:
            if self.contains(meta):
                return True, "verified_channel_match"
            return False, "outside_allowed"
        # Same-platform video against channel/playlist allowlist requires metadata verification (fail-closed)
        if parsed.kind == "video" and any(e.kind in ("channel", "playlist") and e.platform == parsed.platform for e in usable):
            return False, "unverified_source"
        return False, "outside_allowed"


def classify(url: str) -> AllowedEntry:
    raw = (url or "").strip()
    if "://" not in raw:
        return AllowedEntry("opaque", raw)
    pr = urlparse(raw)
    host = host_of(raw)
    segs = [s for s in pr.path.split("/") if s]
    if host == "youtube.com":
        vid = youtube_id(raw)
        if vid:
            return AllowedEntry("video", canonical_url(raw), "youtube", video_id=vid)
        if segs and segs[0] == "playlist":
            lid = (parse_qs(pr.query).get("list") or [""])[0]
            if lid:
                return AllowedEntry("playlist", raw, "youtube", playlist_id=lid)
        base = f"{pr.scheme}://{pr.netloc}"
        if segs and segs[0].startswith("@"):
            return AllowedEntry("channel", f"{base}/{segs[0]}", "youtube", handle=segs[0][1:].lower())
        if len(segs) >= 2 and segs[0] == "channel" and segs[1].startswith("UC"):
            return AllowedEntry("channel", f"{base}/channel/{segs[1]}", "youtube", channel_id=segs[1])
        if len(segs) >= 2 and segs[0] in ("c", "user"):
            return AllowedEntry("channel", f"{base}/{segs[0]}/{segs[1]}", "youtube", handle=segs[1].lower())
        return AllowedEntry("opaque", raw, "youtube")
    if host in ("twitch.tv", "kick.com"):
        from .. import vod

        ref = vod.parse_url(raw)
        plat = "twitch" if host == "twitch.tv" else "kick"
        if ref is not None:
            if ref.kind in ("vod", "clip"):
                return AllowedEntry("video", ref.canonical_url, ref.platform, video_id=ref.video_id, handle=ref.channel)
            if ref.kind == "channel":
                return AllowedEntry("channel", ref.canonical_url, ref.platform, handle=ref.channel)
        return AllowedEntry("opaque", raw, plat)
    if host == "tiktok.com":
        if segs and segs[0].startswith("@"):
            if len(segs) >= 3 and segs[1] == "video":
                return AllowedEntry("video", canonical_url(raw), "tiktok", video_id=segs[2], handle=segs[0][1:].lower())
            return AllowedEntry("channel", f"{pr.scheme}://{pr.netloc}/{segs[0]}", "tiktok", handle=segs[0][1:].lower())
        return AllowedEntry("opaque", raw, "tiktok")
    if host == "instagram.com":
        if len(segs) >= 2 and segs[0] in ("p", "reel", "tv"):
            return AllowedEntry("video", canonical_url(raw), "instagram", video_id=segs[1])
        if len(segs) == 1 and segs[0].lower() not in _IG_RESERVED:
            return AllowedEntry("channel", f"{pr.scheme}://{pr.netloc}/{segs[0]}", "instagram", handle=segs[0].lower())
        return AllowedEntry("opaque", raw, "instagram")
    return AllowedEntry("opaque", raw)


def urls_in(text: str) -> list[str]:
    out = []
    for m in _URL.findall(text or ""):
        out.append(m.rstrip(".,;:!?"))
    return list(dict.fromkeys(out))


def resolve_allowed(campaign: Any, cfg: Any, extractor: Any = None) -> AllowedSources:
    """Entries from the first non-empty origin: settings.research.allowed_sources[campaign.id] (override), then the
    campaign's source_footage_urls, then URLs in its brief (not authoritative: the loop never fetches from them).
    With an `extractor`, unknown channel ids and playlist members are read now; an entry that fails to read
    contributes nothing."""
    p = _params(cfg)
    override = (p.get("allowed_sources") or {}).get(getattr(campaign, "id", ""))
    if isinstance(override, str):
        override = [override]
    footage = list(getattr(campaign, "source_footage_urls", None) or [])
    brief = urls_in(getattr(campaign, "brief_text", "") or "")
    if override:
        origin, urls, auth = "override", [str(u) for u in override], True
    elif footage:
        origin, urls, auth = "footage_urls", [str(u) for u in footage], True
    elif brief:
        origin, urls, auth = "brief", brief, False
    else:
        return AllowedSources([], "none", False)
    entries: list[AllowedEntry] = []
    seen: set[str] = set()
    for u in urls:
        e = classify(u)
        key = f"{e.kind}|{canonical_url(e.url) if e.kind != 'opaque' else e.url}"
        if key in seen:
            continue
        seen.add(key)
        entries.append(e)
    allowed = AllowedSources(entries, origin, auth)
    if extractor is not None:
        for e in allowed.usable:
            try:
                resolve_entry(e, extractor)
            except Exception:  # noqa: BLE001  (private, deleted, network: the entry contributes nothing)
                e.unavailable = True
    return allowed


def resolve_entry(e: AllowedEntry, extractor: Any) -> None:
    """Learn a channel's id or a playlist's video ids with one flat read. Raises when the entry cannot be read."""
    if e.kind == "channel" and not e.channel_id and e.platform == "youtube":
        items = extractor.flat(e.tab_url("videos"), 1) or []
        for it in items:
            if isinstance(it, dict) and it.get("channel_id"):
                e.channel_id = str(it["channel_id"])
                e.creator_name = e.creator_name or str(it.get("channel") or it.get("uploader") or "")
                break
    elif e.kind == "video":
        info = extractor.detail(e.url) or {}  # raises for a private, deleted or unreachable video
        if str(info.get("availability") or "public") in ("private", "needs_auth", "premium_only", "subscriber_only", "unlisted"):
            raise ValueError("video is not public")
        if str(info.get("title") or "").strip().lower() in ("[private video]", "[deleted video]"):
            raise ValueError("video is not public")
        e.creator_name = e.creator_name or str(info.get("channel") or info.get("uploader") or "")
    elif e.kind == "playlist":
        items = extractor.flat(e.url, 200) or []
        e.ids = {str(it["id"]) for it in items if isinstance(it, dict) and it.get("id")}


def validate_seed_url(campaign: Any, url: str, *, cfg: Any = None, meta: VideoMeta | None = None,
                      detail_fn: Any = None) -> tuple[bool, str]:
    """Validate a priority viral seed URL against a campaign's allowed-source compliance rules.

    Checks direct video/playlist/channel matches first (zero I/O). When the campaign allows a channel
    and the seed is a video URL on the same platform, verifies ownership using `meta` or `detail_fn(url)`.
    Fails closed when ownership cannot be verified.
    """
    allowed = resolve_allowed(campaign, cfg)
    if not allowed.usable:
        return False, "no_allowed_sources"
    ok, reason = allowed.allows_url(url, meta=meta)
    if ok or reason != "unverified_source":
        return ok, reason
    if detail_fn is None:
        return False, "unverified_source"
    try:
        from .meta import to_meta
        raw = detail_fn(url)
        if isinstance(raw, VideoMeta):
            resolved_meta = raw
        elif isinstance(raw, dict):
            resolved_meta = to_meta(raw)
        else:
            return False, "unverified_source"
    except Exception:  # noqa: BLE001
        return False, "unverified_source"
    return allowed.allows_url(url, meta=resolved_meta)
