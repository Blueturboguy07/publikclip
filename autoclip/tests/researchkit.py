"""Helpers for the research suite (docs/RESEARCH.md). Written from the spec alone.

Seams used (all named in RESEARCH.md section 11 and 14):
  * `extractor=` : a FakeExtractor that serves canned yt-dlp shaped dicts and can raise ExtractorError on demand;
  * `now=`       : always the fixed NOW below, never the wall clock (the autoclip FakeClock is installed as well, so a
                   stray datetime.now() inside autoclip reads NOW too);
  * `time.sleep` / `time.monotonic` : replaced by a virtual clock (VirtualTime) so request spacing can be measured
                   without waiting. Default arguments bound to the real functions inside autoclip.research modules are
                   re-pointed too (the PoliteClient pattern binds `sleep=time.sleep` at definition time);
  * `yt_dlp.YoutubeDL` : replaced by FakeYoutubeDL (backed by a FakeExtractor) for tests of the default extractor
                   and of the CLI, where no extractor can be injected;
  * `opener=`    : a FakeOpener standing in for post.browser.open_profile (context manager yielding (ctx, page));
  * a temp AUTOCLIP_HOME with a real sqlite db (autoclip.db.connect).

The additive DDL of RESEARCH.md section 5 is applied (IF NOT EXISTS) after db.connect so that tests of the module do not
depend on the integrator's db.py edit; test_research_store.py proves db.connect creates the tables on its own.
"""
from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

from conftest import make_campaign
from loopclock import FakeClock

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "research"
EM_DASH = chr(8212)
EN_DASH = chr(8211)

try:  # import yt-dlp now, at collection time: under the per test subprocess guard its import fails
    import yt_dlp  # noqa: F401
    import yt_dlp.utils  # noqa: F401
except Exception:  # pragma: no cover
    pass

REAL_SLEEP = time.sleep
REAL_MONOTONIC = time.monotonic

RESEARCH_DDL = """
CREATE TABLE IF NOT EXISTS research_suggestions(
  id TEXT PRIMARY KEY,
  campaign_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('source','reference')),
  source_url TEXT NOT NULL,
  platform TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  channel_name TEXT NOT NULL DEFAULT '',
  channel_id TEXT NOT NULL DEFAULT '',
  thumbnail TEXT NOT NULL DEFAULT '',
  score REAL NOT NULL,
  reason TEXT NOT NULL,
  moments_json TEXT NOT NULL DEFAULT '[]',
  metrics_json TEXT NOT NULL DEFAULT '{}',
  related_source_url TEXT,
  status TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new','queued','used','dismissed','expired')),
  stale INTEGER NOT NULL DEFAULT 0,
  run_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(campaign_id, kind, source_url));
CREATE INDEX IF NOT EXISTS idx_rs_campaign ON research_suggestions(campaign_id, kind, status, score);
CREATE TABLE IF NOT EXISTS research_cache(
  key TEXT PRIMARY KEY, kind TEXT NOT NULL, observed_at TEXT NOT NULL, ttl_s INTEGER NOT NULL, payload_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS research_snapshots(
  url TEXT NOT NULL, observed_at TEXT NOT NULL, views INTEGER NOT NULL, PRIMARY KEY(url, observed_at));
CREATE TABLE IF NOT EXISTS research_runs(
  id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL, stats_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS source_origin(
  sha256 TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, video_url TEXT NOT NULL, suggestion_id TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS marketplace_connections(
  marketplace TEXT PRIMARY KEY, profile_dir TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
  last_checked_at TEXT, last_connected_at TEXT, created_at TEXT NOT NULL);
"""
RESEARCH_TABLES = ("research_suggestions", "research_cache", "research_snapshots", "research_runs", "source_origin",
                   "marketplace_connections")
PROTECTED_TABLES = ("campaigns", "clips", "posts", "submissions", "metrics", "account_events")

ALLOW_LIST = {"id", "title", "webpage_url", "duration", "view_count", "like_count", "comment_count", "upload_date",
              "timestamp", "channel_id", "channel", "uploader", "uploader_id", "channel_follower_count", "availability",
              "live_status", "age_limit", "language", "chapters", "heatmap", "categories", "thumbnail", "description"}
SECRET_MARKERS = ("SECRETSIG123", "SECRETCOOKIE", "googlevideo.com")


# ----------------------------------------------------------------------------------------------------------------
# small utilities
# ----------------------------------------------------------------------------------------------------------------
def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def parse_ts(s: str) -> datetime:
    d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def hours(n: float) -> timedelta:
    return timedelta(hours=n)


def sid(campaign_id: str, kind: str, url: str) -> str:
    """Suggestion id exactly as RESEARCH.md 6.10 writes it."""
    return hashlib.sha1(f"{campaign_id}|{kind}|{url}".encode()).hexdigest()[:12]


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def no_dash(*texts: Any) -> None:
    for t in texts:
        s = t if isinstance(t, str) else json.dumps(t, ensure_ascii=False, default=str)
        assert EM_DASH not in s and EN_DASH not in s, f"dash character in: {s[:200]!r}"


