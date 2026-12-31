"""Twitch and Kick channel, VOD, highlight, and clip ingestion (docs/INVARIANTS.md, TV1 to TV10).

Public, logged-out reads only: no sign-in, no account, no cookies, no paid API, no API keys.
Long VODs are never downloaded whole. Cheap public signals (viewer clips with VOD offsets and view counts,
sampled chat replay density and laughter/hype bursts, chapter/game changes, and muted segments) pick
bounded stretches first, then only those stretches are fetched with yt-dlp download_ranges.
"""

from __future__ import annotations

import json
import math
import re
import statistics
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import httpx

# ---------------------------------------------------------------------------
# Constants (TV1 to TV10)

TWITCH_HOSTS: tuple[str, ...] = ("twitch.tv",)
KICK_HOSTS: tuple[str, ...] = ("kick.com",)
STREAM_HOSTS: tuple[str, ...] = TWITCH_HOSTS + KICK_HOSTS

# Public logged-out Twitch web player Client-ID (same public header any visitor sends to gql.twitch.tv).
TWITCH_GQL_URL = "https://gql.twitch.tv/gql"
TWITCH_PUBLIC_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
TWITCH_FALLBACK_CLIENT_ID = "ue6666qo983tsx6so1t0vnawi233wa"

KICK_API_V2 = "https://kick.com/api/v2"
KICK_WEB_API_V1 = "https://web.kick.com/api/v1"

PUBLIC_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

FORBIDDEN_YTDLP_OPTIONS: tuple[str, ...] = (
    "cookiefile",
    "cookiesfrombrowser",
    "username",
    "password",
    "proxy",
    "videopassword",
    "netrc",
    "usenetrc",
    "twofactor",
)

# TV2: channel listing caps
CHANNEL_MAX_VODS = 5
CHANNEL_MAX_HIGHLIGHTS = 3
CHANNEL_MAX_CLIPS = 5

# TV3: stretch selection bounds
SHORT_VOD_MAX_S = 600.0
BIN_S = 30.0
MIN_STRETCH_S = 45.0
MAX_STRETCH_S = 300.0
STRETCH_WINDOW_S = 240.0
MAX_STRETCHES_PER_VOD = 3
MAX_VOD_TOTAL_S = 720.0
MIN_STRETCH_GAP_S = 60.0

# TV4: download bounds and format parity
MAX_VOD_TOTAL_BYTES = 1_500_000_000
MAX_STRETCH_BYTES = 600_000_000
MIN_SOURCE_SECONDS = 8.0
YTDLP_FORMAT = "bv*[height<=1080]+ba/b[height<=1080]/b"

# TV5: music and muted-segment avoidance
MUTED_BUFFER_S = 90.0
MUSIC_NEAR_MUTE_PENALTY = 0.35
MUSIC_CHAPTER_PENALTY = 0.25
MUSIC_CHAT_PENALTY = 0.45

# TV3 signal weights
W_CLIP = 2.6
W_DENSITY = 1.4
W_BURST = 1.8
W_CHAPTER = 0.55

# TV10: polite pacing and request budgets
POLITE_DELAY_S = 0.25
MAX_CHANNEL_REQUESTS = 5
MAX_CHAT_PROBES = 24
MAX_GQL_REQUESTS_PER_VOD = 30
HTTP_TIMEOUT_S = 15.0

# Reserved top-level path segments that are never channel names
_TWITCH_RESERVED = frozenset({
    "about", "clip", "clips", "collections", "communities", "directory", "downloads",
    "drops", "embed", "inventory", "jobs", "login", "moderator", "p", "popout", "products",
    "schedule", "search", "settings", "signup", "store", "subscriptions", "team", "turbo",
    "u", "video", "videos", "wallet",
})
_KICK_RESERVED = frozenset({
    "about", "api", "auth", "browse", "categories", "clip", "clips", "community-guidelines",
    "dashboard", "following", "help", "login", "popout", "privacy", "search", "settings",
    "signup", "terms", "video", "videos",
})

_DIGITS_RE = re.compile(r"^\d{5,20}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_TWITCH_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{4,120}$")
_KICK_CLIP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{4,80}$")
_CHANNEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,60}$")

# Universal stream laughter and hype reaction patterns (language/platform neutral tokens)
_BURST_RE = re.compile(
    r"\b(?:lulw?|omegalul|kekw?|icant|aintnoway|lmfao|lmao|rofl|haha(?:ha)*|hihi|"
    r"pog(?:gers|champ|u)?|clip\s*(?:it|that)|no\s*way|wtf|wth|holy|insane|clutch|"
    r"sheesh|omg|crazy|cinema|peak|classic|cooked|wild|goat|w+|www+|ayoo?|"
    r"hype|lets\s*go+|let's\s*go+|bruh|broo+)\b|[!?]{2,}",
    re.I,
)
_MUSIC_CHAT_RE = re.compile(
    r"\b(?:dmca|copyright(?:ed)?|muted|!song|song\s*name|what\s*song|track\s*id|"
    r"turn\s*down\s*(?:the\s*)?music|music\s*(?:is\s*)?(?:too\s*)?loud)\b",
    re.I,
)
_MUSIC_CHAPTER_RE = re.compile(
    r"\b(?:music|djs?|listening\s*party|radio|concert|karaoke|singing|"
    r"starting\s*soon|be\s*right\s*back|brb|ending\s*soon|intermission|offline)\b",
    re.I,
)


# ---------------------------------------------------------------------------
# Errors and data structures

