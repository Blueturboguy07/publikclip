"""Polite HTTP client for public pages: one request per 3 s, generic UA, no cookies, no /api/."""

from __future__ import annotations

import threading
import time
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

# A generic client string. No personal information, no spoofed browser identity.
DEFAULT_UA = "Mozilla/5.0 (compatible; generic-http-client/1.0)"
MIN_INTERVAL_S = 3.0

# Paths robots.txt disallows on contentrewards.com (read 2026-11-25), clipster.com and vyro.com (2026-12-01). Never fetched.
BLOCKED_PREFIXES = (
    "/api/", "/c/api/", "/dev/", "/home", "/onboarding", "/partners", "/refer",
    "/session-profile", "/confirmation", "/book-a-demo/start",
    # clipster.com robots.txt (read 2026-12-01): /api /auth /desktop /earnings /notifications. vyro.com: /admin.
    "/auth", "/desktop", "/earnings", "/notifications", "/admin",
)


class FetchBlocked(Exception):
    """Raised when a URL is refused (disallowed path) or the site asks us to stop."""


class PoliteClient:
    """GET-only client with a global rate limit.

    `sleep` and `clock` are injectable so tests can run without real waiting. When not given they are looked up
    at call time (time.sleep, time.monotonic), so patching the time module also reaches a client built earlier.
    After a 403 or 429 the client trips (stops all further requests for the run)
    instead of hammering the site.
    """

    def __init__(
        self,
        user_agent: str = DEFAULT_UA,
        min_interval_s: float = MIN_INTERVAL_S,
        timeout_s: float = 30.0,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        transport: httpx.BaseTransport | None = None,
        retries: int = 2,
    ) -> None:
        self.min_interval_s = float(min_interval_s)
        self._sleep_fn = sleep
        self._clock_fn = clock
        self.timeout_s = float(timeout_s)
        self._last: float | None = None
        self._lock = threading.Lock()
        self._retries = retries
        self.tripped: str | None = None
        self.request_count = 0
        self._client = httpx.Client(
            headers={"User-Agent": user_agent, "Accept": "text/html,application/xml;q=0.9,*/*;q=0.8",
                     "Accept-Language": "en-US,en;q=0.8"},
            timeout=timeout_s,
            follow_redirects=True,
            transport=transport,
        )

    def _sleep(self, seconds: float) -> None:
        (self._sleep_fn or time.sleep)(seconds)

    def _clock(self) -> float:
        return (self._clock_fn or time.monotonic)()

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "PoliteClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @staticmethod
    def check_url(url: str) -> None:
        p = urlparse(url)
        if p.scheme not in ("http", "https"):
            raise FetchBlocked(f"unsupported scheme: {url}")
        path = p.path or "/"
        for pre in BLOCKED_PREFIXES:
            if path == pre.rstrip("/") or path.startswith(pre):
                raise FetchBlocked(f"disallowed path (robots/policy): {path}")

    def _wait(self) -> None:
        with self._lock:
            if self._last is not None:
                gap = self._clock() - self._last
                if gap < self.min_interval_s:
                    self._sleep(self.min_interval_s - gap)
            self._last = self._clock()

    def get_text(self, url: str, *, retries: int | None = None, timeout: float | None = None) -> str:
        """Fetch one public page as text. Raises FetchBlocked or httpx.HTTPError.

        `retries` and `timeout` override the client's own values for this one call only (None keeps them): a caller
        that cannot afford to wait passes retries=0 (one attempt, and no sleep after the failed attempt) and a short
        timeout (the client's own timeout is never raised)."""
        n_retries = self._retries if retries is None else max(0, int(retries))
        per_call_timeout = None if timeout is None else min(float(timeout), self.timeout_s)
        self.check_url(url)
        if self.tripped:
            raise FetchBlocked(f"client stopped: {self.tripped}")
        last_exc: Exception | None = None
        for attempt in range(n_retries + 1):
            self._wait()
            self.request_count += 1
            try:
                r = self._client.get(url) if per_call_timeout is None else self._client.get(url, timeout=per_call_timeout)
            except httpx.TransportError as e:
                last_exc = e
                if retries is None or attempt < n_retries:  # an overridden call does not sleep after its last attempt
                    self._sleep(self.min_interval_s * (attempt + 1))
                continue
            if r.status_code in (403, 429):
                self.tripped = f"HTTP {r.status_code} from {urlparse(url).netloc}"
                raise FetchBlocked(self.tripped)
            if r.status_code >= 500:
                last_exc = httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                if retries is None or attempt < n_retries:
                    self._sleep(self.min_interval_s * (attempt + 1))
                continue
            r.raise_for_status()
            return r.text
        assert last_exc is not None
        raise last_exc


    def get_json(self, url: str, *, retries: int | None = None, timeout: float | None = None) -> Any:
        """Polite JSON GET with the same path blocklist, spacing, and 403/429 tripwire as `get_text`."""
        n_retries = self._retries if retries is None else max(0, int(retries))
        per_call_timeout = None if timeout is None else min(float(timeout), self.timeout_s)
        self.check_url(url)
        if self.tripped:
            raise FetchBlocked(f"client stopped: {self.tripped}")
        last_exc: Exception | None = None
        for attempt in range(n_retries + 1):
            self._wait()
            self.request_count += 1
            try:
                kw: dict[str, Any] = {"headers": {"Accept": "application/json, text/plain, */*"}}
                if per_call_timeout is not None:
                    kw["timeout"] = per_call_timeout
                r = self._client.get(url, **kw)
            except httpx.TransportError as e:
                last_exc = e
                if retries is None or attempt < n_retries:
                    self._sleep(self.min_interval_s * (attempt + 1))
                continue
            if r.status_code in (403, 429):
                self.tripped = f"HTTP {r.status_code} from {urlparse(url).netloc}"
                raise FetchBlocked(self.tripped)
            if r.status_code >= 500:
                last_exc = httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                if retries is None or attempt < n_retries:
                    self._sleep(self.min_interval_s * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        assert last_exc is not None
        raise last_exc