def attr(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field from a dataclass, a namedtuple or a dict."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def moment_tuple(m: Any) -> tuple:
    return (attr(m, "start_s"), attr(m, "end_s"), attr(m, "weight"), attr(m, "origin"))


def find_dicts_with(obj: Any, key: str) -> list[dict]:
    out: list[dict] = []
    if isinstance(obj, dict):
        if key in obj:
            out.append(obj)
        for v in obj.values():
            out.extend(find_dicts_with(v, key))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(find_dicts_with(v, key))
    return out


# ----------------------------------------------------------------------------------------------------------------
# virtual time
# ----------------------------------------------------------------------------------------------------------------
class VirtualTime:
    """A monotonic clock that only moves when somebody sleeps. Nothing waits for real."""

    def __init__(self) -> None:
        self.t = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float = 0, *_a: Any, **_k: Any) -> None:
        s = max(0.0, float(seconds or 0))
        self.sleeps.append(s)
        self.t += s

    @property
    def total_slept(self) -> float:
        return sum(self.sleeps)


def _swap_function_defaults(monkeypatch, fn, vt: VirtualTime) -> None:
    def pick(x):
        if x is REAL_SLEEP:
            return vt.sleep
        if x is REAL_MONOTONIC:
            return vt.monotonic
        return x

    d = getattr(fn, "__defaults__", None)
    if d and any(x is REAL_SLEEP or x is REAL_MONOTONIC for x in d):
        monkeypatch.setattr(fn, "__defaults__", tuple(pick(x) for x in d))
    kd = getattr(fn, "__kwdefaults__", None)
    if kd and any(x is REAL_SLEEP or x is REAL_MONOTONIC for x in kd.values()):
        monkeypatch.setattr(fn, "__kwdefaults__", {k: pick(x) for k, x in kd.items()})


def install_virtual_time(monkeypatch) -> VirtualTime:
    vt = VirtualTime()
    monkeypatch.setattr(time, "sleep", vt.sleep)
    monkeypatch.setattr(time, "monotonic", vt.monotonic)
    import importlib
    import pkgutil

    try:
        import autoclip.research as pkg

        for info in pkgutil.walk_packages(pkg.__path__, "autoclip.research."):
            with contextlib.suppress(Exception):
                importlib.import_module(info.name)
    except Exception:  # module absent: its own tests fail loudly
        pass
    for name, mod in list(sys.modules.items()):
        if not name.startswith("autoclip") or mod is None:
            continue
        for attr_name, val in list(vars(mod).items()):
            if val is REAL_SLEEP:
                monkeypatch.setattr(mod, attr_name, vt.sleep, raising=False)
            elif val is REAL_MONOTONIC:
                monkeypatch.setattr(mod, attr_name, vt.monotonic, raising=False)
            elif name.startswith("autoclip"):
                if inspect.isfunction(val) and val.__module__ == name:
                    _swap_function_defaults(monkeypatch, val, vt)
                elif inspect.isclass(val) and val.__module__ == name:
                    for member in list(vars(val).values()):
                        if inspect.isfunction(member):
                            _swap_function_defaults(monkeypatch, member, vt)
    return vt


# ----------------------------------------------------------------------------------------------------------------
# the fake yt-dlp (Extractor protocol of section 11)
# ----------------------------------------------------------------------------------------------------------------
def make_error(kind: str, message: str | None = None) -> Exception:
    from autoclip.research.extract import ExtractorError

    msg = message or f"fake extractor failure ({kind})"
    try:
        err = ExtractorError(kind=kind)
    except TypeError:
        err = ExtractorError(msg, kind=kind)
    if message:
        err.args = (message,)          # the text a real yt-dlp error would carry (tests plant URLs and keys in it)
    return err


def host_of(url: str) -> str:
    m = re.match(r"^[a-z]+://([^/?#]+)", url or "", re.I)
    if not m:
        return "local"
    parts = m.group(1).lower().split(":")[0].split(".")
    if parts[-2:] == ["youtu", "be"]:
        return "youtube.com"
    return ".".join(parts[-2:])


_VID_RE = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/live/|/embed/)([A-Za-z0-9_-]{6,})")
_CH_RE = re.compile(
    r"youtube\.com/(?:(?P<h>@[^/?#]+)|channel/(?P<c>[^/?#]+)|c/(?P<cn>[^/?#]+)|user/(?P<u>[^/?#]+))(?P<rest>/[^?#]*)?", re.I)
_PL_RE = re.compile(r"[?&]list=([A-Za-z0-9_-]+)")


def video_id_of(url: str) -> str | None:
    m = _VID_RE.search(url or "")
    return m.group(1) if m else None


@dataclass
class Call:
    method: str
    target: str
    host: str
    t: float
    limit: int | None = None


@dataclass
class Rule:
    kind: str
    host: str | None = None
    contains: str | None = None
    method: str | None = None
    after: int = 0        # let this many matching calls through first
    times: int | None = None
    message: str | None = None
    seen: int = 0
    used: int = 0

    def matches(self, c: Call) -> bool:
        return ((self.host is None or c.host == self.host) and (self.method is None or c.method == self.method)
                and (self.contains is None or self.contains.lower() in c.target.lower()))