class VodUnavailable(RuntimeError):
    """Typed refusal for an unusable Twitch or Kick channel, VOD, or clip (TV6)."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


@dataclass(frozen=True)
class VodRef:
    platform: str          # "twitch" | "kick"
    kind: str              # "channel" | "vod" | "clip"
    channel: str           # lowercase channel login/slug, or "" when unknown (e.g. twitch.tv/videos/<id>)
    video_id: str          # VOD id / clip slug / "" for channel
    canonical_url: str


@dataclass(frozen=True)
class ChannelItem:
    platform: str
    kind: str              # "vod" | "highlight" | "clip"
    item_id: str
    url: str
    title: str
    channel: str
    duration_s: float
    published_at: str      # ISO-8601 UTC string or ""
    view_count: int = 0
    category: str = ""
    vod_id: str = ""
    vod_offset_s: float | None = None


@dataclass(frozen=True)
class ChannelListing:
    platform: str
    channel: str
    vods: list[ChannelItem] = field(default_factory=list)
    highlights: list[ChannelItem] = field(default_factory=list)
    clips: list[ChannelItem] = field(default_factory=list)
    is_live: bool = False
    code: str = "ok"
    reason: str = ""

    @property
    def total_items(self) -> int:
        return len(self.vods) + len(self.highlights) + len(self.clips)


@dataclass(frozen=True)
class ViewerClip:
    clip_id: str
    offset_s: float
    duration_s: float
    view_count: int
    title: str = ""


@dataclass(frozen=True)
class ChatProbe:
    offset_s: float
    span_s: float
    message_count: int
    burst_count: int
    music_cue_count: int = 0
    sample_texts: tuple[str, ...] = ()

    @property
    def density(self) -> float:
        return float(self.message_count) / max(float(self.span_s), 1.0)

    @property
    def burst_rate(self) -> float:
        return float(self.burst_count) / max(float(self.span_s), 1.0)

    @property
    def music_ratio(self) -> float:
        if self.message_count <= 0:
            return 0.0
        return float(self.music_cue_count) / float(self.message_count)


@dataclass(frozen=True)
class Chapter:
    start_s: float
    end_s: float
    title: str


@dataclass(frozen=True)
class VodMeta:
    platform: str
    vod_id: str
    url: str
    title: str
    channel: str
    channel_display: str
    duration_s: float
    published_at: str = ""
    created_at: str = ""
    category: str = ""
    view_count: int = 0
    broadcast_type: str = "archive"
    is_live: bool = False
    availability: str = "public"
    age_limit: int = 0
    channel_id: str = ""
    livestream_id: str = ""
    muted: tuple[tuple[float, float], ...] = ()
    chapters: tuple[Chapter, ...] = ()
    hls_url: str = ""
    estimated_bytes_per_s: float = 0.0


@dataclass(frozen=True)
class VodSignals:
    meta: VodMeta
    clips: tuple[ViewerClip, ...] = ()
    chat_probes: tuple[ChatProbe, ...] = ()
    chapters: tuple[Chapter, ...] = ()
    muted: tuple[tuple[float, float], ...] = ()
    chat_available: bool = False
    chat_note: str = ""


@dataclass(frozen=True)
class Stretch:
    start: float
    end: float
    score: float
    reasons: tuple[str, ...] = ()
    category: str = ""
    moment_hints: tuple[dict[str, Any], ...] = ()

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass(frozen=True)
class SourceCheckResult:
    ok: bool
    platform: str
    kind: str
    canonical_url: str
    code: str
    reason: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "platform": self.platform,
            "kind": self.kind,
            "canonical_url": self.canonical_url,
            "code": self.code,
            "reason": self.reason,
            "details": dict(self.details),
        }


# ---------------------------------------------------------------------------
# TV1: Host matching and URL parsing

def _host_matches(host: str, allowed: tuple[str, ...]) -> bool:
    h = (host or "").strip().lower().split(":", 1)[0]
    return bool(h) and any(h == a or h.endswith("." + a) for a in allowed)


def parse_url(url: str) -> VodRef | None:
    """Classify a Twitch or Kick URL into a canonical VodRef, or None if not a supported stream URL (TV1)."""
    raw = (url or "").strip()
    if not raw:
        return None
    try:
        pr = urlparse(raw)
    except ValueError:
        return None
    if pr.scheme not in ("http", "https"):
        return None
    host = (pr.netloc or "").lower().split(":", 1)[0]
    segs = [s for s in (pr.path or "").split("/") if s]
    qs = parse_qs(pr.query or "")

    # Twitch
    if _host_matches(host, TWITCH_HOSTS):
        if host == "clips.twitch.tv":
            if len(segs) >= 1 and _TWITCH_SLUG_RE.match(segs[0]):
                slug = segs[0]
                return VodRef("twitch", "clip", "", slug, f"https://clips.twitch.tv/{slug}")
            return None
        if len(segs) >= 2 and segs[0].lower() == "videos" and _DIGITS_RE.match(segs[1]):
            vid = segs[1]
            return VodRef("twitch", "vod", "", vid, f"https://www.twitch.tv/videos/{vid}")
        if len(segs) >= 3 and segs[1].lower() == "video" and _DIGITS_RE.match(segs[2]):
            ch = segs[0].lower()
            vid = segs[2]
            if ch not in _TWITCH_RESERVED and _CHANNEL_RE.match(ch):
                return VodRef("twitch", "vod", ch, vid, f"https://www.twitch.tv/videos/{vid}")
            return None
        if len(segs) >= 3 and segs[1].lower() == "clip" and _TWITCH_SLUG_RE.match(segs[2]):
            ch = segs[0].lower()
            slug = segs[2]
            if ch not in _TWITCH_RESERVED and _CHANNEL_RE.match(ch):
                return VodRef("twitch", "clip", ch, slug, f"https://clips.twitch.tv/{slug}")
            return None
        if len(segs) >= 1:
            ch = segs[0].lower()
            if ch in _TWITCH_RESERVED or not _CHANNEL_RE.match(ch):
                return None
            if len(segs) == 1 or segs[1].lower() in ("videos", "clips", "home"):
                return VodRef("twitch", "channel", ch, "", f"https://www.twitch.tv/{ch}")
        return None

    # Kick
    if _host_matches(host, KICK_HOSTS):
        if len(segs) >= 2 and segs[0].lower() == "video" and _UUID_RE.match(segs[1]):
            vid = segs[1].lower()
            return VodRef("kick", "vod", "", vid, f"https://kick.com/video/{vid}")
        if len(segs) >= 3 and segs[1].lower() == "videos" and _UUID_RE.match(segs[2]):
            ch = segs[0].lower()
            vid = segs[2].lower()
            if ch not in _KICK_RESERVED and _CHANNEL_RE.match(ch):
                return VodRef("kick", "vod", ch, vid, f"https://kick.com/{ch}/videos/{vid}")
            return None
        if len(segs) >= 3 and segs[1].lower() == "clips" and _KICK_CLIP_RE.match(segs[2]):
            ch = segs[0].lower()
            cid = segs[2]
            if ch not in _KICK_RESERVED and _CHANNEL_RE.match(ch):
                return VodRef("kick", "clip", ch, cid, f"https://kick.com/{ch}/clips/{cid}")
            return None
        if len(segs) >= 1:
            ch = segs[0].lower()
            if ch in _KICK_RESERVED or not _CHANNEL_RE.match(ch):
                return None
            clip_q = (qs.get("clip") or [""])[0].strip()
            if clip_q and _KICK_CLIP_RE.match(clip_q):
                return VodRef("kick", "clip", ch, clip_q, f"https://kick.com/{ch}/clips/{clip_q}")
            if len(segs) == 1 or segs[1].lower() in ("videos", "clips"):
                return VodRef("kick", "channel", ch, "", f"https://kick.com/{ch}")
        return None

    return None


def is_stream_url(url: str) -> bool:
    """True when `url` is a supported Twitch or Kick channel, VOD, highlight, or clip link."""
    return parse_url(url) is not None


def canonical_url(url: str) -> str | None:
    ref = parse_url(url)
    return ref.canonical_url if ref else None


# ---------------------------------------------------------------------------
# Polite public HTTP pacing and yt-dlp option guard (TV10)

class _Pacer:
    """Polite spacing and hard request budget for one operation (TV10)."""

    def __init__(self, *, max_requests: int, delay_s: float = POLITE_DELAY_S,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.max_requests = max(1, int(max_requests))
        self.delay_s = max(0.0, float(delay_s))
        self._sleep = sleep
        self.count = 0
        self.rate_limited = False

    def wait_slot(self) -> bool:
        if self.rate_limited or self.count >= self.max_requests:
            return False
        if self.count > 0 and self.delay_s > 0:
            self._sleep(self.delay_s)
        self.count += 1
        return True

    def check_status(self, status_code: int, platform: str) -> None:
        if status_code in (429, 403):
            self.rate_limited = True
            raise VodUnavailable(
                "rate_limited",
                f"{platform.title()} rate-limited public requests (HTTP {status_code}); stopping politely.",
            )


def _assert_no_auth_options(opts: dict[str, Any]) -> None:
    bad = [k for k in FORBIDDEN_YTDLP_OPTIONS if k in opts]
    if bad:
        raise ValueError(f"forbidden yt-dlp auth options present: {bad}")


def _default_http_client() -> httpx.Client:
    return httpx.Client(
        timeout=HTTP_TIMEOUT_S,
        follow_redirects=True,
        headers={"User-Agent": PUBLIC_USER_AGENT},
    )


def _parse_iso_dt(raw: Any) -> datetime | None:
    s = str(raw or "").strip()
    if not s or s.startswith("0001-01-01"):
        return None
    s = s.replace(" ", "T")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_utc(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sort_ts(iso_str: str) -> float:
    dt = _parse_iso_dt(iso_str)
    return dt.timestamp() if dt is not None else 0.0


# ---------------------------------------------------------------------------
# TV6: Error text classification into plain failure codes

def classify_ytdlp_error(message: str, platform: str = "") -> VodUnavailable:
    m = (message or "").lower()
    plat = platform.title() if platform else "Platform"
    if "429" in m or "too many requests" in m or "rate limit" in m or "http error 403" in m or "403 forbidden" in m:
        return VodUnavailable("rate_limited", f"{plat} rate-limited public requests; backing off.")
    if "subscriber-only" in m or "sub-only" in m or "subscribers only" in m or "subscriber only" in m:
        return VodUnavailable("sub_only", "VOD is subscriber-only and cannot be read without a paid subscription.")
    if "age" in m and ("gate" in m or "restricted" in m or "verify" in m or "confirm" in m or "mature" in m):
        return VodUnavailable("age_gated", "VOD is age-gated and requires sign-in.")
    if "not currently live" in m or "is offline" in m or "is not live" in m:
        return VodUnavailable("no_vods", "Channel is offline; listing its public VODs instead.")
    if "is live" in m or "still live" in m or "currently broadcasting" in m or "live stream" in m:
        return VodUnavailable("still_live", "Stream is still live; waiting for the finished VOD.")
    if re.search(r"http error 5\d\d|(?:service|temporarily) unavailable|bad gateway|gateway time-?out", m):
        return VodUnavailable("network", f"{plat} is not answering right now; trying again later.")
    if any(w in m for w in ("404", "not found", "does not exist", "removed", "deleted", "expired",
                            "no longer available", "unavailable", "banned", "suspended")):
        return VodUnavailable("deleted_or_expired", "VOD or channel was deleted, expired, or does not exist.")
    if "private" in m or "login" in m or "sign in" in m or "account that has access" in m:
        return VodUnavailable("sub_only", "VOD is restricted and requires an authorized account.")
    return VodUnavailable("network", f"Could not read public {plat} metadata: {(message or 'network error')[:180]}")


# ---------------------------------------------------------------------------
# TV2 item availability filtering & TV4 pre-download byte-rate estimation

_UNAVAILABLE_STATES = frozenset({
    "subscriber_only",
    "sub_only",
    "private",
    "needs_auth",
    "premium_only",
    "deleted",
    "unpublished",
    "recording",
    "live",
})


def _item_is_unavailable(node: dict[str, Any]) -> bool:
    if node.get("is_live") or node.get("isLive"):
        return True
    avail = str(node.get("availability") or "").strip().lower()
    if avail in _UNAVAILABLE_STATES:
        return True
    status = str(node.get("status") or "").strip().lower()
    if status in _UNAVAILABLE_STATES:
        return True
    return False


def _format_bytes_per_s(fmt: dict[str, Any], duration_s: float) -> float:
    bps_tbr = 0.0
    tbr = fmt.get("tbr")
    if isinstance(tbr, (int, float)) and tbr > 0:
        bps_tbr = float(tbr) * 1000.0 / 8.0
    else:
        vbr = fmt.get("vbr")
        abr = fmt.get("abr")
        vb = float(vbr) if isinstance(vbr, (int, float)) and vbr > 0 else 0.0
        ab = float(abr) if isinstance(abr, (int, float)) and abr > 0 else 0.0
        if vb > 0 or ab > 0:
            bps_tbr = (vb + ab) * 1000.0 / 8.0
    bps_size = 0.0
    fs = fmt.get("filesize") or fmt.get("filesize_approx")
    if isinstance(fs, (int, float)) and fs > 0 and duration_s > 0:
        bps_size = float(fs) / float(duration_s)
    return max(bps_tbr, bps_size)


def _estimate_bytes_per_s(info: dict[str, Any], duration_s: float) -> float:
    """Estimate media bytes/sec for the <=1080p format selected by YTDLP_FORMAT (TV4)."""
    dur = float(duration_s or info.get("duration") or 0.0)
    formats = [f for f in (info.get("formats") or []) if isinstance(f, dict)]
    best_comb_key: tuple[int, float] = (-1, 0.0)
    best_v_key: tuple[int, float] = (-1, 0.0)
    best_a_bps = 0.0
    best_any_bps = 0.0
    for f in formats:
        bps = _format_bytes_per_s(f, dur)
        if bps <= 0:
            continue
        if bps > best_any_bps:
            best_any_bps = bps
        h_raw = f.get("height")
        h = int(h_raw) if isinstance(h_raw, (int, float)) and h_raw > 0 else 0
        vcodec = str(f.get("vcodec") or "").strip().lower()
        acodec = str(f.get("acodec") or "").strip().lower()
        has_v = vcodec != "none"
        has_a = acodec != "none"
        if has_v and h <= 1080:
            if has_a:
                if (h, bps) > best_comb_key:
                    best_comb_key = (h, bps)
            else:
                if (h, bps) > best_v_key:
                    best_v_key = (h, bps)
        elif (not has_v) and has_a:
            if bps > best_a_bps:
                best_a_bps = bps
    if best_v_key[1] > 0 and best_a_bps > 0:
        return best_v_key[1] + best_a_bps
    if best_comb_key[1] > 0:
        return best_comb_key[1]
    top_bps = _format_bytes_per_s(info, dur)
    if top_bps > 0:
        return top_bps
    return best_any_bps


# ---------------------------------------------------------------------------
# Twitch public GQL helpers (unauthenticated)

def _twitch_gql(
    client: httpx.Client,
    payload: list[dict[str, Any]],
    pacer: _Pacer,
    *,
    client_id: str = TWITCH_PUBLIC_CLIENT_ID,
) -> list[dict[str, Any]]:
    if not pacer.wait_slot():
        if pacer.rate_limited:
            raise VodUnavailable("rate_limited", "Twitch rate-limited public requests; stopping politely.")
        return []
    try:
        r = client.post(
            TWITCH_GQL_URL,
            json=payload,
            headers={
                "Client-ID": client_id,
                "Content-Type": "application/json",
                "User-Agent": PUBLIC_USER_AGENT,
            },
        )
    except httpx.HTTPError as e:
        raise VodUnavailable("network", f"Twitch public request failed: {type(e).__name__}") from None
    pacer.check_status(r.status_code, "twitch")
    if r.status_code == 400 and client_id != TWITCH_FALLBACK_CLIENT_ID:
        return _twitch_gql(client, payload, pacer, client_id=TWITCH_FALLBACK_CLIENT_ID)
    if r.status_code >= 400:
        raise VodUnavailable("network", f"Twitch public request returned HTTP {r.status_code}.")
    try:
        data = r.json()
    except ValueError:
        raise VodUnavailable("network", "Twitch returned unreadable JSON.") from None
    return data if isinstance(data, list) else []


def _twitch_list_channel(
    channel: str,
    *,
    max_vods: int = CHANNEL_MAX_VODS,
    max_highlights: int = CHANNEL_MAX_HIGHLIGHTS,
    max_clips: int = CHANNEL_MAX_CLIPS,
    client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> ChannelListing:
    own = client is None
    http = client or _default_http_client()
    pacer = _Pacer(max_requests=MAX_CHANNEL_REQUESTS, sleep=sleep)
    try:
        q = [{
            "query": """query($login: String!, $nVod: Int!, $nHl: Int!, $nClip: Int!) {
                user(login: $login) {
                    id login displayName
                    stream { id title }
                    archives: videos(first: $nVod, type: ARCHIVE, sort: TIME) {
                        edges { node { id title lengthSeconds publishedAt viewCount status game { name } } }
                    }
                    highlights: videos(first: $nHl, type: HIGHLIGHT, sort: TIME) {
                        edges { node { id title lengthSeconds publishedAt viewCount status game { name } } }
                    }
                    clipsWeek: clips(first: $nClip, criteria: {period: LAST_WEEK}) {
                        edges { node { slug title durationSeconds viewCount createdAt videoOffsetSeconds video { id } game { name } } }
                    }
                    clipsMonth: clips(first: $nClip, criteria: {period: LAST_MONTH}) {
                        edges { node { slug title durationSeconds viewCount createdAt videoOffsetSeconds video { id } game { name } } }
                    }
                }
            }""",
            "variables": {
                "login": channel.lower(),
                "nVod": max(1, min(int(max_vods) * 2, 20)),
                "nHl": max(1, min(int(max_highlights) * 2, 15)),
                "nClip": max(1, min(int(max_clips) * 2, 20)),
            },
        }]
        resp = _twitch_gql(http, q, pacer)
        user = ((resp[0].get("data") or {}).get("user")) if resp and isinstance(resp[0], dict) else None
        if not user:
            return ChannelListing("twitch", channel.lower(), code="deleted_or_expired",
                                  reason=f"Twitch channel '{channel}' does not exist or is unavailable.")
        is_live = bool(user.get("stream"))
        login = str(user.get("login") or channel).lower()

        def _parse_videos(conn_obj: Any, kind: str, cap: int) -> list[ChannelItem]:
            items: list[ChannelItem] = []
            for edge in (conn_obj or {}).get("edges") or []:
                node = edge.get("node") if isinstance(edge, dict) else None
                if not isinstance(node, dict):
                    continue
                if _item_is_unavailable(node):
                    continue
                owner = node.get("owner") if isinstance(node.get("owner"), dict) else {}
                owner_login = str(owner.get("login") or "").strip().lower()
                if owner_login and owner_login != login:
                    continue
                vid = str(node.get("id") or "").strip()
                dur = float(node.get("lengthSeconds") or 0.0)
                if not vid or dur < MIN_SOURCE_SECONDS:
                    continue
                items.append(ChannelItem(
                    platform="twitch",
                    kind=kind,
                    item_id=vid,
                    url=f"https://www.twitch.tv/videos/{vid}",
                    title=str(node.get("title") or "").strip(),
                    channel=login,
                    duration_s=dur,
                    published_at=str(node.get("publishedAt") or ""),
                    view_count=int(node.get("viewCount") or 0),
                    category=str((node.get("game") or {}).get("name") or "").strip(),
                ))
            items.sort(key=lambda x: _sort_ts(x.published_at), reverse=True)
            return items[:max(0, int(cap))]

        vods = _parse_videos(user.get("archives"), "vod", max_vods)
        highlights = _parse_videos(user.get("highlights"), "highlight", max_highlights)

        raw_clips = [
            *((user.get("clipsWeek") or {}).get("edges") or []),
            *((user.get("clipsMonth") or {}).get("edges") or []),
        ]
        clips: list[ChannelItem] = []
        seen_slugs: set[str] = set()
        for edge in raw_clips:
            node = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(node, dict):
                continue
            if _item_is_unavailable(node):
                continue
            owner = node.get("broadcaster") if isinstance(node.get("broadcaster"), dict) else (
                node.get("owner") if isinstance(node.get("owner"), dict) else {}
            )
            owner_login = str(owner.get("login") or "").strip().lower()
            if owner_login and owner_login != login:
                continue
            slug = str(node.get("slug") or "").strip()
            dur = float(node.get("durationSeconds") or 0.0)
            if not slug or slug in seen_slugs or dur < MIN_SOURCE_SECONDS:
                continue
            seen_slugs.add(slug)
            vnode = node.get("video") if isinstance(node.get("video"), dict) else {}
            off = node.get("videoOffsetSeconds")
            clips.append(ChannelItem(
                platform="twitch",
                kind="clip",
                item_id=slug,
                url=f"https://clips.twitch.tv/{slug}",
                title=str(node.get("title") or "").strip(),
                channel=login,
                duration_s=dur,
                published_at=str(node.get("createdAt") or ""),
                view_count=int(node.get("viewCount") or 0),
                category=str((node.get("game") or {}).get("name") or "").strip(),
                vod_id=str(vnode.get("id") or ""),
                vod_offset_s=float(off) if off is not None else None,
            ))
        clips.sort(key=lambda x: (x.view_count, _sort_ts(x.published_at)), reverse=True)
        clips = clips[:max(0, int(max_clips))]

        if not vods and not highlights and not clips:
            code = "still_live" if is_live else "no_vods"
            reason = (
                f"Twitch channel '{login}' is currently live and has no finished public VODs, highlights, or clips."
                if is_live
                else f"Twitch channel '{login}' has no public VODs, highlights, or clips."
            )
            return ChannelListing("twitch", login, is_live=is_live, code=code, reason=reason)
        return ChannelListing("twitch", login, vods=vods, highlights=highlights, clips=clips,
                              is_live=is_live, code="ok", reason="")
    except VodUnavailable as e:
        return ChannelListing("twitch", channel.lower(), code=e.code, reason=e.reason)
    finally:
        if own:
            http.close()


# ---------------------------------------------------------------------------
# Kick public API helpers (unauthenticated)

def _kick_get_json(
    client: httpx.Client,
    url: str,
    pacer: _Pacer,
    *,
    params: dict[str, Any] | None = None,
) -> Any:
    if not pacer.wait_slot():
        if pacer.rate_limited:
            raise VodUnavailable("rate_limited", "Kick rate-limited public requests; stopping politely.")
        return None
    try:
        r = client.get(
            url,
            params=params,
            headers={
                "User-Agent": PUBLIC_USER_AGENT,
                "Accept": "application/json",
            },
        )
    except httpx.HTTPError as e:
        raise VodUnavailable("network", f"Kick public request failed: {type(e).__name__}") from None
    pacer.check_status(r.status_code, "kick")
    if r.status_code == 404:
        return None
    if r.status_code >= 400:
        raise VodUnavailable("network", f"Kick public request returned HTTP {r.status_code}.")
    try:
        return r.json()
    except ValueError:
        return None


def _kick_list_channel(
    channel: str,
    *,
    max_vods: int = CHANNEL_MAX_VODS,
    max_highlights: int = CHANNEL_MAX_HIGHLIGHTS,
    max_clips: int = CHANNEL_MAX_CLIPS,
    client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> ChannelListing:
    del max_highlights  # Kick does not separate highlights from VODs
    own = client is None
    http = client or _default_http_client()
    pacer = _Pacer(max_requests=MAX_CHANNEL_REQUESTS, sleep=sleep)
    slug = channel.lower()
    try:
        ch_data = _kick_get_json(http, f"{KICK_API_V2}/channels/{slug}", pacer)
        if not isinstance(ch_data, dict) or not ch_data.get("id"):
            return ChannelListing("kick", slug, code="deleted_or_expired",
                                  reason=f"Kick channel '{slug}' does not exist or is unavailable.")
        if ch_data.get("is_banned"):
            return ChannelListing("kick", slug, code="deleted_or_expired",
                                  reason=f"Kick channel '{slug}' is banned or unavailable.")
        ch_id = str(ch_data["id"])
        is_live = bool(ch_data.get("livestream"))

        vods: list[ChannelItem] = []
        v1_vids = _kick_get_json(http, f"{KICK_WEB_API_V1}/channels/{ch_id}/videos", pacer)
        raw_vids = (v1_vids.get("data") if isinstance(v1_vids, dict) else None) or []
        if not raw_vids:
            v2_vids = _kick_get_json(http, f"{KICK_API_V2}/channels/{slug}/videos", pacer)
            if isinstance(v2_vids, list):
                raw_vids = v2_vids
        for entry in raw_vids:
            if not isinstance(entry, dict):
                continue
            if _item_is_unavailable(entry):
                continue
            ch_obj = entry.get("channel") if isinstance(entry.get("channel"), dict) else {}
            entry_slug = str(ch_obj.get("slug") or entry.get("channel_slug") or "").strip().lower()
            if entry_slug and entry_slug != slug:
                continue
            video_obj = entry.get("video") if isinstance(entry.get("video"), dict) else {}
            uuid = str(entry.get("id") if _UUID_RE.match(str(entry.get("id") or "")) else video_obj.get("uuid") or "").lower()
            if not uuid or not _UUID_RE.match(uuid):
                continue
            dur_raw = float(entry.get("duration") or 0.0)
            # v2 reports duration in milliseconds (> 86400*2), v1 reports seconds
            dur_s = dur_raw / 1000.0 if (video_obj and dur_raw > 100_000.0) else dur_raw
            if dur_s < MIN_SOURCE_SECONDS:
                continue
            title = str(entry.get("title") or entry.get("session_title") or "").strip()
            pub = _iso_utc(_parse_iso_dt(entry.get("start_time") or entry.get("created_at")))
            cat_obj = entry.get("category") if isinstance(entry.get("category"), dict) else {}
            cats = entry.get("categories") if isinstance(entry.get("categories"), list) else []
            cat = str(cat_obj.get("name") or (cats[0].get("name") if cats and isinstance(cats[0], dict) else "") or "").strip()
            vods.append(ChannelItem(
                platform="kick",
                kind="vod",
                item_id=uuid,
                url=f"https://kick.com/{slug}/videos/{uuid}",
                title=title,
                channel=slug,
                duration_s=dur_s,
                published_at=pub,
                view_count=int(entry.get("viewer_count") or entry.get("views") or 0),
                category=cat,
            ))
        vods.sort(key=lambda x: _sort_ts(x.published_at), reverse=True)
        vods = vods[:max(0, int(max_vods))]

        clips: list[ChannelItem] = []
        v1_clips = _kick_get_json(http, f"{KICK_WEB_API_V1}/channels/{ch_id}/clips", pacer,
                                  params={"sort": "views", "time": "month"})
        raw_clips = ((v1_clips.get("data") or {}).get("clips") if isinstance(v1_clips, dict) else None) or []
        seen_cids: set[str] = set()
        for c in raw_clips:
            if not isinstance(c, dict):
                continue
            if _item_is_unavailable(c):
                continue
            ch_obj = c.get("channel") if isinstance(c.get("channel"), dict) else {}
            clip_slug = str(ch_obj.get("slug") or c.get("channel_slug") or "").strip().lower()
            if clip_slug and clip_slug != slug:
                continue
            cid = str(c.get("id") or "").strip()
            dur = float(c.get("duration") or 0.0)
            if not cid or cid in seen_cids or dur < MIN_SOURCE_SECONDS:
                continue
            seen_cids.add(cid)
            cat_obj = c.get("category") if isinstance(c.get("category"), dict) else {}
            clips.append(ChannelItem(
                platform="kick",
                kind="clip",
                item_id=cid,
                url=f"https://kick.com/{slug}/clips/{cid}",
                title=str(c.get("title") or "").strip(),
                channel=slug,
                duration_s=dur,
                published_at=_iso_utc(_parse_iso_dt(c.get("created_at") or c.get("started_at"))),
                view_count=int(c.get("views_count") or c.get("views") or 0),
                category=str(cat_obj.get("name") or "").strip(),
            ))
        clips.sort(key=lambda x: (x.view_count, _sort_ts(x.published_at)), reverse=True)
        clips = clips[:max(0, int(max_clips))]

        if not vods and not clips:
            code = "still_live" if is_live else "no_vods"
            reason = (
                f"Kick channel '{slug}' is currently live and has no finished public VODs or clips."
                if is_live
                else f"Kick channel '{slug}' has no public VODs or clips."
            )
            return ChannelListing("kick", slug, is_live=is_live, code=code, reason=reason)
        return ChannelListing("kick", slug, vods=vods, clips=clips, is_live=is_live, code="ok", reason="")
    except VodUnavailable as e:
        return ChannelListing("kick", slug, code=e.code, reason=e.reason)
    finally:
        if own:
            http.close()


def list_channel(
    url: str,
    *,
    max_vods: int = CHANNEL_MAX_VODS,
    max_highlights: int = CHANNEL_MAX_HIGHLIGHTS,
    max_clips: int = CHANNEL_MAX_CLIPS,
    client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> ChannelListing:
    """List a Twitch or Kick channel's newest public VODs, highlights, and top clips (TV2)."""
    ref = parse_url(url)
    if ref is None or ref.kind != "channel":
        return ChannelListing(
            ref.platform if ref else "",
            ref.channel if ref else "",
            code="unsupported",
            reason="URL is not a supported Twitch or Kick channel link.",
        )
    if ref.platform == "twitch":
        return _twitch_list_channel(
            ref.channel, max_vods=max_vods, max_highlights=max_highlights,
            max_clips=max_clips, client=client, sleep=sleep,
        )
    return _kick_list_channel(
        ref.channel, max_vods=max_vods, max_highlights=max_highlights,
        max_clips=max_clips, client=client, sleep=sleep,
    )


