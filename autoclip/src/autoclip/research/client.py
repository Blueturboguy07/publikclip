"""ResearchClient: the one place every research network call goes through (docs/RESEARCH.md 6.8).

Cache first, stale fallback, per-host pacing, per-run and per-campaign budgets, host cooldowns that survive restarts,
and the optional YouTube Data API. No cookies, no logins, never `search.list`."""

from __future__ import annotations

import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .. import db
from ..config import log_event
from . import store
from .extract import API_KEY_ENV, Extractor, ExtractorError, pick_allowed, redact
from .rank import host_of
from .models import iso_z, parse_ts

STAGE = "research"


class Skipped(Exception):
    """A request was not made. reason: request_budget | campaign_budget | rate_limited | offline | cache_miss."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Fetched:
    data: Any
    observed_at: datetime
    stale_h: float | None = None  # hours old when a stale entry stood in for a failed refresh, else None
    from_cache: bool = False

    @property
    def stale(self) -> bool:
        return self.stale_h is not None


class ApiError(Exception):
    pass


class YouTubeApiClient:
    """Minimal YouTube Data API v3 reader: videos.list and channels.list only (1 quota unit each). Never search.list."""

    BASE = "https://www.googleapis.com/youtube/v3"

    def __init__(self, key: str, http: Any = None) -> None:
        self._key = key
        self._http = http

    def _get(self, path: str, params: dict[str, str]) -> list[dict]:
        import httpx

        try:
            r = (self._http or httpx).get(f"{self.BASE}/{path}", params={**params, "key": self._key}, timeout=20.0)
        except Exception as e:  # noqa: BLE001
            raise ApiError(redact(type(e).__name__)) from None
        if r.status_code != 200:
            raise ApiError(f"HTTP {r.status_code}")
        try:
            return list(r.json().get("items") or [])
        except ValueError:
            raise ApiError("bad json") from None

    def videos_list(self, ids: list[str]) -> list[dict]:
        return self._get("videos", {"part": "statistics,snippet,contentDetails", "id": ",".join(ids)})

    def channels_list(self, ids: list[str]) -> list[dict]:
        return self._get("channels", {"part": "statistics", "id": ",".join(ids)})


_ISO_DUR = re.compile(r"^P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")


def iso_duration_s(text: str) -> float | None:
    m = _ISO_DUR.match(text or "")
    if not m:
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return float(d * 86400 + h * 3600 + mi * 60 + s)


class ResearchClient:
    def __init__(self, conn: sqlite3.Connection, cfg: Any, extractor: Extractor, *, now: datetime, params: dict[str, Any],
                 offline: bool = False, refresh: bool = False, sleep: Callable[[float], None] | None = None,
                 clock: Callable[[], float] | None = None, api_client: Any = None) -> None:
        self.conn, self.cfg, self.extractor, self.now, self.p = conn, cfg, extractor, now, params
        self.offline, self.refresh = offline, refresh
        self._sleep, self._clock = sleep, clock
        self.requests = 0
        self.cache_hits = 0
        self.campaign_requests = 0
        self.tripped: set[str] = set()
        self.rate_limited_hosts: list[str] = []  # tripped this run or blocked by a running cooldown
        self.ok_hosts: set[str] = set()
        self._last: dict[str, float] = {}
        self.api = api_client
        if self.api is None and os.environ.get(API_KEY_ENV):
            self.api = YouTubeApiClient(os.environ[API_KEY_ENV])
        self.api_dead = False
        self.api_units_used = 0
        self.api_calls = 0

    # ---- helpers -------------------------------------------------------------------------------------------------
    def sleep(self, s: float) -> None:
        (self._sleep or time.sleep)(s)

    def clock(self) -> float:
        return (self._clock or time.monotonic)()

    def log(self, level: str, msg: str, **fields: Any) -> None:
        log_event(self.cfg, STAGE, level, redact(msg), **{k: redact(v) if isinstance(v, str) else v for k, v in fields.items()})

    def begin_campaign(self) -> None:
        self.campaign_requests = 0

    def in_cooldown(self, host: str) -> bool:
        until = db.kv_time(self.conn, f"research:cooldown_until:{host}")
        if until is None:
            return False
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        return until > self.now

    def trip(self, host: str) -> None:
        """A rate limit, login wall or CAPTCHA on `host`: stop it for this run and set the next cooldown rung."""
        if host in self.tripped:
            return
        self.tripped.add(host)
        if host not in self.rate_limited_hosts:
            self.rate_limited_hosts.append(host)
        ladder = [float(h) for h in self.p["cooldown_h"]] or [2.0]
        try:
            level = int(db.kv_get(self.conn, f"research:cooldown_level:{host}", "-1") or -1)
        except ValueError:
            level = -1
        level = min(level + 1, len(ladder) - 1)
        db.kv_set(self.conn, f"research:cooldown_level:{host}", level)
        db.kv_set(self.conn, f"research:cooldown_until:{host}", iso_z(self.now + timedelta(hours=ladder[level])))
        self.log("warn", "host rate limited, cooling down", host=host, cooldown_h=ladder[level])

    def finish(self) -> None:
        """End of run: a host that served requests without a trip resets its cooldown ladder."""
        for host in self.ok_hosts - self.tripped:
            if not self.in_cooldown(host) and db.kv_get(self.conn, f"research:cooldown_level:{host}") is not None:
                db.kv_set(self.conn, f"research:cooldown_level:{host}", -1)

    def _pace(self, host: str) -> None:
        gap = float(self.p["min_interval_s"])
        if gap <= 0:
            self._last[host] = self.clock()
            return
        last = self._last.get(host)
        if last is not None:
            wait = gap - (self.clock() - last)
            if wait > 0:
                self.sleep(wait)
        self._last[host] = self.clock()

    # ---- the cached request ----------------------------------------------------------------------------------------
    def _fetch(self, kind: str, request: str, host: str, call: Callable[[], Any], accept: Callable[[Any], Any]) -> Fetched:
        ttl = int(self.p["cache_ttl_s"].get(kind, 10800))
        entry = store.cache_read(self.conn, kind, request)
        age_h: float | None = None
        if entry is not None:
            age_h = max((self.now - entry[1]).total_seconds() / 3600.0, 0.0)
            if not self.refresh and (self.now - entry[1]).total_seconds() <= ttl:
                self.cache_hits += 1
                return Fetched(entry[0], entry[1], None, True)
        failure: Exception | None = None
        if self.offline:
            failure = Skipped("offline")
        elif host in self.tripped or self.in_cooldown(host):
            if host not in self.rate_limited_hosts:
                self.rate_limited_hosts.append(host)
            failure = Skipped("rate_limited")
        elif self.requests >= int(self.p["max_requests_per_run"]):
            failure = Skipped("request_budget")
        elif self.campaign_requests >= int(self.p["per_campaign_requests"]):
            failure = Skipped("campaign_budget")
        else:
            self._pace(host)
            self.requests += 1
            self.campaign_requests += 1
            try:
                raw = call()
                data = accept(raw)
                store.cache_write(self.conn, kind, request, self.now, ttl, data)
                self.ok_hosts.add(host)
                return Fetched(data, self.now, None, False)
            except ExtractorError as e:
                failure = e
                if e.kind in ("rate_limited", "login_wall"):
                    self.trip(host)
                self.log("warn", "extractor error", host=host, kind=e.kind, request=kind, error=str(e)[:160])
        if entry is not None and age_h is not None and age_h <= float(self.p["max_stale_h"]):
            return Fetched(entry[0], entry[1], age_h, True)
        assert failure is not None
        raise failure

    def flat(self, url: str, limit: int) -> Fetched:
        return self._fetch("flat", f"{url}|{limit}", host_of(url), lambda: self.extractor.flat(url, limit),
                           lambda raw: [pick_allowed(e) for e in (raw or []) if isinstance(e, dict)])

    def detail(self, url: str) -> Fetched:
        return self._fetch("detail", url, host_of(url), lambda: self.extractor.detail(url),
                           lambda raw: pick_allowed(raw or {}))

    def search(self, query: str, limit: int) -> Fetched:
        return self._fetch("search", f"{query}|{limit}", "youtube.com", lambda: self.extractor.search(query, limit),
                           lambda raw: [pick_allowed(e) for e in (raw or []) if isinstance(e, dict)])

    # ---- optional YouTube Data API ---------------------------------------------------------------------------------
    def api_enabled(self) -> bool:
        return self.api is not None and not self.api_dead and not self.offline

    def _api_call(self, names: tuple[str, ...], ids: list[str]) -> list[dict]:
        today = self.now.date().isoformat()
        key = f"research:api_units:{today}"
        used = int(db.kv_get(self.conn, key, "0") or 0)
        if used + 1 > int(self.p["api_daily_units"]):
            raise ApiError("daily api unit limit reached")
        fn = next((getattr(self.api, n) for n in names if callable(getattr(self.api, n, None))), None)
        if fn is None:
            raise ApiError("api client has no such method")
        db.kv_set(self.conn, key, used + 1)
        self.api_units_used += 1
        self.api_calls += 1
        return list(fn(ids) or [])

    def api_enrich(self, items: list[dict]) -> None:
        """Fill view_count, duration and channel_follower_count of yt-dlp style dicts from the Data API when it is
        usable. Any error switches the API off for the rest of the run and falls back to yt-dlp data."""
        if not self.api_enabled():
            return
        by_id = {str(i["id"]): i for i in items if isinstance(i, dict) and i.get("id")}
        ids = [i for i in by_id if re.fullmatch(r"[A-Za-z0-9_-]{11}", i)]
        if not ids:
            return
        try:
            chans: dict[str, int | None] = {}
            for n in range(0, len(ids), 50):
                for v in self._api_call(("videos_list", "videos"), ids[n:n + 50]):
                    d = by_id.get(str(v.get("id")))
                    if d is None:
                        continue
                    st = v.get("statistics") or {}
                    if st.get("viewCount") is not None:
                        d["view_count"] = int(st["viewCount"])
                    if st.get("likeCount") is not None:
                        d["like_count"] = int(st["likeCount"])
                    dur = iso_duration_s((v.get("contentDetails") or {}).get("duration", ""))
                    if dur is not None:
                        d["duration"] = dur
                    cid = (v.get("snippet") or {}).get("channelId") or d.get("channel_id")
                    if cid:
                        d.setdefault("channel_id", cid)
                        chans[str(cid)] = None
            cids = sorted(chans)
            for n in range(0, len(cids), 50):
                for c in self._api_call(("channels_list", "channels"), cids[n:n + 50]):
                    st = c.get("statistics") or {}
                    if st.get("hiddenSubscriberCount") or st.get("subscriberCount") is None:
                        continue
                    chans[str(c.get("id"))] = int(st["subscriberCount"])
            for d in by_id.values():
                n_sub = chans.get(str(d.get("channel_id")))
                if n_sub is not None:
                    d["channel_follower_count"] = n_sub
        except Exception as e:  # noqa: BLE001  (quota, 403, network, bad shape: fall back to yt-dlp silently)
            self.api_dead = True
            self.log("warn", f"youtube data api unavailable, using yt-dlp ({type(e).__name__}: {e})")