@dataclass
class Chan:
    id: str
    handle: str
    name: str
    followers: int | None
    videos_tab: list = field(default_factory=list)   # video ids or raw stub dicts
    streams_tab: list = field(default_factory=list)
    state: str = "public"                            # public | private | gone
    aliases: set = field(default_factory=set)


class FakeExtractor:
    """Serves yt-dlp shaped dicts. Counts every call (per host) and records the virtual time of each."""

    def __init__(self, vt: VirtualTime | None = None, now_fn: Callable[[], datetime] | None = None) -> None:
        self.vt = vt
        self.now_fn = now_fn or (lambda: NOW)
        self.channels: dict[str, Chan] = {}
        self.playlists: dict[str, list[str]] = {}
        self.videos: dict[str, dict] = {}
        self.private_ids: set[str] = set()
        self.search_results: dict[str, list[str]] = {}
        self.calls: list[Call] = []
        self.rules: list[Rule] = []
        self.hook: Callable[[Call], None] | None = None
        self.flat_style = "full"      # full: flat entries carry timestamp and upload_date; sparse: they carry neither

    # ---- building the world ------------------------------------------------------------------------------
    def add_channel(self, ch: dict, videos: list[Any] = (), streams: list[Any] = (), *, state: str = "public",
                    extra_aliases: tuple[str, ...] = ()) -> Chan:
        c = Chan(ch["id"], ch["handle"], ch["name"], ch.get("followers"), state=state)
        for tab, target in ((videos, c.videos_tab), (streams, c.streams_tab)):
            for item in tab:
                if isinstance(item, dict) and "view_count" in item and "webpage_url" in item:
                    self.videos.setdefault(item["id"], item)
                    target.append(item["id"])
                elif isinstance(item, str):
                    target.append(item)
                else:
                    target.append(dict(item))
                    if str(item.get("title", "")).startswith(("[Private", "[Deleted")):
                        self.private_ids.add(item["id"])
        c.aliases = {ch["handle"].lower(), ch["id"].lower(), *(a.lower() for a in extra_aliases)}
        for a in c.aliases:
            self.channels[a] = c
        return c

    def add_videos(self, infos: list[dict]) -> None:
        for i in infos:
            self.videos[i["id"]] = i

    def add_playlist(self, list_id: str, video_ids: list[str]) -> None:
        self.playlists[list_id] = list(video_ids)

    def set_search(self, query: str, ids: list[str]) -> None:
        self.search_results[query.lower()] = list(ids)

    def fail(self, kind: str, *, host: str | None = None, contains: str | None = None, method: str | None = None,
             after: int = 0, times: int | None = None, message: str | None = None) -> Rule:
        r = Rule(kind=kind, host=host, contains=contains, method=method, after=after, times=times, message=message)
        self.rules.append(r)
        return r

    def clear_failures(self) -> None:
        self.rules.clear()

    # ---- bookkeeping -------------------------------------------------------------------------------------
    def reset_calls(self) -> None:
        self.calls.clear()

    def count(self, host: str | None = None, method: str | None = None) -> int:
        return sum(1 for c in self.calls if (host is None or c.host == host) and (method is None or c.method == method))

    @property
    def total(self) -> int:
        return len(self.calls)

    def targets(self, method: str) -> list[str]:
        return [c.target for c in self.calls if c.method == method]

    def detail_video_ids(self) -> list[str]:
        out = []
        for c in self.calls:
            if c.method == "detail":
                v = video_id_of(c.target)
                if v:
                    out.append(v)
        return out

    def search_queries(self) -> list[str]:
        return [c.target for c in self.calls if c.method == "search"]

    def gaps(self, host: str) -> list[float]:
        ts = [c.t for c in self.calls if c.host == host]
        return [b - a for a, b in zip(ts, ts[1:])]

    # ---- internals ---------------------------------------------------------------------------------------
    def _record(self, method: str, target: str, limit: int | None = None) -> Call:
        host = "youtube.com" if method == "search" else host_of(target)
        c = Call(method, target, host, self.vt.monotonic() if self.vt else 0.0, limit)
        self.calls.append(c)
        if self.hook:
            self.hook(c)
        for r in self.rules:
            if r.matches(c):
                r.seen += 1
                if r.seen > r.after and (r.times is None or r.used < r.times):
                    r.used += 1
                    raise make_error(r.kind, r.message)
        return c

    def _resolve(self, info: dict) -> dict:
        out = {}
        for k, v in info.items():
            out[k] = v(self, self.now_fn()) if callable(v) else v
        return out

    def _flat_entry(self, info: dict) -> dict:
        i = self._resolve(info)
        e = {"_type": "url", "ie_key": "Youtube", "id": i["id"], "url": i["webpage_url"], "title": i["title"],
             "duration": i.get("duration"), "view_count": i.get("view_count"), "channel": i.get("channel"),
             "channel_id": i.get("channel_id"), "uploader": i.get("uploader"), "uploader_id": i.get("uploader_id"),
             "availability": None,
             "live_status": i.get("live_status") if i.get("live_status") not in (None, "not_live") else None}
        if i.get("availability") not in (None, "public"):
            e["availability"] = i["availability"]
        if self.flat_style == "full":
            e["timestamp"] = i.get("timestamp")
            e["upload_date"] = i.get("upload_date")
        elif self.flat_style == "minimal":     # only what a bare playlist listing gives
            e = {k: e[k] for k in ("_type", "ie_key", "id", "url", "title")}
        return e

    def _channel_for(self, url: str) -> tuple[Chan | None, str]:
        m = _CH_RE.search(url or "")
        if not m:
            return None, ""
        if m.group("h"):
            key = m.group("h").lower()
        elif m.group("c"):
            key = m.group("c").lower()
        elif m.group("cn"):
            key = "c/" + m.group("cn").lower()
        else:
            key = "user/" + m.group("u").lower()
        chan = self.channels.get(key)
        if chan is None and key.startswith(("c/", "user/")):
            chan = self.channels.get("@" + key.split("/", 1)[1])
        tab = (m.group("rest") or "").strip("/").split("/")[0]
        return chan, tab

    def _channel_info(self, c: Chan) -> dict:
        return {"id": c.id, "channel_id": c.id, "channel": c.name, "uploader": c.name, "uploader_id": c.handle,
                "channel_follower_count": c.followers, "title": c.name, "_type": "playlist",
                "webpage_url": f"https://www.youtube.com/channel/{c.id}"}

    # ---- the Extractor protocol --------------------------------------------------------------------------
    def flat(self, url: str, limit: int) -> list[dict]:
        self._record("flat", url, limit)
        pl = _PL_RE.search(url or "")
        if pl and "/playlist" in url:
            ids = self.playlists.get(pl.group(1))
            if ids is None:
                raise make_error("unavailable")
            return [self._flat_entry(self.videos[v]) for v in ids if v in self.videos][:limit]
        chan, tab = self._channel_for(url)
        if chan is None:
            v = video_id_of(url)
            if v and v in self.videos:
                return [self._flat_entry(self.videos[v])]
            raise make_error("unavailable")
        if chan.state == "private":
            raise make_error("private")
        if chan.state == "gone":
            raise make_error("unavailable")
        items = chan.streams_tab if tab == "streams" else (chan.videos_tab if tab in ("", "videos") else [])
        out = []
        for it in items:
            if isinstance(it, str):
                out.append(self._flat_entry(self.videos[it]))
            else:
                out.append(dict(it))
        return out[:limit]

    def detail(self, url: str) -> dict:
        self._record("detail", url)
        v = video_id_of(url)
        if v:
            if v in self.private_ids:
                raise make_error("private")
            info = self.videos.get(v)
            if info is None:
                raise make_error("unavailable")
            if info.get("availability") == "gone":
                raise make_error("unavailable")
            return self._resolve(info)
        chan, _tab = self._channel_for(url)
        if chan is None:
            raise make_error("unavailable")
        if chan.state == "private":
            raise make_error("private")
        if chan.state == "gone":
            raise make_error("unavailable")
        return self._channel_info(chan)

    def search(self, query: str, limit: int) -> list[dict]:
        self._record("search", query, limit)
        ids = self.search_results.get(query.lower(), [])
        return [self._flat_entry(self.videos[v]) for v in ids if v in self.videos][:limit]