# ---------------------------------------------------------------------------
# HLS muted-segment parser (fallback when GQL muteInfo is absent)

def parse_hls_muted_segments(m3u8_text: str) -> list[tuple[float, float]]:
    """Extract contiguous `(start_s, end_s)` muted intervals from an HLS media playlist."""
    raw: list[tuple[float, float]] = []
    cur = 0.0
    last_dur = 0.0
    for line in (m3u8_text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#EXTINF:"):
            try:
                last_dur = float(s.split(":", 1)[1].split(",", 1)[0])
            except ValueError:
                last_dur = 0.0
            continue
        if s.startswith("#"):
            continue
        seg_start = cur
        seg_end = cur + max(0.0, last_dur)
        cur = seg_end
        last_dur = 0.0
        if "muted" in s.lower() and seg_end > seg_start:
            raw.append((seg_start, seg_end))
    return merge_intervals(raw)


def merge_intervals(intervals: list[tuple[float, float]] | tuple[tuple[float, float], ...],
                    gap: float = 0.5) -> list[tuple[float, float]]:
    """Sort and merge overlapping or adjacent `(start, end)` intervals."""
    clean = sorted((float(a), float(b)) for a, b in intervals if float(b) > float(a))
    if not clean:
        return []
    out: list[tuple[float, float]] = [clean[0]]
    for a, b in clean[1:]:
        pa, pb = out[-1]
        if a <= pb + gap:
            out[-1] = (pa, max(pb, b))
        else:
            out.append((a, b))
    return out


# ---------------------------------------------------------------------------
# Metadata inspection for VODs and clips (TV6, TV10)

_MARKETPLACE_FOOTAGE_REASON = "Use a footage link outside the marketplace."


def _reject_marketplace_metadata(info: dict[str, Any]) -> None:
    from .approval_policy import is_hand_market_url

    for field in ("webpage_url", "url"):
        link = info.get(field)
        if isinstance(link, str) and is_hand_market_url(link.strip()):
            raise VodUnavailable("unsupported", _MARKETPLACE_FOOTAGE_REASON)


def _ytdlp_extract_info(url: str, *, ydl_factory: Callable[[dict[str, Any]], Any] | None = None) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": 20,
        "retries": 2,
        "ignoreerrors": False,
    }
    _assert_no_auth_options(opts)
    if ydl_factory is None:
        import yt_dlp
        ydl_factory = yt_dlp.YoutubeDL
    with ydl_factory(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not isinstance(info, dict):
            raise VodUnavailable("deleted_or_expired", "Video metadata could not be read.")
        _reject_marketplace_metadata(info)
        return info


def inspect_vod(
    url: str,
    *,
    client: httpx.Client | None = None,
    ydl_factory: Callable[[dict[str, Any]], Any] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> VodMeta:
    """Inspect a Twitch or Kick VOD without downloading media bytes. Raises VodUnavailable on refusal (TV6)."""
    ref = parse_url(url)
    if ref is None or ref.kind != "vod":
        raise VodUnavailable("unsupported", "URL is not a supported Twitch or Kick VOD link.")
    own = client is None
    http = client or _default_http_client()
    pacer = _Pacer(max_requests=MAX_CHANNEL_REQUESTS, sleep=sleep)
    try:
        if ref.platform == "twitch":
            return _inspect_twitch_vod(ref, http, pacer, ydl_factory=ydl_factory)
        return _inspect_kick_vod(ref, http, pacer, ydl_factory=ydl_factory)
    finally:
        if own:
            http.close()


def _inspect_twitch_vod(
    ref: VodRef,
    http: httpx.Client,
    pacer: _Pacer,
    *,
    ydl_factory: Callable[[dict[str, Any]], Any] | None = None,
) -> VodMeta:
    q = [{
        "query": """query($id: ID!) {
            video(id: $id) {
                id title lengthSeconds publishedAt createdAt viewCount broadcastType status
                owner { id login displayName }
                game { name }
                muteInfo { mutedSegmentConnection { nodes { offset duration } } }
                moments(first: 50, types: [GAME_CHANGE]) {
                    edges { node { positionMilliseconds durationMilliseconds description details { ... on GameChangeMomentDetails { game { name } } } } }
                }
            }
        }""",
        "variables": {"id": ref.video_id},
    }]
    resp = _twitch_gql(http, q, pacer)
    v = ((resp[0].get("data") or {}).get("video")) if resp and isinstance(resp[0], dict) else None
    if not isinstance(v, dict) or not v.get("id"):
        raise VodUnavailable("deleted_or_expired", f"Twitch VOD {ref.video_id} was deleted, expired, or does not exist.")
    status = str(v.get("status") or "").upper()
    if status == "RECORDING":
        raise VodUnavailable("still_live", "Twitch stream is still live; waiting for the finished VOD.")

    # Verify public playback availability and chapters via logged-out yt-dlp (catches sub-only and age-gated VODs).
    try:
        info = _ytdlp_extract_info(ref.canonical_url, ydl_factory=ydl_factory)
    except VodUnavailable:
        raise
    except Exception as e:
        raise classify_ytdlp_error(str(e), "twitch") from None

    if info.get("is_live") or str(info.get("live_status") or "").lower() == "is_live":
        raise VodUnavailable("still_live", "Twitch stream is still live; waiting for the finished VOD.")
    avail = str(info.get("availability") or "public").lower()
    if avail in ("subscriber_only", "premium_only", "private", "needs_auth"):
        raise VodUnavailable("sub_only", "Twitch VOD is subscriber-only or restricted.")
    age_limit = int(info.get("age_limit") or 0)

    owner = v.get("owner") if isinstance(v.get("owner"), dict) else {}
    channel = str(owner.get("login") or info.get("uploader_id") or ref.channel or "").lower()
    display = str(owner.get("displayName") or info.get("uploader") or channel)
    duration_s = float(v.get("lengthSeconds") or info.get("duration") or 0.0)
    if duration_s < MIN_SOURCE_SECONDS:
        raise VodUnavailable("deleted_or_expired", "Twitch VOD is empty or shorter than 8 seconds.")

    # Muted intervals from GQL muteInfo
    muted_raw: list[tuple[float, float]] = []
    mute_nodes = ((v.get("muteInfo") or {}).get("mutedSegmentConnection") or {}).get("nodes") or []
    for n in mute_nodes:
        if isinstance(n, dict):
            off = float(n.get("offset") or 0.0)
            dur = float(n.get("duration") or 0.0)
            if dur > 0:
                muted_raw.append((off, off + dur))

    # HLS playlist URL (used for fallback muted detection if GQL muteInfo was empty)
    hls_url = ""
    for fmt in info.get("formats") or []:
        if isinstance(fmt, dict) and isinstance(fmt.get("url"), str) and ".m3u8" in fmt["url"]:
            hls_url = fmt["url"]
            break
    if not muted_raw and hls_url and pacer.wait_slot():
        try:
            rm = http.get(hls_url)
            pacer.check_status(rm.status_code, "twitch")
            if rm.status_code == 200:
                muted_raw = parse_hls_muted_segments(rm.text)
        except httpx.HTTPError:
            pass
    muted = tuple(merge_intervals(muted_raw))

    # Chapters from yt-dlp and GQL GAME_CHANGE moments
    chapters: list[Chapter] = []
    for ch in info.get("chapters") or []:
        if isinstance(ch, dict) and ch.get("start_time") is not None:
            cs = float(ch.get("start_time") or 0.0)
            ce = float(ch.get("end_time") or duration_s)
            if ce > cs:
                chapters.append(Chapter(cs, min(ce, duration_s), str(ch.get("title") or "").strip()))
    if not chapters:
        for edge in ((v.get("moments") or {}).get("edges") or []):
            node = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(node, dict):
                continue
            cs = float(node.get("positionMilliseconds") or 0.0) / 1000.0
            cd = float(node.get("durationMilliseconds") or 0.0) / 1000.0
            details = node.get("details") if isinstance(node.get("details"), dict) else {}
            gname = str(((details.get("game") or {}).get("name")) or node.get("description") or "").strip()
            if cd > 0:
                chapters.append(Chapter(cs, min(cs + cd, duration_s), gname))
    chapters.sort(key=lambda c: c.start_s)

    return VodMeta(
        platform="twitch",
        vod_id=str(v.get("id") or ref.video_id),
        url=ref.canonical_url,
        title=str(v.get("title") or info.get("title") or "").strip(),
        channel=channel,
        channel_display=display,
        duration_s=duration_s,
        published_at=str(v.get("publishedAt") or ""),
        created_at=str(v.get("createdAt") or v.get("publishedAt") or ""),
        category=str(((v.get("game") or {}).get("name")) or (chapters[0].title if chapters else "")).strip(),
        view_count=int(v.get("viewCount") or info.get("view_count") or 0),
        broadcast_type=str(v.get("broadcastType") or "archive").lower(),
        is_live=False,
        availability=avail,
        age_limit=age_limit,
        channel_id=str(owner.get("id") or ""),
        muted=muted,
        chapters=tuple(chapters),
        hls_url=hls_url,
        estimated_bytes_per_s=_estimate_bytes_per_s(info, duration_s),
    )


def _inspect_kick_vod(
    ref: VodRef,
    http: httpx.Client,
    pacer: _Pacer,
    *,
    ydl_factory: Callable[[dict[str, Any]], Any] | None = None,
) -> VodMeta:
    try:
        info = _ytdlp_extract_info(ref.canonical_url, ydl_factory=ydl_factory)
    except VodUnavailable:
        raise
    except Exception as e:
        raise classify_ytdlp_error(str(e), "kick") from None

    if info.get("is_live") or str(info.get("live_status") or "").lower() == "is_live":
        raise VodUnavailable("still_live", "Kick stream is still live; waiting for the finished VOD.")
    avail = str(info.get("availability") or "public").lower()
    if avail in ("subscriber_only", "sub_only", "premium_only", "private", "needs_auth"):
        raise VodUnavailable("sub_only", "Kick VOD is subscriber-only or private.")
    duration_s = float(info.get("duration") or 0.0)
    if duration_s < MIN_SOURCE_SECONDS:
        raise VodUnavailable("deleted_or_expired", "Kick VOD is empty or shorter than 8 seconds.")

    channel = str(ref.channel or info.get("uploader_id") or info.get("channel") or "").lower()
    display = str(info.get("uploader") or info.get("channel") or channel)
    channel_id = str(info.get("channel_id") or "")
    created_at = ""
    if info.get("timestamp"):
        created_at = _iso_utc(datetime.fromtimestamp(float(info["timestamp"]), tz=timezone.utc))
    category = ""
    cats = info.get("categories")
    if isinstance(cats, list) and cats:
        category = str(cats[0] or "").strip()
    livestream_id = ""

    # Enrich with Kick public channel/video metadata (for channel_id and exact start_time for chat replay & clips).
    if channel:
        try:
            ch_data = _kick_get_json(http, f"{KICK_API_V2}/channels/{channel}", pacer)
            if isinstance(ch_data, dict) and ch_data.get("id"):
                channel_id = str(ch_data["id"])
                v1 = _kick_get_json(http, f"{KICK_WEB_API_V1}/channels/{channel_id}/videos", pacer)
                for row in (v1.get("data") if isinstance(v1, dict) else None) or []:
                    if isinstance(row, dict) and str(row.get("id") or "").lower() == ref.video_id:
                        if row.get("is_live"):
                            raise VodUnavailable("still_live", "Kick stream is still live; waiting for the finished VOD.")
                        st = str(row.get("status") or "public").lower()
                        if st in ("sub_only", "subscriber_only", "private"):
                            raise VodUnavailable("sub_only", "Kick VOD is subscriber-only or private.")
                        if row.get("start_time"):
                            created_at = _iso_utc(_parse_iso_dt(row["start_time"]))
                        cat_obj = row.get("category") if isinstance(row.get("category"), dict) else {}
                        if cat_obj.get("name"):
                            category = str(cat_obj["name"]).strip()
                        break
        except VodUnavailable as e:
            if e.code in ("still_live", "sub_only", "rate_limited"):
                raise

    chapters: list[Chapter] = []
    for ch in info.get("chapters") or []:
        if isinstance(ch, dict) and ch.get("start_time") is not None:
            cs = float(ch.get("start_time") or 0.0)
            ce = float(ch.get("end_time") or duration_s)
            if ce > cs:
                chapters.append(Chapter(cs, min(ce, duration_s), str(ch.get("title") or "").strip()))
    if not chapters and category:
        chapters.append(Chapter(0.0, duration_s, category))

    canonical = f"https://kick.com/{channel}/videos/{ref.video_id}" if channel else ref.canonical_url
    return VodMeta(
        platform="kick",
        vod_id=ref.video_id,
        url=canonical,
        title=str(info.get("title") or "").strip(),
        channel=channel,
        channel_display=display,
        duration_s=duration_s,
        published_at=created_at,
        created_at=created_at,
        category=category,
        view_count=int(info.get("view_count") or 0),
        broadcast_type="archive",
        is_live=False,
        availability=avail,
        age_limit=int(info.get("age_limit") or 0),
        channel_id=channel_id,
        livestream_id=livestream_id,
        muted=(),
        chapters=tuple(chapters),
        estimated_bytes_per_s=_estimate_bytes_per_s(info, duration_s),
    )


# ---------------------------------------------------------------------------
# TV3 & TV5: Cheap public signal gathering (clips, chat replay, chapters, mutes)

def _probe_offsets(duration_s: float, clips: list[ViewerClip], chapters: tuple[Chapter, ...],
                   max_probes: int = MAX_CHAT_PROBES) -> list[float]:
    """Choose bounded probe offsets across the VOD: even grid + clip/chapter refinements."""
    if duration_s <= 0 or max_probes <= 0:
        return []
    base_n = min(max_probes, max(6, min(18, int(duration_s // 600) + 6)))
    lo = min(duration_s * 0.03, 180.0)
    hi = max(lo + 1.0, duration_s * 0.97)
    if base_n == 1:
        grid = [duration_s / 2.0]
    else:
        step = (hi - lo) / float(base_n - 1)
        grid = [lo + i * step for i in range(base_n)]

    extras: list[float] = []
    for cl in sorted(clips, key=lambda c: c.view_count, reverse=True):
        if 0.0 <= cl.offset_s < duration_s:
            extras.append(cl.offset_s)
    for ch in chapters[1:]:
        if 0.0 < ch.start_s < duration_s:
            extras.append(min(duration_s - 5.0, ch.start_s + 30.0))

    picked: list[float] = list(grid)
    for t in extras:
        if len(picked) >= max_probes:
            break
        if all(abs(t - p) >= BIN_S * 1.5 for p in picked):
            picked.append(t)
    return sorted(round(max(0.0, min(duration_s - 1.0, t)), 1) for t in picked[:max_probes])


def _score_chat_messages(offset_s: float, pairs: list[tuple[float, str]]) -> ChatProbe | None:
    if not pairs:
        return None
    times = [t for t, _ in pairs]
    span_s = max(max(times) - min(times), 1.0)
    burst = 0
    music = 0
    samples: list[str] = []
    for _, txt in pairs:
        s = (txt or "").strip()
        if not s:
            continue
        if len(samples) < 5:
            samples.append(s[:120])
        is_caps = len(s) >= 4 and sum(1 for c in s if c.isupper()) >= max(3, int(len(s) * 0.65))
        if _BURST_RE.search(s) or is_caps:
            burst += 1
        if _MUSIC_CHAT_RE.search(s):
            music += 1
    return ChatProbe(
        offset_s=float(offset_s),
        span_s=float(span_s),
        message_count=len(pairs),
        burst_count=burst,
        music_cue_count=music,
        sample_texts=tuple(samples),
    )


def gather_signals(
    meta: VodMeta,
    *,
    client: httpx.Client | None = None,
    max_chat_probes: int = MAX_CHAT_PROBES,
    sleep: Callable[[float], None] = time.sleep,
) -> VodSignals:
    """Gather cheap public signals for a VOD without downloading media bytes (TV3, TV5, TV10)."""
    own = client is None
    http = client or _default_http_client()
    max_chat_probes = min(max_chat_probes, MAX_CHAT_PROBES)  # a hard limit, whatever the caller asks (TV10)
    pacer = _Pacer(max_requests=MAX_GQL_REQUESTS_PER_VOD, sleep=sleep)
    try:
        if meta.platform == "twitch":
            return _gather_twitch_signals(meta, http, pacer, max_chat_probes=max_chat_probes)
        return _gather_kick_signals(meta, http, pacer, max_chat_probes=max_chat_probes)
    finally:
        if own:
            http.close()


def _gather_twitch_signals(
    meta: VodMeta,
    http: httpx.Client,
    pacer: _Pacer,
    *,
    max_chat_probes: int = MAX_CHAT_PROBES,
) -> VodSignals:
    clips: list[ViewerClip] = []
    if meta.channel:
        try:
            q_clips = [{
                "query": """query($login: String!) {
                    user(login: $login) {
                        clipsMonth: clips(first: 50, criteria: {period: LAST_MONTH}) {
                            edges { node { slug title durationSeconds viewCount videoOffsetSeconds video { id } } }
                        }
                        clipsWeek: clips(first: 50, criteria: {period: LAST_WEEK}) {
                            edges { node { slug title durationSeconds viewCount videoOffsetSeconds video { id } } }
                        }
                    }
                }""",
                "variables": {"login": meta.channel},
            }]
            resp = _twitch_gql(http, q_clips, pacer)
            user = ((resp[0].get("data") or {}).get("user")) if resp and isinstance(resp[0], dict) else {}
            seen: set[str] = set()
            for key in ("clipsWeek", "clipsMonth"):
                for edge in ((user or {}).get(key) or {}).get("edges") or []:
                    node = edge.get("node") if isinstance(edge, dict) else None
                    if not isinstance(node, dict):
                        continue
                    vnode = node.get("video") if isinstance(node.get("video"), dict) else {}
                    if str(vnode.get("id") or "") != meta.vod_id:
                        continue
                    slug = str(node.get("slug") or "")
                    off = node.get("videoOffsetSeconds")
                    if not slug or slug in seen or off is None:
                        continue
                    seen.add(slug)
                    clips.append(ViewerClip(
                        clip_id=slug,
                        offset_s=max(0.0, float(off)),
                        duration_s=max(1.0, float(node.get("durationSeconds") or 30.0)),
                        view_count=max(0, int(node.get("viewCount") or 0)),
                        title=str(node.get("title") or "").strip(),
                    ))
        except VodUnavailable as e:
            if e.code == "rate_limited":
                raise

    probes: list[ChatProbe] = []
    chat_note = ""
    offsets = _probe_offsets(meta.duration_s, clips, meta.chapters, max_probes=max_chat_probes)
    empty_streak = 0
    for off in offsets:
        if pacer.rate_limited or pacer.count >= pacer.max_requests:
            break
        q_chat = [{
            "query": """query($id: ID!, $offset: Int!) {
                video(id: $id) {
                    comments(contentOffsetSeconds: $offset) {
                        edges {
                            node {
                                contentOffsetSeconds
                                message { fragments { text } }
                            }
                        }
                    }
                }
            }""",
            "variables": {"id": meta.vod_id, "offset": int(off)},
        }]
        try:
            resp = _twitch_gql(http, q_chat, pacer)
        except VodUnavailable as e:
            chat_note = e.reason
            if e.code == "rate_limited":
                raise
            continue
        vid_obj = ((resp[0].get("data") or {}).get("video")) if resp and isinstance(resp[0], dict) else None
        edges = ((vid_obj or {}).get("comments") or {}).get("edges") or []
        pairs: list[tuple[float, str]] = []
        for edge in edges:
            node = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(node, dict):
                continue
            coff = float(node.get("contentOffsetSeconds") or off)
            frags = ((node.get("message") or {}).get("fragments") or [])
            text = "".join(str(f.get("text") or "") for f in frags if isinstance(f, dict)).strip()
            pairs.append((coff, text))
        if pairs:
            empty_streak = 0
            probe = _score_chat_messages(off, pairs)
            if probe is not None:
                probes.append(probe)
        else:
            empty_streak += 1
            if not probes and empty_streak >= 3:
                chat_note = "no chat replay available for this Twitch VOD; using clips and chapters"
                break

    if not probes and not chat_note:
        chat_note = "no chat replay available for this Twitch VOD; using clips and chapters"
    return VodSignals(
        meta=meta,
        clips=tuple(sorted(clips, key=lambda c: c.view_count, reverse=True)),
        chat_probes=tuple(probes),
        chapters=meta.chapters,
        muted=meta.muted,
        chat_available=bool(probes),
        chat_note=chat_note,
    )


def _gather_kick_signals(
    meta: VodMeta,
    http: httpx.Client,
    pacer: _Pacer,
    *,
    max_chat_probes: int = MAX_CHAT_PROBES,
) -> VodSignals:
    clips: list[ViewerClip] = []
    start_dt = _parse_iso_dt(meta.created_at or meta.published_at)
    end_ts = (start_dt.timestamp() + meta.duration_s) if start_dt is not None else 0.0

    if meta.channel_id and start_dt is not None:
        try:
            v1_clips = _kick_get_json(http, f"{KICK_WEB_API_V1}/channels/{meta.channel_id}/clips", pacer,
                                      params={"sort": "views", "time": "month"})
            raw_clips = ((v1_clips.get("data") or {}).get("clips") if isinstance(v1_clips, dict) else None) or []
            seen: set[str] = set()
            for c in raw_clips:
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or "")
                c_dt = _parse_iso_dt(c.get("started_at"))
                if not cid or cid in seen or c_dt is None:
                    continue
                off = c_dt.timestamp() - start_dt.timestamp()
                if -5.0 <= off < meta.duration_s:
                    seen.add(cid)
                    clips.append(ViewerClip(
                        clip_id=cid,
                        offset_s=max(0.0, off),
                        duration_s=max(1.0, float(c.get("duration") or 30.0)),
                        view_count=max(0, int(c.get("views_count") or c.get("views") or 0)),
                        title=str(c.get("title") or "").strip(),
                    ))
        except VodUnavailable as e:
            if e.code == "rate_limited":
                raise

    probes: list[ChatProbe] = []
    chat_note = ""
    if meta.channel_id and start_dt is not None:
        offsets = _probe_offsets(meta.duration_s, clips, meta.chapters, max_probes=max_chat_probes)
        empty_streak = 0
        for off in offsets:
            if pacer.rate_limited or pacer.count >= pacer.max_requests:
                break
            probe_iso = _iso_utc(datetime.fromtimestamp(start_dt.timestamp() + off, tz=timezone.utc))
            try:
                resp = _kick_get_json(http, f"{KICK_WEB_API_V1}/chat/{meta.channel_id}/history", pacer,
                                      params={"start_time": probe_iso})
            except VodUnavailable as e:
                chat_note = e.reason
                if e.code == "rate_limited":
                    raise
                continue
            msgs = ((resp.get("data") or {}).get("messages") if isinstance(resp, dict) else None) or []
            pairs: list[tuple[float, str]] = []
            for m in msgs:
                if not isinstance(m, dict):
                    continue
                mdt = _parse_iso_dt(m.get("created_at"))
                if mdt is None:
                    continue
                if mdt.timestamp() > end_ts + 30.0:
                    continue
                moff = max(0.0, mdt.timestamp() - start_dt.timestamp())
                pairs.append((moff, str(m.get("content") or "")))
            if pairs:
                empty_streak = 0
                probe = _score_chat_messages(off, pairs)
                if probe is not None:
                    probes.append(probe)
            else:
                empty_streak += 1
                if not probes and empty_streak >= 3:
                    chat_note = "no chat replay available for this Kick VOD; using clips and chapters"
                    break
    else:
        chat_note = "no chat replay timestamp available for this Kick VOD; using clips and chapters"

    if not probes and not chat_note:
        chat_note = "no chat replay available for this Kick VOD; using clips and chapters"
    return VodSignals(
        meta=meta,
        clips=tuple(sorted(clips, key=lambda c: c.view_count, reverse=True)),
        chat_probes=tuple(probes),
        chapters=meta.chapters,
        muted=meta.muted,
        chat_available=bool(probes),
        chat_note=chat_note,
    )


# ---------------------------------------------------------------------------
# TV3 & TV5: Pure mathematical stretch selection

def _unmuted_intervals(duration_s: float, muted: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if duration_s <= 0:
        return []
    merged = merge_intervals([(max(0.0, a), min(duration_s, b)) for a, b in muted], gap=0.0)
    out: list[tuple[float, float]] = []
    cur = 0.0
    for ms, me in merged:
        if ms > cur:
            out.append((cur, ms))
        cur = max(cur, me)
    if cur < duration_s:
        out.append((cur, duration_s))
    return out


def _overlaps(a: float, b: float, intervals: list[tuple[float, float]]) -> bool:
    for ms, me in intervals:
        if max(a, ms) < min(b, me):
            return True
    return False


def _near_muted(t: float, muted: list[tuple[float, float]], buffer_s: float = MUTED_BUFFER_S) -> bool:
    for ms, me in muted:
        if (ms - buffer_s) <= t <= (me + buffer_s):
            return True
    return False


def _chapter_at(t: float, chapters: tuple[Chapter, ...]) -> str:
    for ch in chapters:
        if ch.start_s <= t < ch.end_s:
            return ch.title
    return ""


def _trim_to_unmuted(center_s: float, window_s: float, duration_s: float,
                     unmuted: list[tuple[float, float]], min_len: float) -> tuple[float, float] | None:
    """Place a stretch of up to `window_s` around `center_s`, strictly inside one unmuted interval."""
    for ua, ub in unmuted:
        if ua <= center_s <= ub:
            if (ub - ua) < min_len:
                return None
            half = window_s / 2.0
            a = max(ua, center_s - half)
            b = min(ub, a + window_s)
            a = max(ua, b - window_s)
            a = max(0.0, a)
            b = min(duration_s, b)
            if (b - a) >= min_len:
                return (round(a, 2), round(b, 2))
            return None
    return None


def select_stretches(
    signals: VodSignals,
    *,
    music_ok: bool = False,
    max_stretches: int = MAX_STRETCHES_PER_VOD,
    max_total_s: float = MAX_VOD_TOTAL_S,
    window_s: float = STRETCH_WINDOW_S,
    min_stretch_s: float = MIN_STRETCH_S,
    max_stretch_s: float = MAX_STRETCH_S,
    min_gap_s: float = MIN_STRETCH_GAP_S,
) -> list[Stretch]:
    """Select bounded, disjoint, unmuted stretches ranked by public signals and music preference (TV3, TV5)."""
    D = float(signals.meta.duration_s)
    if D < min_stretch_s or max_stretches <= 0 or max_total_s < min_stretch_s:
        return []
    win = max(min_stretch_s, min(float(window_s), float(max_stretch_s), float(max_total_s)))
    muted = merge_intervals(list(signals.muted), gap=0.0)
    unmuted = _unmuted_intervals(D, muted)
    usable_unmuted = [(a, b) for a, b in unmuted if (b - a) >= min_stretch_s]
    if not usable_unmuted:
        return []

    n_bins = max(1, int(math.ceil(D / BIN_S)))
    clip_bins = [0.0] * n_bins
    dens_bins = [0.0] * n_bins
    burst_bins = [0.0] * n_bins
    chap_bins = [0.0] * n_bins
    music_chat_bins = [0.0] * n_bins
    bin_reasons: list[set[str]] = [set() for _ in range(n_bins)]

    # Signal A: viewer clips with VOD offsets and view counts
    for cl in signals.clips:
        w = math.log1p(max(cl.view_count, 1))
        lo_b = max(0, int((cl.offset_s - 15.0) // BIN_S))
        hi_b = min(n_bins - 1, int((cl.offset_s + cl.duration_s + 15.0) // BIN_S))
        for i in range(lo_b, hi_b + 1):
            clip_bins[i] += w
            bin_reasons[i].add("viewer_clips")
    max_clip = max(clip_bins) if clip_bins else 0.0
    if max_clip > 0:
        clip_bins = [v / max_clip for v in clip_bins]

    # Signal B: chat density and laughter/hype bursts (normalized against VOD median)
    if signals.chat_probes:
        densities = [p.density for p in signals.chat_probes]
        bursts = [p.burst_rate for p in signals.chat_probes]
        med_d = max(statistics.median(densities), 0.1)
        med_b = max(statistics.median(bursts), 0.05)
        for p in signals.chat_probes:
            b_idx = max(0, min(n_bins - 1, int(p.offset_s // BIN_S)))
            nd = min(3.0, p.density / med_d) / 3.0
            nb = min(3.0, p.burst_rate / med_b) / 3.0
            # Spread probe gently to immediate neighbor bins so peak centering is smooth
            for delta, decay in ((0, 1.0), (-1, 0.45), (1, 0.45)):
                j = b_idx + delta
                if 0 <= j < n_bins:
                    if nd * decay > dens_bins[j]:
                        dens_bins[j] = nd * decay
                    if nb * decay > burst_bins[j]:
                        burst_bins[j] = nb * decay
                    if p.music_ratio >= 0.15:
                        music_chat_bins[j] = max(music_chat_bins[j], p.music_ratio * decay)
                    if delta == 0:
                        if nd >= 0.45:
                            bin_reasons[j].add("chat_density")
                        if nb >= 0.45:
                            bin_reasons[j].add("hype_burst")

    # Signal C: chapter / game changes
    if len(signals.chapters) > 1:
        for ch in signals.chapters[1:]:
            b_idx = max(0, min(n_bins - 1, int(ch.start_s // BIN_S)))
            for j in range(b_idx, min(n_bins, b_idx + 2)):
                chap_bins[j] = max(chap_bins[j], 1.0)
                bin_reasons[j].add("chapter_change")

    # Combine with TV5 copyrighted-music preference
    scores: list[tuple[float, int]] = []
    for i in range(n_bins):
        ba = i * BIN_S
        bb = min(D, (i + 1) * BIN_S)
        if _overlaps(ba, bb, muted):
            continue
        mid = (ba + bb) / 2.0
        raw = (W_CLIP * clip_bins[i]) + (W_DENSITY * dens_bins[i]) + (W_BURST * burst_bins[i]) + (W_CHAPTER * chap_bins[i])
        m_factor = 1.0
        if not music_ok:
            if _near_muted(mid, muted, MUTED_BUFFER_S):
                m_factor *= MUSIC_NEAR_MUTE_PENALTY
            ch_title = _chapter_at(mid, signals.chapters)
            if ch_title and _MUSIC_CHAPTER_RE.search(ch_title):
                m_factor *= MUSIC_CHAPTER_PENALTY
            if music_chat_bins[i] >= 0.15:
                m_factor *= MUSIC_CHAT_PENALTY
        scores.append((raw * m_factor, i))

    scores.sort(key=lambda pair: (-pair[0], pair[1]))

    chosen: list[Stretch] = []
    used_s = 0.0
    for sc, b_idx in scores:
        if sc <= 0.0:
            break
        if len(chosen) >= max_stretches:
            break
        rem = max_total_s - used_s
        if rem < min_stretch_s:
            break
        target_w = min(win, rem, max_stretch_s)
        center = min(D, (b_idx + 0.5) * BIN_S)
        span = _trim_to_unmuted(center, target_w, D, usable_unmuted, min_stretch_s)
        if span is None:
            continue
        a, b = span
        # Check disjointness + gap against already chosen stretches
        if any(not (b + min_gap_s <= c.start or a >= c.end + min_gap_s) for c in chosen):
            continue
        # Double-check zero interior overlap with muted intervals (TV3d)
        if _overlaps(a, b, muted):
            continue
        # Local moment hints inside this stretch for the clip engine
        hints: list[dict[str, Any]] = []
        for cl in signals.clips:
            if a <= cl.offset_s <= b:
                hints.append({
                    "start_s": round(max(0.0, cl.offset_s - a), 2),
                    "end_s": round(min(b - a, cl.offset_s + cl.duration_s - a), 2),
                    "reason": f"viewer_clip:{cl.view_count}_views",
                    "score": round(math.log1p(max(cl.view_count, 1)), 3),
                })
        for p in signals.chat_probes:
            if a <= p.offset_s <= b and (p.burst_count > 0 or p.message_count >= 5):
                hints.append({
                    "start_s": round(max(0.0, p.offset_s - a), 2),
                    "end_s": round(min(b - a, p.offset_s - a + max(p.span_s, 15.0)), 2),
                    "reason": f"chat_peak:{p.message_count}msgs/{p.burst_count}hype",
                    "score": round(p.density + p.burst_rate, 3),
                })
        hints.sort(key=lambda h: float(h.get("score") or 0.0), reverse=True)
        chosen.append(Stretch(
            start=a,
            end=b,
            score=round(sc, 4),
            reasons=tuple(sorted(bin_reasons[b_idx] or {"signal_peak"})),
            category=_chapter_at(center, signals.chapters) or signals.meta.category,
            moment_hints=tuple(hints[:6]),
        ))
        used_s += (b - a)

    # TV3f: deterministic fallback when all public signals are empty
    if not chosen:
        anchors = [D * 0.25, D * 0.60] if D >= 2 * win else [D * 0.5]
        for anchor in anchors:
            if len(chosen) >= min(2, max_stretches):
                break
            rem = max_total_s - used_s
            if rem < min_stretch_s:
                break
            target_w = min(win, rem, max_stretch_s)
            span = _trim_to_unmuted(anchor, target_w, D, usable_unmuted, min_stretch_s)
            if span is None:
                continue
            a, b = span
            if any(not (b + min_gap_s <= c.start or a >= c.end + min_gap_s) for c in chosen):
                continue
            if _overlaps(a, b, muted):
                continue
            chosen.append(Stretch(
                start=a,
                end=b,
                score=0.0,
                reasons=("fallback_unmuted",),
                category=_chapter_at((a + b) / 2.0, signals.chapters) or signals.meta.category,
            ))
            used_s += (b - a)
        if not chosen:
            # Pick the longest unmuted interval if anchors missed it
            ua, ub = max(usable_unmuted, key=lambda iv: iv[1] - iv[0])
            target_w = min(win, max_total_s, max_stretch_s, ub - ua)
            mid = (ua + ub) / 2.0
            a = round(max(ua, mid - target_w / 2.0), 2)
            b = round(min(ub, a + target_w), 2)
            if (b - a) >= min_stretch_s:
                chosen.append(Stretch(
                    start=a,
                    end=b,
                    score=0.0,
                    reasons=("fallback_unmuted",),
                    category=_chapter_at(mid, signals.chapters) or signals.meta.category,
                ))

    chosen.sort(key=lambda s: s.start)
    return chosen


# ---------------------------------------------------------------------------
# TV4: Bounded yt-dlp range download + ffprobe verification

def probe_media_sync(path: Path) -> dict[str, Any]:
    """Verify video and audio streams and sync via ffprobe (TV4)."""
    cp = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration,size:stream=codec_type,codec_name,width,height,start_time,duration",
            "-of", "json", str(path),
        ],
        capture_output=True, text=True, timeout=30,
    )
    if cp.returncode != 0:
        return {"ok": False, "reason": f"ffprobe failed (exit {cp.returncode})"}
    try:
        data = json.loads(cp.stdout or "{}")
    except ValueError:
        return {"ok": False, "reason": "ffprobe returned unreadable JSON"}
    streams = data.get("streams") or []
    vstream = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"), None)
    astream = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"), None)
    fmt = data.get("format") or {}
    dur = float(fmt.get("duration") or 0.0)
    if vstream is None:
        return {"ok": False, "reason": "downloaded file has no video stream"}
    if astream is None:
        return {"ok": False, "reason": "downloaded file has no audio stream"}
    if dur < MIN_SOURCE_SECONDS:
        return {"ok": False, "reason": f"downloaded file too short ({dur:.1f}s)"}
    v_start = float(vstream.get("start_time") or 0.0)
    a_start = float(astream.get("start_time") or 0.0)
    av_skew_s = abs(v_start - a_start)
    return {
        "ok": True,
        "duration_s": round(dur, 3),
        "size_bytes": int(fmt.get("size") or path.stat().st_size),
        "width": int(vstream.get("width") or 0),
        "height": int(vstream.get("height") or 0),
        "video_codec": str(vstream.get("codec_name") or ""),
        "audio_codec": str(astream.get("codec_name") or ""),
        "av_skew_s": round(av_skew_s, 3),
    }


def _download_range_with_ytdlp(
    url: str,
    dest_dir: Path,
    stem: str,
    *,
    start_s: float | None = None,
    end_s: float | None = None,
    max_bytes: int = MAX_STRETCH_BYTES,
    ydl_factory: Callable[[dict[str, Any]], Any] | None = None,
    written_bytes_out: list[int] | None = None,
) -> Path:
    import yt_dlp
    from yt_dlp.utils import download_range_func

    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_")[:100] or "vod"
    opts: dict[str, Any] = {
        "outtmpl": str(dest_dir / f"{safe_stem}.%(ext)s"),
        "format": YTDLP_FORMAT,
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": False,
        "retries": 2,
        "fragment_retries": 2,
        "restrictfilenames": True,
        "max_filesize": int(max_bytes),
    }
    if start_s is not None and end_s is not None:
        opts["download_ranges"] = download_range_func(None, [(float(start_s), float(end_s))])
        opts["force_keyframes_at_cuts"] = False
    _assert_no_auth_options(opts)
    factory = ydl_factory or yt_dlp.YoutubeDL
    before = {p for p in dest_dir.iterdir() if p.is_file()}
    try:
        with factory(opts) as ydl:
            ydl.download([url])
    except Exception as e:
        # TV4: what a broken download already fetched counts toward the budget and does not stay on disk.
        partial = [p for p in dest_dir.iterdir() if p.is_file() and p not in before]
        if written_bytes_out is not None and partial:
            written_bytes_out.append(sum(p.stat().st_size for p in partial))
        for p in partial:
            p.unlink(missing_ok=True)
        raise classify_ytdlp_error(str(e)) from None
    after = [p for p in dest_dir.iterdir() if p.is_file() and p not in before and not p.name.endswith(".part")]
    if not after:
        # Check if file already existed with same name
        cand = dest_dir / f"{safe_stem}.mp4"
        if cand.is_file():
            after = [cand]
    if not after:
        raise VodUnavailable("network", "Range download produced no video file.")
    # Prefer the merged mp4
    mp4s = [p for p in after if p.suffix.lower() == ".mp4"]
    chosen = mp4s[0] if mp4s else max(after, key=lambda p: p.stat().st_size)
    for extra in after:
        if extra != chosen:
            extra.unlink(missing_ok=True)
    real_size = chosen.stat().st_size
    if written_bytes_out is not None:
        written_bytes_out.append(real_size)
    if real_size > max_bytes:
        chosen.unlink(missing_ok=True)
        raise VodUnavailable("network", f"Downloaded stretch exceeded size cap ({max_bytes} bytes).")
    return chosen


def _vod_source_meta(
    meta: VodMeta,
    file_path: Path,
    *,
    offset_s: float,
    end_s: float,
    stretch: Stretch | None = None,
    chat_available: bool = False,
) -> dict[str, Any]:
    return {
        "file_name": file_path.name,
        "folder_path": [],
        "origin_url": meta.url,
        "platform": meta.platform,
        "vod_source_id": f"{meta.platform}:vod:{meta.vod_id}",
        "vod_id": meta.vod_id,
        "vod_offset_s": round(float(offset_s), 3),
        "vod_end_s": round(float(end_s), 3),
        "vod_duration_s": round(float(meta.duration_s), 3),
        "channel": meta.channel,
        "channel_display": meta.channel_display,
        "title": meta.title,
        "category": (stretch.category if stretch and stretch.category else meta.category),
        "published_at": meta.published_at,
        "stretch_score": round(stretch.score, 4) if stretch else 0.0,
        "stretch_reasons": list(stretch.reasons) if stretch else ["full_short_vod"],
        "moment_hints": list(stretch.moment_hints) if stretch else [],
        "chat_available": bool(chat_available),
    }


def download_url(
    url: str,
    dest_dir: Path,
    *,
    max_items: int = 3,
    music_ok: bool = False,
    max_total_bytes: int = MAX_VOD_TOTAL_BYTES,
    meta_out: dict[Path, dict[str, Any]] | None = None,
    client: httpx.Client | None = None,
    ydl_factory: Callable[[dict[str, Any]], Any] | None = None,
    probe_fn: Callable[[Path], dict[str, Any]] = probe_media_sync,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Path]:
    """Download usable footage from a Twitch or Kick channel, VOD, highlight, or clip (TV2 to TV7)."""
    ref = parse_url(url)
    if ref is None:
        raise VodUnavailable("unsupported", "URL is not a supported Twitch or Kick link.")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    own = client is None
    http = client or _default_http_client()
    try:
        if ref.kind == "clip":
            return _download_clip(ref, dest_dir, max_total_bytes=max_total_bytes, meta_out=meta_out,
                                  ydl_factory=ydl_factory, probe_fn=probe_fn)
        if ref.kind == "vod":
            return _download_vod(ref, dest_dir, music_ok=music_ok, max_total_bytes=max_total_bytes,
                                 meta_out=meta_out, client=http, ydl_factory=ydl_factory,
                                 probe_fn=probe_fn, sleep=sleep)
        # Channel: expand to newest public VODs, highlights, then top clips (TV2, TV8).
        listing = list_channel(ref.canonical_url, client=http, sleep=sleep)
        if listing.total_items == 0:
            raise VodUnavailable(listing.code or "no_vods", listing.reason or "Channel has no public VODs or clips.")
        candidates: list[ChannelItem] = [*listing.vods, *listing.highlights, *listing.clips]
        files: list[Path] = []
        used_bytes = 0
        used_items = 0
        last_err: VodUnavailable | None = None
        for item in candidates:
            if used_items >= max(1, int(max_items)):
                break
            rem_bytes = max_total_bytes - used_bytes
            if rem_bytes <= 0:
                break
            if item.channel and item.channel.lower() != listing.channel.lower():
                continue  # TV8: strictly this channel only
            try:
                got = download_url(
                    item.url,
                    dest_dir,
                    max_items=1,
                    music_ok=music_ok,
                    max_total_bytes=rem_bytes,
                    meta_out=meta_out,
                    client=http,
                    ydl_factory=ydl_factory,
                    probe_fn=probe_fn,
                    sleep=sleep,
                )
            except VodUnavailable as e:
                last_err = e
                if e.code == "rate_limited":
                    raise
                continue
            if got:
                files.extend(got)
                used_bytes += sum(p.stat().st_size for p in got if p.is_file())
                used_items += 1
        if not files:
            if last_err is not None:
                raise last_err
            raise VodUnavailable("no_vods", f"No downloadable public VODs or clips found for {ref.channel}.")
        return files
    finally:
        if own:
            http.close()


def _download_clip(
    ref: VodRef,
    dest_dir: Path,
    *,
    max_total_bytes: int,
    meta_out: dict[Path, dict[str, Any]] | None,
    ydl_factory: Callable[[dict[str, Any]], Any] | None,
    probe_fn: Callable[[Path], dict[str, Any]],
) -> list[Path]:
    try:
        info = _ytdlp_extract_info(ref.canonical_url, ydl_factory=ydl_factory)
    except VodUnavailable:
        raise
    except Exception as e:
        raise classify_ytdlp_error(str(e), ref.platform) from None
    dur = float(info.get("duration") or 0.0)
    if dur < MIN_SOURCE_SECONDS:
        raise VodUnavailable("deleted_or_expired", "Clip is shorter than 8 seconds or unavailable.")
    est_bps = _estimate_bytes_per_s(info, dur)
    if max_total_bytes <= 0 or (est_bps > 0 and int(est_bps * dur) > max_total_bytes):
        raise VodUnavailable("network", "Estimated clip size exceeds remaining download byte budget.")
    stem = f"{ref.platform}_clip_{ref.video_id}"
    path = _download_range_with_ytdlp(
        ref.canonical_url, dest_dir, stem,
        max_bytes=min(max_total_bytes, MAX_STRETCH_BYTES),
        ydl_factory=ydl_factory,
    )
    pr = probe_fn(path)
    if not pr.get("ok"):
        path.unlink(missing_ok=True)
        raise VodUnavailable("network", str(pr.get("reason") or "clip failed ffprobe check"))
    if meta_out is not None:
        ch = str(ref.channel or info.get("uploader_id") or info.get("channel") or "").lower()
        meta_out[path.resolve()] = {
            "file_name": path.name,
            "folder_path": [],
            "origin_url": ref.canonical_url,
            "platform": ref.platform,
            "vod_source_id": f"{ref.platform}:clip:{ref.video_id}",
            "vod_id": ref.video_id,
            "vod_offset_s": 0.0,
            "vod_end_s": round(float(pr.get("duration_s") or dur), 3),
            "vod_duration_s": round(float(pr.get("duration_s") or dur), 3),
            "channel": ch,
            "channel_display": str(info.get("uploader") or info.get("channel") or ch),
            "title": str(info.get("title") or "").strip(),
            "category": str((info.get("categories") or [""])[0] if isinstance(info.get("categories"), list) else "").strip(),
            "published_at": _iso_utc(datetime.fromtimestamp(float(info["timestamp"]), tz=timezone.utc)) if info.get("timestamp") else "",
            "stretch_score": 0.0,
            "stretch_reasons": ["viewer_clip"],
            "moment_hints": [],
            "chat_available": False,
        }
    return [path]


def _download_vod(
    ref: VodRef,
    dest_dir: Path,
    *,
    music_ok: bool,
    max_total_bytes: int,
    meta_out: dict[Path, dict[str, Any]] | None,
    client: httpx.Client,
    ydl_factory: Callable[[dict[str, Any]], Any] | None,
    probe_fn: Callable[[Path], dict[str, Any]],
    sleep: Callable[[float], None],
) -> list[Path]:
    meta = inspect_vod(ref.canonical_url, client=client, ydl_factory=ydl_factory, sleep=sleep)
    # Short VOD with no muted segments can be downloaded directly within byte cap.
    if meta.duration_s <= SHORT_VOD_MAX_S and not meta.muted:
        if max_total_bytes <= 0 or (
            meta.estimated_bytes_per_s > 0 and int(meta.estimated_bytes_per_s * meta.duration_s) > max_total_bytes
        ):
            raise VodUnavailable("network", "Estimated VOD size exceeds remaining download byte budget.")
        stem = f"{meta.platform}_{meta.vod_id}_0_{int(meta.duration_s)}"
        path = _download_range_with_ytdlp(
            meta.url, dest_dir, stem,
            max_bytes=min(max_total_bytes, MAX_STRETCH_BYTES),
            ydl_factory=ydl_factory,
        )
        pr = probe_fn(path)
        if not pr.get("ok"):
            path.unlink(missing_ok=True)
            raise VodUnavailable("network", str(pr.get("reason") or "VOD failed ffprobe check"))
        if meta_out is not None:
            meta_out[path.resolve()] = _vod_source_meta(
                meta, path, offset_s=0.0, end_s=float(pr.get("duration_s") or meta.duration_s),
            )
        return [path]

    # TV3: Long VOD (or muted short VOD) -> cheap public signals first, NEVER download whole!
    signals = gather_signals(meta, client=client, sleep=sleep)
    stretches = select_stretches(signals, music_ok=music_ok)
    if not stretches:
        raise VodUnavailable("all_muted", "VOD audio is completely muted or has no usable unmuted stretch.")

    files: list[Path] = []
    used_bytes = 0
    obs_bytes = 0
    obs_duration_s = 0.0
    last_error: VodUnavailable | None = None
    for st in stretches:
        rem = max_total_bytes - used_bytes
        if rem <= 0:
            break
        obs_bps = (obs_bytes / obs_duration_s) if (obs_duration_s > 0 and obs_bytes > 0) else 0.0
        est_bps = max(meta.estimated_bytes_per_s, obs_bps)
        if est_bps > 0 and int(est_bps * st.duration) > rem:
            break
        stem = f"{meta.platform}_{meta.vod_id}_{int(st.start)}_{int(st.end)}"
        written: list[int] = []
        try:
            path = _download_range_with_ytdlp(
                meta.url, dest_dir, stem,
                start_s=st.start, end_s=st.end,
                max_bytes=min(rem, MAX_STRETCH_BYTES),
                ydl_factory=ydl_factory,
                written_bytes_out=written,
            )
        except VodUnavailable as e:
            real_written = sum(written)
            if real_written > 0:
                used_bytes += real_written
                if st.duration > 0:
                    obs_bytes += real_written
                    obs_duration_s += st.duration
            if e.code == "rate_limited":
                for done in files:  # nothing is returned, so nothing stays behind
                    done.unlink(missing_ok=True)
                raise
            last_error = e
            continue
        size = sum(written) if written else (path.stat().st_size if path.is_file() else 0)
        used_bytes += size
        if size > 0 and st.duration > 0:
            obs_bytes += size
            obs_duration_s += st.duration
        if used_bytes > max_total_bytes:
            path.unlink(missing_ok=True)
            break
        pr = probe_fn(path)
        if not pr.get("ok"):
            path.unlink(missing_ok=True)
            continue
        files.append(path)
        if meta_out is not None:
            meta_out[path.resolve()] = _vod_source_meta(
                meta, path, offset_s=st.start, end_s=st.end,
                stretch=st, chat_available=signals.chat_available,
            )
    if not files:
        raise last_error or VodUnavailable("network", "Could not download any valid stretch from the VOD.")
    return files


# ---------------------------------------------------------------------------
# TV9: Immediate usability check for any user-added source URL

def check_source_url(
    url: str,
    *,
    client: httpx.Client | None = None,
    ydl_factory: Callable[[dict[str, Any]], Any] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> SourceCheckResult:
    """Check immediately if a source URL (Twitch, Kick, YouTube, Drive, Dropbox, Frame.io, direct, local) can be used (TV9)."""
    from . import approval_policy

    raw = (url or "").strip()
    if approval_policy.is_hand_market_url(raw):
        return SourceCheckResult(False, "unknown", "unknown", "", "unsupported",
                                 _MARKETPLACE_FOOTAGE_REASON)
    if not raw:
        return SourceCheckResult(False, "", "unknown", "", "unsupported", "Source link is empty.")

    # Local path
    if "://" not in raw or raw.startswith("file://"):
        p = Path(raw.removeprefix("file://")).expanduser()
        if p.exists():
            return SourceCheckResult(True, "local", "file", str(p), "ok", "Local source exists and can be used.")
        return SourceCheckResult(False, "local", "file", str(p), "deleted_or_expired", f"Local path not found: {p}")

    # Twitch / Kick
    ref = parse_url(raw)
    if ref is not None:
        if ref.kind == "channel":
            listing = list_channel(ref.canonical_url, client=client, sleep=sleep)
            if listing.total_items > 0:
                return SourceCheckResult(
                    True, ref.platform, "channel", ref.canonical_url, "ok",
                    f"Usable {ref.platform.title()} channel '{listing.channel}': "
                    f"{len(listing.vods)} public VOD(s), {len(listing.highlights)} highlight(s), {len(listing.clips)} clip(s).",
                    details={
                        "channel": listing.channel,
                        "is_live": listing.is_live,
                        "vods": len(listing.vods),
                        "highlights": len(listing.highlights),
                        "clips": len(listing.clips),
                    },
                )
            return SourceCheckResult(
                False, ref.platform, "channel", ref.canonical_url,
                listing.code or "no_vods",
                listing.reason or f"{ref.platform.title()} channel has no usable public VODs or clips.",
                details={"channel": listing.channel, "is_live": listing.is_live},
            )
        if ref.kind == "vod":
            try:
                meta = inspect_vod(ref.canonical_url, client=client, ydl_factory=ydl_factory, sleep=sleep)
            except VodUnavailable as e:
                return SourceCheckResult(False, ref.platform, "vod", ref.canonical_url, e.code, e.reason)
            unmuted = _unmuted_intervals(meta.duration_s, list(meta.muted))
            if not any((b - a) >= MIN_STRETCH_S for a, b in unmuted) and meta.duration_s > SHORT_VOD_MAX_S:
                return SourceCheckResult(
                    False, ref.platform, "vod", meta.url, "all_muted",
                    "VOD audio is completely muted and has no usable unmuted stretch.",
                )
            return SourceCheckResult(
                True, meta.platform, "vod", meta.url, "ok",
                f"Usable {meta.platform.title()} VOD by {meta.channel_display} "
                f"({int(meta.duration_s // 60)}m {int(meta.duration_s % 60)}s, {len(meta.muted)} muted part(s)).",
                details={
                    "vod_id": meta.vod_id,
                    "channel": meta.channel,
                    "title": meta.title,
                    "duration_s": round(meta.duration_s, 1),
                    "muted_segments": len(meta.muted),
                    "chapters": len(meta.chapters),
                },
            )
        if ref.kind == "clip":
            try:
                info = _ytdlp_extract_info(ref.canonical_url, ydl_factory=ydl_factory)
            except VodUnavailable as e:
                return SourceCheckResult(False, ref.platform, "clip", ref.canonical_url, e.code, e.reason)
            except Exception as e:
                err = classify_ytdlp_error(str(e), ref.platform)
                return SourceCheckResult(False, ref.platform, "clip", ref.canonical_url, err.code, err.reason)
            dur = float(info.get("duration") or 0.0)
            if dur < MIN_SOURCE_SECONDS:
                return SourceCheckResult(False, ref.platform, "clip", ref.canonical_url, "deleted_or_expired",
                                         "Clip is shorter than 8 seconds or unavailable.")
            return SourceCheckResult(
                True, ref.platform, "clip", ref.canonical_url, "ok",
                f"Usable {ref.platform.title()} clip ({int(round(dur))}s).",
                details={"title": str(info.get("title") or ""), "duration_s": round(dur, 1)},
            )

    # Reject malformed twitch.tv or kick.com URLs clearly
    try:
        host = (urlparse(raw).netloc or "").lower().split(":", 1)[0]
    except ValueError:
        return SourceCheckResult(False, "", "unknown", raw, "unsupported", "Malformed URL.")
    if _host_matches(host, STREAM_HOSTS):
        return SourceCheckResult(
            False, "twitch" if _host_matches(host, TWITCH_HOSTS) else "kick", "unknown", raw,
            "unsupported", "Link is on Twitch/Kick but is not a supported channel, VOD, highlight, or clip URL.",
        )

    # Other supported bot sources (YouTube, Drive, Dropbox, Frame.io, direct video, other video sites)
    from . import fetch
    from .research.rank import canonical_url as research_canonical

    kind = fetch.classify(raw)
    canon = research_canonical(raw) or raw
    if kind in ("gdrive_folder", "gdrive_file", "dropbox", "bloxclips", "direct_file"):
        return SourceCheckResult(True, kind, kind, canon, "ok", f"Supported {kind} footage link.")
    if fetch.is_frameio(raw):
        try:
            share = fetch.list_frameio_share(raw, require_downloads=True, client=client)
        except Exception as e:
            known = isinstance(e, RuntimeError)
            return SourceCheckResult(False, "frameio", "frameio", canon, "deleted_or_expired" if known else "network",
                                     str(e) if known else "Could not reach Frame.io. Try again.")
        videos = [e for e in share["entries"] if e.kind == "video" and e.download_url]
        if not videos:
            return SourceCheckResult(False, "frameio", "frameio", canon, "no_vods", "This Frame.io folder has no video to download.")
        return SourceCheckResult(True, "frameio", "frameio", canon, "ok",
                                 f"Usable Frame.io footage: {len(videos)} video(s).", details={"videos": len(videos)})
    if kind == "video_site":
        try:
            opts: dict[str, Any] = {
                "quiet": True, "no_warnings": True, "skip_download": True,
                "extract_flat": "in_playlist", "playlistend": 3, "socket_timeout": 15, "retries": 1,
            }
            _assert_no_auth_options(opts)
            if ydl_factory is None:
                import yt_dlp
                ydl_factory = yt_dlp.YoutubeDL
            with ydl_factory(opts) as ydl:
                info = ydl.extract_info(raw, download=False)
            if not isinstance(info, dict):
                return SourceCheckResult(False, "video_site", "video", canon, "deleted_or_expired",
                                         "Video link returned no public metadata.")
            _reject_marketplace_metadata(info)
            return SourceCheckResult(
                True, str(info.get("extractor_key") or "video_site").lower(),
                "playlist" if info.get("entries") is not None else "video",
                canon, "ok", f"Usable video link ({str(info.get('title') or canon)[:80]}).",
            )
        except VodUnavailable as e:
            return SourceCheckResult(False, "video_site", "video", canon, e.code, e.reason)
        except Exception as e:
            err = classify_ytdlp_error(str(e))
            return SourceCheckResult(False, "video_site", "video", canon, err.code, err.reason)
    return SourceCheckResult(False, "unknown", kind, canon, "unsupported", f"Unsupported source link kind ({kind}).")