# ----------------------------------------------------------------------------------------------------------------
# the fake yt_dlp.YoutubeDL (for the default extractor and the CLI)
# ----------------------------------------------------------------------------------------------------------------
_KIND_TEXT = {
    "rate_limited": "ERROR: [youtube] {id}: HTTP Error 429: Too Many Requests",
    "bot_check": "ERROR: [youtube] {id}: Sign in to confirm you're not a bot. Use --cookies-from-browser or --cookies for the authentication.",
    "private": "ERROR: [youtube] {id}: Private video. Sign in if you've been granted access to this video",
    "unavailable": "ERROR: [youtube] {id}: Video unavailable",
    "network": "ERROR: Unable to download webpage: <urlopen error [Errno 8] nodename nor servname provided, or not known>",
    "login_wall": "ERROR: [Instagram] {id}: Requested content is not available, rate-limit reached or login required",
}


class YtDlpBoundary:
    """What the fake YoutubeDL saw: every options dict and every URL it was asked for."""

    def __init__(self, fx: FakeExtractor) -> None:
        self.fx = fx
        self.options: list[dict] = []
        self.urls: list[str] = []
        self.botcheck_text = False   # raise the bot-check wording instead of the 429 wording for rate_limited


def install_ytdlp(monkeypatch, fx: FakeExtractor) -> YtDlpBoundary:
    import yt_dlp
    from yt_dlp.utils import DownloadError

    boundary = YtDlpBoundary(fx)

    class FakeYoutubeDL:
        def __init__(self, params=None, auto_init=True):
            self.params = dict(params or {})
            boundary.options.append(self.params)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def sanitize_info(self, info, *a, **k):
            return info

        def extract_info(self, url, download=True, *a, **k):
            boundary.urls.append(url)
            try:
                m = re.match(r"ytsearch(\d+):(.*)$", url, re.S)
                if m:
                    return {"_type": "playlist", "entries": fx.search(m.group(2), int(m.group(1)))}
                if self.params.get("extract_flat"):
                    return {"_type": "playlist", "id": "tab", "entries": fx.flat(url, int(self.params.get("playlistend") or 100))}
                return fx.detail(url)
            except Exception as e:  # ExtractorError from the fake world becomes what yt-dlp would raise
                kind = getattr(e, "kind", None)
                if kind is None:
                    raise
                key = "bot_check" if (kind == "rate_limited" and boundary.botcheck_text) else kind
                text = _KIND_TEXT.get(key, "ERROR: {id}: failure").format(id=video_id_of(url) or "x")
                raise DownloadError(text) from None

        def download(self, *a, **k):
            raise AssertionError("research must never download media")

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYoutubeDL)
    return boundary


# ----------------------------------------------------------------------------------------------------------------
# a fake YouTube Data API client: any method call is recorded and fails with text that carries the key and a URL
# ----------------------------------------------------------------------------------------------------------------
class _ApiNode:
    """Any attribute chain on the fake API client (client.videos.list(...), client.videos_list(...), client.get(...)) records
    the dotted name and, when called, fails with text that carries the key and a URL."""

    def __init__(self, owner: "FakeApiClient", path: str) -> None:
        self._owner = owner
        self._path = path

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        return _ApiNode(self._owner, f"{self._path}.{name}")

    def __call__(self, *a: Any, **k: Any):
        o = self._owner
        o.calls.append((self._path, a, k))
        raise RuntimeError(f"{o.error}: GET https://www.googleapis.com/youtube/v3/{self._path}?part=statistics&id=abc&key={o.key}")


class FakeApiClient:
    def __init__(self, key: str = "TESTKEY123", error: str = "HTTP 403 quotaExceeded") -> None:
        self.key = key
        self.error = error
        self.calls: list[tuple[str, tuple, dict]] = []
        self.accessed: list[str] = []

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        self.accessed.append(name)
        return _ApiNode(self, name)


# ----------------------------------------------------------------------------------------------------------------
# a fake browser for connections.check / connect
# ----------------------------------------------------------------------------------------------------------------
LOGGED_IN = {"url": "https://www.contentrewards.com/home", "present": (), "texts": {}, "title": "Home"}
LOGIN_LINK = {"url": "https://www.contentrewards.com/home", "present": ('a[href^="/login"]', "/login"), "texts": {},
              "title": "Home"}
LOGIN_HEADING = {"url": "https://www.contentrewards.com/home", "present": (), "texts": {"h1": ["Log in"]}, "title": "Log in"}
CAPTCHA_FRAME = {"url": "https://www.contentrewards.com/home", "present": ("recaptcha",), "texts": {}, "title": "Home"}
CAPTCHA_URL = {"url": "https://www.contentrewards.com/recaptcha/check", "present": (), "texts": {}, "title": "One moment"}
PLAIN_PAGE = {"url": "https://vyro.com/", "present": (), "texts": {}, "title": "Vyro"}
INTERACTIONS = {"click", "fill", "type", "press", "check", "dblclick", "set_input_files", "insert_text", "tap",
                "select_option", "dispatch_event", "drag_to", "hover"}


class FakeLocator:
    def __init__(self, page: "FakePage", sel: str, idx: int | None = None) -> None:
        self._page, self._sel, self._idx = page, sel, idx

    def _state(self) -> dict:
        return self._page._state()

    def _items(self) -> list[str]:
        return list(self._state()["texts"].get(self._sel, []))

    def count(self) -> int:
        self._page._guard()
        st = self._state()
        if self._sel in st["texts"]:
            return len(st["texts"][self._sel])
        return 1 if any(tok and tok in self._sel for tok in st["present"]) else 0

    @property
    def first(self):
        return FakeLocator(self._page, self._sel, 0)

    @property
    def last(self):
        return FakeLocator(self._page, self._sel, 0)

    def nth(self, i: int):
        return FakeLocator(self._page, self._sel, i)

    def inner_text(self, *a, **k) -> str:
        self._page._guard()
        items = self._items()
        return items[self._idx or 0] if items and (self._idx or 0) < len(items) else ""

    text_content = inner_text

    def all_inner_texts(self, *a, **k) -> list[str]:
        return self._items()

    def is_visible(self, *a, **k) -> bool:
        return self.count() > 0

    def wait_for(self, *a, **k) -> None:
        return None

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def fn(*a, **k):
            self._page.actions.append(name)
            return None

        return fn


class FakePage:
    """A page whose content is a timeline over virtual time: [(seconds since open, state dict), ...]."""

    def __init__(self, vt: VirtualTime, timeline: list[tuple[float, dict]], closed_at: float | None = None) -> None:
        self.vt = vt
        self.t0 = vt.t
        self.timeline = sorted(timeline, key=lambda x: x[0])
        self.closed_at = closed_at
        self.actions: list[str] = []
        self.visited: list[str] = []

    def _elapsed(self) -> float:
        return self.vt.t - self.t0

    def is_closed(self) -> bool:
        return self.closed_at is not None and self._elapsed() >= self.closed_at

    def _guard(self) -> None:
        if self.is_closed():
            raise RuntimeError("Target page, context or browser has been closed")

    def _state(self) -> dict:
        cur = self.timeline[0][1]
        for start, st in self.timeline:
            if self._elapsed() >= start:
                cur = st
        return cur

    @property
    def url(self) -> str:
        self._guard()
        return self._state()["url"]

    def title(self) -> str:
        self._guard()
        return self._state().get("title", "")

    def content(self) -> str:
        self._guard()
        return "<html></html>"

    def locator(self, sel: str, *a, **k) -> FakeLocator:
        self._guard()
        return FakeLocator(self, sel)

    def goto(self, url: str, *a, **k) -> None:
        self._guard()
        self.visited.append(url)

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def fn(*a, **k):
            self._guard()
            self.actions.append(name)
            return None

        return fn


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self._page = page

    @property
    def pages(self) -> list:
        return [] if self._page.is_closed() else [self._page]

    def close(self) -> None:
        return None

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *a, **k: None


class FakeOpener:
    """Stands in for post.browser.open_profile: opener(profile_dir, *, headless=..., cfg=...) -> context manager of (ctx, page)."""

    def __init__(self, vt: VirtualTime, timeline: list[tuple[float, dict]] | dict, *, closed_at: float | None = None,
                 busy: bool = False) -> None:
        self.vt = vt
        self.timeline = [(0.0, timeline)] if isinstance(timeline, dict) else list(timeline)
        self.closed_at = closed_at
        self.busy = busy
        self.calls: list[dict] = []
        self.pages: list[FakePage] = []

    def __call__(self, profile_dir, *a, **kw):
        self.calls.append({"profile_dir": Path(str(profile_dir)), "args": a, "kwargs": kw})
        if self.busy:
            from autoclip.post.browser import ProfileBusy

            raise ProfileBusy("profile in use")
        page = FakePage(self.vt, self.timeline, self.closed_at)
        self.pages.append(page)

        @contextlib.contextmanager
        def cm():
            yield FakeContext(page), page

        return cm()

    @property
    def interactions(self) -> list[str]:
        return [a for p in self.pages for a in p.actions if a in INTERACTIONS]


# ----------------------------------------------------------------------------------------------------------------
# environment
# ----------------------------------------------------------------------------------------------------------------
@dataclass
class Renv:
    home: Path
    cfg: Any
    conn: Any
    seed: Any
    clock: Any
    vt: VirtualTime
    native_tables: set
    monkeypatch: Any

    def at(self, when: datetime) -> datetime:
        self.clock.set(when)
        return when

    def add_campaign(self, cid: str = "cr-1", *, title: str = "Clip the Tour Podcast", urls: list[str] | None = None,
                     brief: str = "Clip the best moments of the podcast episode and add captions.", score: float = 50.0,
                     status: str = "open", **over):
        from autoclip import db

        fields = dict(id=cid, title=title, source_footage_urls=list(urls or []), brief_text=brief, score=score,
                      platforms=["instagram"], ends_at="2026-12-30T00:00:00+00:00")
        fields.update(over)
        c = make_campaign(**fields)
        db.save_campaign(self.conn, c, status=status)
        return c

    def run(self, fx, *, now: datetime | None = None, **kw):
        from autoclip import research

        when = now or NOW
        self.clock.set(when)
        return research.run(self.conn, self.cfg, now=when, extractor=fx, **kw)

    def rows(self, sql: str, params: tuple = ()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def suggestions(self, campaign_id: str | None = None, kind: str | None = None, statuses=None) -> dict[str, Any]:
        """All rows keyed by source_url (any status unless `statuses` says otherwise)."""
        from autoclip import research

        st = tuple(statuses or ("new", "queued", "used", "dismissed", "expired"))
        out = research.list_suggestions(self.conn, campaign_id=campaign_id, kind=kind, statuses=st, limit=500)
        return {s.source_url: s for s in out}

    def stats(self, result) -> dict:
        row = self.conn.execute("SELECT stats_json FROM research_runs WHERE id=?", (result.run_id,)).fetchone()
        assert row is not None, "no research_runs row for the run"
        return json.loads(row["stats_json"])

    def kv(self, key: str):
        from autoclip import db

        return db.kv_get(self.conn, key)

    def logs_text(self) -> str:
        out = []
        if self.cfg.logs_dir.exists():
            for p in sorted(self.cfg.logs_dir.rglob("*")):
                if p.is_file():
                    out.append(p.read_text(encoding="utf-8", errors="replace"))
        return "\n".join(out)

    def protected(self) -> dict[str, list]:
        snap = {}
        for t in PROTECTED_TABLES:
            snap[t] = [tuple(r) for r in self.conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall()]
        return snap

    def seed_activity(self) -> None:
        """Rows in every table research must never touch."""
        s = self.seed
        pid = s.post("ig1", NOW - timedelta(hours=5), campaign_id="cr-1")
        s.submission(pid, "cr-1")
        self.conn.execute("INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES (?,?,?,?,?,?)",
                          (pid, iso(NOW), 412, 12, 3, "public"))
        s.event("ig1", NOW - timedelta(days=2), "challenge", "seeded")
        self.conn.commit()


@pytest.fixture
def renv_factory(tmp_path, monkeypatch):
    """renv_factory(research={...}, accounts=[...], settings={...}) -> Renv. One home per call."""
    from autoclip import config, db

    made: list[Renv] = []

    def _make(research: dict | None = None, accounts: list[dict] | None = None, settings: dict | None = None,
              home_name: str = "home") -> Renv:
        home = tmp_path / home_name
        home.mkdir(exist_ok=True)
        monkeypatch.setenv("AUTOCLIP_HOME", str(home))
        monkeypatch.setenv("PUBLIKCLIP_REPO", str(tmp_path / "publikclip"))
        monkeypatch.delenv("AUTOCLIP_YOUTUBE_API_KEY", raising=False)
        st: dict[str, Any] = dict(settings or {})
        if research is not None:
            st["research"] = dict(research)
        doc: dict[str, Any] = {"settings": st}
        if accounts:
            keyed = []
            for a in accounts:
                a = dict(a)
                a.setdefault("profile_dir", str(home / "profiles" / a["id"]))
                a.setdefault("active_hours", [0, 23])
                (home / "profiles" / a["id"]).mkdir(parents=True, exist_ok=True)
                keyed.append(a)
            doc["accounts"] = keyed
        (home / "accounts.yaml").write_text(json.dumps(doc, indent=2))  # JSON is valid YAML
        cfg = config.load()
        clock = FakeClock(NOW).install(monkeypatch)
        vt = install_virtual_time(monkeypatch)
        conn = db.connect(cfg)
        native = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        conn.executescript(RESEARCH_DDL)
        conn.commit()
        env = Renv(home=home, cfg=cfg, conn=conn, seed=_seeder(conn), clock=clock, vt=vt, native_tables=native,
                   monkeypatch=monkeypatch)
        made.append(env)
        return env

    yield _make
    for e in made:
        with contextlib.suppress(Exception):
            e.conn.close()


def _seeder(conn):
    from conftest import Seeder

    return Seeder(conn)


@pytest.fixture
def renv(renv_factory) -> Renv:
    return renv_factory()


# ----------------------------------------------------------------------------------------------------------------
# row and world builders
# ----------------------------------------------------------------------------------------------------------------
def insert_suggestion(conn, campaign_id: str, kind: str, url: str, *, score: float = 10.0, status: str = "new",
                      title: str = "A video", channel: str = "A Channel", reason: str = "Saved.", moments: list | None = None,
                      metrics: dict | None = None, related: str | None = None, stale: int = 0, created: datetime = NOW,
                      updated: datetime | None = None, id: str | None = None, platform: str = "youtube",
                      requires_join: bool = False, run_id: str | None = None) -> str:
    m = dict(metrics or {})
    if kind == "source":
        m.setdefault("requires_join", requires_join)
    rid = id or sid(campaign_id, kind, url)
    conn.execute(
        "INSERT INTO research_suggestions(id,campaign_id,kind,source_url,platform,title,channel_name,channel_id,thumbnail,score,"
        "reason,moments_json,metrics_json,related_source_url,status,stale,run_id,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (rid, campaign_id, kind, url, platform, title, channel, "UCseeded", "", score, reason, json.dumps(moments or []),
         json.dumps(m), related, status, stale, run_id, iso(created), iso(updated or created)))
    conn.commit()
    return rid


def make_channel(key: str, *, followers: int | None = 50000, name: str | None = None) -> dict:
    h = hashlib.sha1(key.encode()).hexdigest()
    return {"id": "UC" + h[:22], "handle": f"@{key}", "name": name or key.replace("_", " ").title(), "followers": followers}


def vid_for(key: str) -> str:
    import base64

    return base64.urlsafe_b64encode(hashlib.sha1(key.encode()).digest())[:11].decode()


def make_info(key: str, ch: dict, *, age_h: float, views: int | None, dur: int = 1800, title: str | None = None,
              now: datetime = NOW, **over) -> dict:
    v = vid_for(key)
    when = now - timedelta(hours=age_h)
    info = {
        "id": v, "title": title or f"Episode {int(hashlib.sha1(key.encode()).hexdigest()[:4], 16) % 300}: {key}",
        "webpage_url": watch_url(v), "duration": dur,
        "view_count": views, "like_count": 40, "comment_count": 4, "upload_date": when.strftime("%Y%m%d"),
        "timestamp": int(when.timestamp()), "channel_id": ch["id"], "channel": ch["name"], "uploader": ch["name"],
        "uploader_id": ch["handle"], "channel_follower_count": ch["followers"], "availability": "public",
        "live_status": "not_live", "age_limit": 0, "language": "en", "chapters": None, "heatmap": None,
        "categories": ["Entertainment"], "thumbnail": f"https://i.ytimg.com/vi/{v}/hqdefault.jpg",
        "description": "A real looking description.",
        "formats": [{"format_id": "137", "url": f"https://rr1---sn-abc.googlevideo.com/videoplayback?sig=SECRETSIG123&id={v}"}],
        "http_headers": {"Cookie": "SID=SECRETCOOKIE"},
    }
    info.update(over)
    return info


@dataclass
class CaseWorld:
    url: str
    cand_id: str
    cand_url: str
    infos: list
    channel: dict


SPEC_RATES = (4, 6, 8, 10, 10, 12, 14)    # the baseline set of the worked examples (median 10, n 7)
SAFE_RATES = (4, 6, 8, 10, 10, 12, 12)     # same median and n, but no baseline video qualifies as a source itself


def add_case_channel(fx: FakeExtractor, key: str, candidate: dict | None, *, rates=SAFE_RATES,
                     base_age_h: float = 100, dur: int = 1800) -> CaseWorld:
    """One channel: a baseline set of videos at the given lifetime rates and ONE candidate (a dict for make_info)."""
    ch = make_channel(key)
    infos = []
    for n, r in enumerate(rates):
        infos.append(make_info(f"{key}_base{n}", ch, age_h=base_age_h, views=int(round(r * base_age_h)), dur=dur,
                               title=f"Episode {200 + n}: the {key} archive part {n}"))
    cand = None
    if candidate is not None:
        c = dict(candidate)
        cand = make_info(f"{key}_cand", ch, age_h=c.pop("age_h"), views=c.pop("views"), dur=c.pop("dur", dur),
                         title=c.pop("title", f"The {key} breakout episode"), **c)
        infos.append(cand)
    infos.sort(key=lambda i: -i["timestamp"])
    fx.add_channel(ch, videos=infos)
    cid = cand["id"] if cand else ""
    return CaseWorld(url=f"https://www.youtube.com/{ch['handle']}", cand_id=cid, cand_url=watch_url(cid) if cid else "",
                     infos=infos, channel=ch)


def add_tour_world(fx: FakeExtractor, *, with_hub: bool = True) -> dict:
    """The 26 video channel of RESEARCH.md section 14 (channel A) and, optionally, the faster channel B."""
    doc = load_fixture("channel_tour_podcast")
    details = doc["details"]

    def entries(tab):
        return [details[e["id"]] if e["id"] in details else e for e in tab]

    fx.add_channel(doc["channel"], videos=entries(doc["videos_tab"]), streams=entries(doc["streams_tab"]))
    fx.add_videos(list(details.values()))
    if with_hub:
        hub = load_fixture("channel_reaction_hub")
        fx.add_channel(hub["channel"], videos=[hub["details"][e["id"]] for e in hub["videos_tab"]])
        fx.add_videos(list(hub["details"].values()))
    return doc


def add_reference_world(fx: FakeExtractor, *, skip: tuple[str, ...] = ()) -> dict:
    doc = load_fixture("search_small_accounts")
    fx.add_videos(list(doc["videos"].values()))
    skipped = {doc["keys"][k] for k in skip}
    for q, ids in doc["queries"].items():
        fx.set_search(q, [i for i in ids if i not in skipped])
    return doc


TOUR_URL = "https://www.youtube.com/@TheTourPodcast"
HUB_URL = "https://www.youtube.com/@ReactionHubOfficial"
TOUR_NAME = "The Tour Podcast"


def tour_ids() -> dict:
    return load_fixture("channel_tour_podcast")["ids"]


# ----------------------------------------------------------------------------------------------------------------
# dataclasses of section 11 (the spec does not say which module of the package exports them: look in the usual places)
# ----------------------------------------------------------------------------------------------------------------
def research_class(name: str):
    import importlib

    for mod_name in ("autoclip.research", "autoclip.research.types", "autoclip.research.models", "autoclip.research.extract",
                     "autoclip.research.allowed", "autoclip.research.store", "autoclip.research.rank"):
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        if hasattr(mod, name):
            return getattr(mod, name)
    raise AssertionError(f"{name} is not exported by autoclip.research or its usual submodules")


def video_meta(info: dict, **over):
    """A VideoMeta (section 11) built from a yt-dlp shaped info dict, observed at NOW."""
    cls = research_class("VideoMeta")
    ts = info.get("timestamp")
    fields = dict(
        id=info["id"], url=info.get("webpage_url") or watch_url(info["id"]), title=info.get("title", ""),
        channel_id=info.get("channel_id") or "", channel=info.get("channel") or "", duration_s=info.get("duration") or 0,
        view_count=info.get("view_count"), upload_ts=datetime.fromtimestamp(ts, tz=timezone.utc) if ts else None,
        observed_at=NOW, platform="youtube", availability=info.get("availability") or "public",
        language=info.get("language"), age_limit=info.get("age_limit") or 0, followers=info.get("channel_follower_count"),
        chapters=info.get("chapters") or [], heatmap=info.get("heatmap") or [], description=info.get("description") or "",
        thumbnail=info.get("thumbnail") or "", live_status=info.get("live_status") or "not_live")
    fields.update(over)
    return cls(**fields)


# ----------------------------------------------------------------------------------------------------------------
# CLI helper
# ----------------------------------------------------------------------------------------------------------------
def run_cli(env: Renv, capsys, *argv: str) -> tuple[int, str, dict | None]:
    from autoclip import cli

    capsys.readouterr()
    env.monkeypatch.setenv("AUTOCLIP_HOME", str(env.home))      # how the app runs the CLI (9.2): through the environment
    code = cli.main(list(argv))
    out = capsys.readouterr().out
    last = None
    for line in reversed([ln for ln in out.splitlines() if ln.strip()]):
        if line.lstrip().startswith("{"):
            last = json.loads(line)
            break
    return int(code or 0), out, last


def single_json_line(out: str) -> dict:
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 1, f"--json must print exactly one line, got {len(lines)}: {lines[:3]!r}"
    assert lines[0].lstrip().startswith("{")
    return json.loads(lines[0])
