"""Comprehensive tests for the zero-agent-spend continuous reliability system."""

from __future__ import annotations

import ast
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from autoclip import connections, db, loop
from autoclip.post import browser as browser_mod
from autoclip.submit import _profile_auth, session_keepalive
from autoclip.submit.session_keepalive import (
    MARKETPLACE_KEEPALIVE,
    NEEDS_LOGIN_BACKOFF_MINUTES,
    KeepaliveResult,
    clear_needs_login_backoff,
    maybe_keepalive_marketplaces,
    needs_login_cooldown_remaining,
    record_needs_login_backoff,
    refresh_marketplace_session,
)
from autoclip.types import Campaign, ClipRecord, Submission


# ---------------------------------------------------------------------------------------------------
# Lightweight fake Playwright/Patchright objects for deterministic offline tests
# ---------------------------------------------------------------------------------------------------


class FakeLocator:
    def __init__(self, page: "FakePage", selector: str) -> None:
        self._page = page
        self._selector = selector

    @property
    def first(self) -> "FakeLocator":
        return self

    def count(self) -> int:
        return 1 if self._page.has_selector(self._selector) else 0

    def is_visible(self) -> bool:
        return self.count() > 0

    def click(self, timeout: int | None = None) -> None:
        self._page.clicks.append(self._selector)
        if self._page.on_click:
            self._page.on_click(self._page, self._selector)


class FakePage:
    def __init__(
        self,
        *,
        url: str = "",
        selectors: set[str] | None = None,
        storage_tokens: dict[str, str] | None = None,
        on_goto: Any = None,
        on_click: Any = None,
    ) -> None:
        self.url = url
        self.selectors: set[str] = set(selectors or ())
        self.storage_tokens = dict(storage_tokens or {})
        self.on_goto = on_goto
        self.on_click = on_click
        self.clicks: list[str] = []
        self.gotos: list[str] = []
        self.listeners: dict[str, list[Any]] = {}
        self._closed = False

    def has_selector(self, selector: str) -> bool:
        if selector in self.selectors:
            return True
        # Support comma-separated CSS selectors
        for part in selector.split(","):
            if part.strip() in self.selectors:
                return True
        return False

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 20_000) -> None:
        self.url = url
        self.gotos.append(url)
        if self.on_goto:
            self.on_goto(self, url)

    def on(self, event: str, fn: Any) -> None:
        self.listeners.setdefault(event, []).append(fn)

    def emit_request(self, headers: dict[str, str]) -> None:
        class _Req:
            def __init__(self, h: dict[str, str]) -> None:
                self.headers = h

        for fn in self.listeners.get("request", []):
            fn(_Req(headers))

    def evaluate(self, _script: str) -> dict[str, str]:
        return dict(self.storage_tokens)

    def wait_for_timeout(self, _ms: int) -> None:
        pass

    def is_closed(self) -> bool:
        return self._closed


class FakeContext:
    def __init__(self, page: FakePage, cookies_seq: list[list[dict[str, Any]]] | None = None) -> None:
        self.pages = [page]
        self._cookies_seq = list(cookies_seq or [[]])
        self._cookie_calls = 0

    def cookies(self) -> list[dict[str, Any]]:
        idx = min(self._cookie_calls, len(self._cookies_seq) - 1)
        self._cookie_calls += 1
        return list(self._cookies_seq[idx])


def _init_profile_dir(cfg: Any, marketplace: str) -> Path:
    pdir = Path(connections.profile_dir_for(cfg, marketplace))
    (pdir / "Default" / "Network").mkdir(parents=True, exist_ok=True)
    return pdir


# ---------------------------------------------------------------------------------------------------
# 1. Zero LLM / agent spend static verification (AST + source check)
# ---------------------------------------------------------------------------------------------------


def test_session_keepalive_has_zero_llm_or_agent_imports():
    mod_path = Path(session_keepalive.__file__).resolve()
    source = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    forbidden_modules = {
        "anthropic",
        "openai",
        "google",
        "genai",
        "gemini",
        "claude",
        "litellm",
        "langchain",
        "llama_index",
        "selfheal",
        "vertexai",
        "bedrock",
        "cohere",
        "mistralai",
    }

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.lower())
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.lower())
            for alias in node.names:
                imported.add(alias.name.lower())

    for name in imported:
        for bad in forbidden_modules:
            assert bad not in name, f"Forbidden LLM/agent import {name!r} found in session_keepalive.py"

    # Also confirm no LLM SDK call strings sneak in
    lower_src = source.lower()
    for token in ("anthropic(", "openai(", "generativemodel", "claude-", "gemini-"):
        assert token not in lower_src, f"Unexpected LLM token {token!r} in session_keepalive.py"


def test_marketplace_keepalive_config_matches_spec():
    assert MARKETPLACE_KEEPALIVE["clipster"]["interval_s"] == 40 * 60
    assert MARKETPLACE_KEEPALIVE["clipster"]["url"] == "https://www.clipster.com/discover"
    assert MARKETPLACE_KEEPALIVE["clipster"]["sign_in_selector"] == "button#header-sign-in-button"
    assert "Google" in MARKETPLACE_KEEPALIVE["clipster"]["google_button_selector"]
    assert MARKETPLACE_KEEPALIVE["clipster"]["logged_in_selector"] == "button#profile-menu-button"

    assert MARKETPLACE_KEEPALIVE["contentrewards"]["interval_s"] == 180 * 60
    assert MARKETPLACE_KEEPALIVE["contentrewards"]["url"] == "https://contentrewards.com/c/settings"

    assert MARKETPLACE_KEEPALIVE["vyro"]["interval_s"] == 180 * 60
    assert MARKETPLACE_KEEPALIVE["vyro"]["url"] == "https://app.vyro.com/"


# ---------------------------------------------------------------------------------------------------
# 2. Real-profile refresh & SPA hydration polling
# ---------------------------------------------------------------------------------------------------


def test_refresh_uses_real_persistent_profile_and_polls_spa_hydration(make_env):
    env = make_env()
    pdir = _init_profile_dir(env.cfg, "clipster")
    opened_paths: list[Path] = []
    sleeps: list[float] = []

    page = FakePage(url="https://www.clipster.com/discover", selectors={"button#profile-menu-button"})
    # Poll 0 (initial snapshot): empty; Poll 1: empty; Poll 2: empty; Poll 3: hydrated rotated session_token
    ctx = FakeContext(
        page,
        cookies_seq=[
            [],
            [],
            [],
            [{"domain": ".clipster.com", "name": "session_token", "value": "rotated-tok-123"}],
        ],
    )

    @contextmanager
    def fake_opener(path: Path, *, headless: bool = True, cfg: Any = None):
        opened_paths.append(Path(path))
        assert headless is True
        yield ctx, page

    res = refresh_marketplace_session(
        "clipster",
        pdir,
        cfg=env.cfg,
        headless=True,
        hydrate_timeout_ms=2000,
        poll_interval_ms=400,
        opener=fake_opener,
        sleep_fn=sleeps.append,
    )

    assert res.ok is True
    assert res.status == "refreshed"
    assert res.auth == {"session_token": "rotated-tok-123"}
    assert opened_paths == [pdir], "Must open the REAL persistent profile dir, never a temp clone"
    assert len(sleeps) >= 2, "Must poll until SPA hydrates cookies"


def test_refresh_fresh_session_returns_immediately_without_sleeping(make_env):
    env = make_env()
    pdir = _init_profile_dir(env.cfg, "clipster")
    sleeps: list[float] = []

    cookie = [{"domain": ".clipster.com", "name": "session_token", "value": "fresh-tok-999"}]
    page = FakePage(url="https://www.clipster.com/discover", selectors={"button#profile-menu-button"})
    ctx = FakeContext(page, cookies_seq=[cookie, cookie])

    @contextmanager
    def fake_opener(path: Path, *, headless: bool = True, cfg: Any = None):
        yield ctx, page

    res = refresh_marketplace_session(
        "clipster",
        pdir,
        cfg=env.cfg,
        opener=fake_opener,
        sleep_fn=sleeps.append,
    )
    assert res.ok is True
    assert res.status == "fresh"
    assert res.auth == {"session_token": "fresh-tok-999"}
    assert sleeps == []


def test_refresh_captures_bearer_header_and_localstorage_tokens(make_env):
    env = make_env()
    pdir = _init_profile_dir(env.cfg, "vyro")

    def on_goto(pg: FakePage, _url: str) -> None:
        pg.emit_request({"Authorization": "Bearer jwt-intercepted-1234567890"})

    page = FakePage(url="https://app.vyro.com/", on_goto=on_goto)
    ctx = FakeContext(page, cookies_seq=[[]])

    @contextmanager
    def fake_opener(path: Path, *, headless: bool = True, cfg: Any = None):
        yield ctx, page

    res = refresh_marketplace_session("vyro", pdir, cfg=env.cfg, opener=fake_opener, sleep_fn=lambda _: None)
    assert res.ok is True
    assert res.auth == {"bearer_token": "jwt-intercepted-1234567890"}


def test_refresh_contentrewards_logged_in_and_logged_out_detection(make_env):
    env = make_env()
    pdir = _init_profile_dir(env.cfg, "contentrewards")

    # Logged-in settings page (no a[href^="/login"])
    page_ok = FakePage(url="https://contentrewards.com/c/settings", selectors=set())
    ctx_ok = FakeContext(page_ok, cookies_seq=[[]])

    @contextmanager
    def open_ok(path: Path, *, headless: bool = True, cfg: Any = None):
        yield ctx_ok, page_ok

    res_ok = refresh_marketplace_session("contentrewards", pdir, cfg=env.cfg, opener=open_ok, sleep_fn=lambda _: None)
    assert res_ok.ok is True
    assert res_ok.status == "fresh"

    # Logged-out page showing a[href^="/login"] with OAuth disabled -> needs_human_auth
    page_out = FakePage(url="https://contentrewards.com/c/settings", selectors={'a[href^="/login"]'})
    ctx_out = FakeContext(page_out, cookies_seq=[[]])

    @contextmanager
    def open_out(path: Path, *, headless: bool = True, cfg: Any = None):
        yield ctx_out, page_out

    res_out = refresh_marketplace_session(
        "contentrewards",
        pdir,
        cfg=env.cfg,
        hydrate_timeout_ms=400,
        poll_interval_ms=200,
        attempt_google_oauth=False,
        opener=open_out,
        sleep_fn=lambda _: None,
    )
    assert res_out.ok is False
    assert res_out.status == "needs_human_auth"


def test_refresh_profile_busy_returns_skipped_cleanly(make_env):
    env = make_env()
    pdir = _init_profile_dir(env.cfg, "clipster")

    @contextmanager
    def busy_opener(path: Path, *, headless: bool = True, cfg: Any = None):
        raise browser_mod.ProfileBusy("profile held by another Chrome")
        yield  # pragma: no cover

    res = refresh_marketplace_session("clipster", pdir, cfg=env.cfg, opener=busy_opener)
    assert res.ok is False
    assert res.status == "skipped"
    assert "profile_busy" in res.reason


# ---------------------------------------------------------------------------------------------------
# 3. Deterministic one-click Google OAuth self-heal & hard stops on human-auth walls
# ---------------------------------------------------------------------------------------------------


def test_google_oauth_self_heal_succeeds_without_password(make_env):
    env = make_env()
    pdir = _init_profile_dir(env.cfg, "clipster")
    state = {"authed": False}

    def on_click(pg: FakePage, sel: str) -> None:
        if sel == "button#header-sign-in-button":
            pg.selectors = {'button:has-text("Continue with Google")'}
        elif "Google" in sel:
            pg.url = "https://accounts.google.com/o/oauth2/v2/auth/oauthchooseaccount"
            pg.selectors = {"div[data-identifier]"}
        elif sel == "div[data-identifier]":
            pg.selectors = {'button:has-text("Allow")'}
        elif "Allow" in sel:
            pg.url = "https://www.clipster.com/discover"
            pg.selectors = {"button#profile-menu-button"}
            state["authed"] = True

    page = FakePage(
        url="https://www.clipster.com/discover",
        selectors={"button#header-sign-in-button"},
        on_click=on_click,
    )

    class DynamicCtx(FakeContext):
        def cookies(self) -> list[dict[str, Any]]:
            if state["authed"]:
                return [{"domain": ".clipster.com", "name": "session_token", "value": "oauth-fresh-tok"}]
            return []

    ctx = DynamicCtx(page)

    @contextmanager
    def fake_opener(path: Path, *, headless: bool = True, cfg: Any = None):
        yield ctx, page

    res = refresh_marketplace_session(
        "clipster",
        pdir,
        cfg=env.cfg,
        hydrate_timeout_ms=400,
        poll_interval_ms=200,
        attempt_google_oauth=True,
        opener=fake_opener,
        sleep_fn=lambda _: None,
    )

    assert res.ok is True
    assert res.status == "oauth_reauthed"
    assert res.auth == {"session_token": "oauth-fresh-tok"}
    assert "button#header-sign-in-button" in page.clicks
    assert "div[data-identifier]" in page.clicks
    assert 'button:has-text("Allow")' in page.clicks


@pytest.mark.parametrize(
    "wall_kind,wall_url,wall_selectors",
    [
        ("password", "https://accounts.google.com/v3/signin/auth", {'input[type="password"]'}),
        ("otp", "https://accounts.google.com/v3/signin/auth", {'input[autocomplete="one-time-code"]'}),
        ("challenge_url", "https://accounts.google.com/v3/signin/challenge/pwd", set()),
        ("captcha", "https://accounts.google.com/v3/signin/auth", {'iframe[src*="recaptcha" i]'}),
    ],
)
def test_google_oauth_hard_stops_on_human_auth_walls(make_env, wall_kind, wall_url, wall_selectors):
    env = make_env()
    pdir = _init_profile_dir(env.cfg, "clipster")

    def on_click(pg: FakePage, sel: str) -> None:
        if sel == "button#header-sign-in-button":
            pg.selectors = {'button:has-text("Continue with Google")'}
        elif "Google" in sel:
            pg.url = wall_url
            pg.selectors = set(wall_selectors) | {"div[data-identifier]"}  # must abort BEFORE clicking chooser!

    page = FakePage(
        url="https://www.clipster.com/discover",
        selectors={"button#header-sign-in-button"},
        on_click=on_click,
    )
    ctx = FakeContext(page, cookies_seq=[[]])

    @contextmanager
    def fake_opener(path: Path, *, headless: bool = True, cfg: Any = None):
        yield ctx, page

    res = refresh_marketplace_session(
        "clipster",
        pdir,
        cfg=env.cfg,
        hydrate_timeout_ms=400,
        poll_interval_ms=200,
        attempt_google_oauth=True,
        opener=fake_opener,
        sleep_fn=lambda _: None,
    )

    assert res.ok is False, f"Expected hard stop for {wall_kind}"
    assert res.status == "needs_human_auth"
    assert "div[data-identifier]" not in page.clicks, "Must abort immediately upon hitting human-auth wall"


# ---------------------------------------------------------------------------------------------------
# 4. _profile_auth.py real-profile hydration & expired SQLite cookie handling
# ---------------------------------------------------------------------------------------------------


def test_profile_auth_skips_expired_sqlite_cookie_and_hydrates_on_real_profile(make_env):
    env = make_env()
    pdir = _init_profile_dir(env.cfg, "clipster")
    cookie_db = pdir / "Default" / "Network" / "Cookies"
    c = sqlite3.connect(str(cookie_db))
    c.execute(
        "CREATE TABLE cookies(host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, "
        "last_access_utc INTEGER, expires_utc INTEGER)"
    )
    # Expired Chrome timestamp (1000 seconds in the past)
    expired_us = int((time.time() - 1000 + 11_644_473_600) * 1_000_000)
    c.execute(
        "INSERT INTO cookies VALUES ('.clipster.com', 'session_token', 'stale-expired-tok', X'', 100, ?)",
        (expired_us,),
    )
    c.commit()
    c.close()

    opened: list[Path] = []
    page = FakePage(url="https://www.clipster.com/discover", selectors={"button#profile-menu-button"})
    ctx = FakeContext(
        page,
        cookies_seq=[[], [{"domain": ".clipster.com", "name": "session_token", "value": "fresh-real-profile-tok"}]],
    )

    @contextmanager
    def fake_opener(path: Path, *, headless: bool = True, cfg: Any = None):
        opened.append(Path(path))
        yield ctx, page

    auth = _profile_auth.extract_marketplace_auth(
        env.cfg,
        "clipster",
        host_suffix="clipster.com",
        cookie_names=("session_token",),
        probe_url="https://www.clipster.com/discover",
        hydrate_timeout_ms=1000,
        opener=fake_opener,
    )
    assert auth == {"session_token": "fresh-real-profile-tok"}
    assert opened == [pdir], "Hydration must run on the real persistent profile, never a discarded temp clone"


def test_profile_auth_returns_none_gracefully_when_profile_locked(make_env):
    env = make_env()
    _init_profile_dir(env.cfg, "clipster")

    @contextmanager
    def locked_opener(path: Path, *, headless: bool = True, cfg: Any = None):
        raise browser_mod.ProfileBusy("locked by running Chrome")
        yield  # pragma: no cover

    auth = _profile_auth.extract_marketplace_auth(
        env.cfg,
        "clipster",
        host_suffix="clipster.com",
        cookie_names=("session_token",),
        probe_url="https://www.clipster.com/discover",
        opener=locked_opener,
    )
    assert auth is None


def test_read_cookie_sqlite_winerror32_copy_falls_back_to_immutable_uri(make_env, monkeypatch):
    env = make_env()
    pdir = _init_profile_dir(env.cfg, "clipster")
    cookie_db = pdir / "Default" / "Network" / "Cookies"
    c = sqlite3.connect(str(cookie_db))
    c.execute(
        "CREATE TABLE cookies(host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, "
        "last_access_utc INTEGER, expires_utc INTEGER)"
    )
    future_us = int((time.time() + 3600 + 11_644_473_600) * 1_000_000)
    c.execute(
        "INSERT INTO cookies VALUES ('.clipster.com', 'session_token', 'immutable-fallback-tok', X'', 200, ?)",
        (future_us,),
    )
    c.commit()
    c.close()

    def _winerror32(*_a, **_k):
        raise PermissionError(13, "The process cannot access the file because it is being used by another process")

    monkeypatch.setattr(_profile_auth.shutil, "copy2", _winerror32)
    monkeypatch.setattr(_profile_auth.shutil, "copyfile", _winerror32)

    cookies = _profile_auth._read_cookie_sqlite(pdir, "clipster.com", ("session_token",))
    assert cookies == {"session_token": "immutable-fallback-tok"}


def test_read_cookie_sqlite_winerror32_total_lock_returns_empty_and_hydrates(make_env, monkeypatch):
    env = make_env()
    pdir = _init_profile_dir(env.cfg, "clipster")
    cookie_db = pdir / "Default" / "Network" / "Cookies"
    cookie_db.write_bytes(b"locked-by-chrome")

    def _winerror32(*_a, **_k):
        raise PermissionError(13, "WinError 32")

    def _locked_db(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(_profile_auth.shutil, "copy2", _winerror32)
    monkeypatch.setattr(_profile_auth.shutil, "copyfile", _winerror32)
    monkeypatch.setattr(_profile_auth, "_open_cookie_db_readonly", _locked_db)

    # Must return {} cleanly instead of raising PermissionError
    assert _profile_auth._read_cookie_sqlite(pdir, "clipster.com", ("session_token",)) == {}

    # extract_marketplace_auth falls through to real-profile browser hydration cleanly
    page = FakePage(url="https://www.clipster.com/discover", selectors={"button#profile-menu-button"})
    ctx = FakeContext(
        page,
        cookies_seq=[[{"domain": ".clipster.com", "name": "session_token", "value": "hydrated-after-lock"}]],
    )

    @contextmanager
    def fake_opener(path: Path, *, headless: bool = True, cfg: Any = None):
        yield ctx, page

    auth = _profile_auth.extract_marketplace_auth(
        env.cfg,
        "clipster",
        host_suffix="clipster.com",
        cookie_names=("session_token",),
        probe_url="https://www.clipster.com/discover",
        hydrate_timeout_ms=1000,
        opener=fake_opener,
    )
    assert auth == {"session_token": "hydrated-after-lock"}


def test_read_cookie_sqlite_swallows_permission_error_from_copy_helper(make_env, monkeypatch):
    env = make_env()
    pdir = _init_profile_dir(env.cfg, "clipster")

    def _boom(_pdir):
        raise PermissionError(13, "WinError 32")

    monkeypatch.setattr(_profile_auth, "_copy_cookie_files_readonly", _boom)
    assert _profile_auth._read_cookie_sqlite(pdir, "clipster.com", ("session_token",)) == {}


# ---------------------------------------------------------------------------------------------------
# 5. Exponential needs_login backoff (15 -> 30 -> 60 -> 120m) & auto-clear
# ---------------------------------------------------------------------------------------------------


def test_needs_login_exponential_backoff_and_clear(make_env):
    env = make_env()
    t0 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)

    assert NEEDS_LOGIN_BACKOFF_MINUTES == (15, 30, 60, 120)
    assert needs_login_cooldown_remaining(env.conn, "clipster", now=t0) == 0.0

    got = [record_needs_login_backoff(env.conn, "clipster", now=t0) for _ in range(5)]
    assert got == [15, 30, 60, 120, 120]
    assert db.kv_get(env.conn, "submit:needs_login_strikes:clipster") == "5"
    assert db.kv_get(env.conn, "submit:needs_login_until:clipster") is not None

    # Inside 120m window -> positive remaining seconds
    rem_mid = needs_login_cooldown_remaining(env.conn, "clipster", now=t0 + timedelta(minutes=30))
    assert abs(rem_mid - 90 * 60) < 1.0

    # After 120m window -> 0.0
    assert needs_login_cooldown_remaining(env.conn, "clipster", now=t0 + timedelta(minutes=121)) == 0.0

    # Auto-clear removes strikes + until and resets sequence back to 15m
    clear_needs_login_backoff(env.conn, "clipster")
    assert db.kv_get(env.conn, "submit:needs_login_strikes:clipster") is None
    assert db.kv_get(env.conn, "submit:needs_login_until:clipster") is None
    assert needs_login_cooldown_remaining(env.conn, "clipster", now=t0) == 0.0
    assert record_needs_login_backoff(env.conn, "clipster", now=t0) == 15


# ---------------------------------------------------------------------------------------------------
# 6. Periodic proactive keepalive schedule (40m Clipster, 180m CR & Vyro)
# ---------------------------------------------------------------------------------------------------


def test_maybe_keepalive_marketplaces_intervals_cooldown_and_error_isolation(make_env):
    env = make_env()
    for m in ("clipster", "contentrewards", "vyro"):
        _init_profile_dir(env.cfg, m)

    t0 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    calls: list[str] = []

    def fake_refresh(m: str, pdir: Path, **kw: Any) -> KeepaliveResult:
        calls.append(m)
        if m == "vyro":
            raise RuntimeError("transient error must not crash loop")
        return KeepaliveResult(ok=True, marketplace=m, status="refreshed", auth={"session_token": "ok"})

    # First run: all 3 marketplaces are due
    res1 = maybe_keepalive_marketplaces(env.conn, env.cfg, now=t0, refresh_fn=fake_refresh)
    assert res1["clipster"].status == "refreshed"
    assert res1["contentrewards"].status == "refreshed"
    assert res1["vyro"].status == "error"
    assert calls == ["clipster", "contentrewards", "vyro"]

    # At +39m: clipster & contentrewards still within interval
    calls.clear()
    res2 = maybe_keepalive_marketplaces(env.conn, env.cfg, now=t0 + timedelta(minutes=39), refresh_fn=fake_refresh)
    assert res2["clipster"].status == "skipped" and res2["clipster"].reason == "within_interval"
    assert res2["contentrewards"].status == "skipped" and res2["contentrewards"].reason == "within_interval"

    # At +41m: clipster is due again, contentrewards still skipped (< 180m)
    calls.clear()
    res3 = maybe_keepalive_marketplaces(env.conn, env.cfg, now=t0 + timedelta(minutes=41), refresh_fn=fake_refresh)
    assert res3["clipster"].status == "refreshed"
    assert res3["contentrewards"].status == "skipped"

    # At +181m: contentrewards is due again
    calls.clear()
    res4 = maybe_keepalive_marketplaces(env.conn, env.cfg, now=t0 + timedelta(minutes=181), refresh_fn=fake_refresh)
    assert res4["contentrewards"].status == "refreshed"

    # needs_human_auth triggers exponential backoff and subsequent runs skip due to cooldown
    def fail_auth(m: str, pdir: Path, **kw: Any) -> KeepaliveResult:
        return KeepaliveResult(ok=False, marketplace=m, status="needs_human_auth", reason="password_prompt")

    t_fail = t0 + timedelta(minutes=400)
    res5 = maybe_keepalive_marketplaces(
        env.conn, env.cfg, now=t_fail, marketplaces=("clipster",), refresh_fn=fail_auth
    )
    assert res5["clipster"].status == "needs_human_auth"
    assert needs_login_cooldown_remaining(env.conn, "clipster", now=t_fail + timedelta(minutes=5)) > 0

    res6 = maybe_keepalive_marketplaces(
        env.conn, env.cfg, now=t_fail + timedelta(minutes=5), marketplaces=("clipster",), refresh_fn=fake_refresh
    )
    assert res6["clipster"].status == "skipped"
    assert res6["clipster"].reason == "needs_login_cooldown"


# ---------------------------------------------------------------------------------------------------
# 7. loop.py integration: submit_stage needs_login self-heal, backoff, tick keepalive
# ---------------------------------------------------------------------------------------------------


def _seed_published_post(env: Any, campaign_id: str, source: str, now: datetime, key: str) -> int:
    camp = Campaign(
        id=campaign_id,
        source=source,
        url=f"https://www.{source}.com/campaign/{campaign_id}",
        title=f"Campaign {campaign_id}",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 2.0},
        status="joined",
    )
    db.save_campaign(env.conn, camp)
    clip_path = env.home / f"{key}.mp4"
    clip_path.write_bytes(b"fake-video")
    clip = ClipRecord(
        id=f"clip-{key}",
        campaign_id=campaign_id,
        source_sha256="sha-1",
        path=str(clip_path),
        duration_s=18.0,
        score=90.0,
    )
    db.save_clip(env.conn, clip, status="posted")
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, verified_public, posted_at) "
        "VALUES (?, ?, 'instagram', ?, 'published', ?, 1, ?)",
        (clip.id, env.cfg.accounts[0].id, key, f"https://www.instagram.com/reel/{key}/", now.isoformat(timespec="seconds")),
    )
    env.conn.commit()
    row = env.conn.execute("SELECT id FROM posts WHERE idempotency_key=?", (key,)).fetchone()
    return int(row["id"])


def test_submit_stage_needs_login_refreshes_once_and_retries_successfully(make_env, monkeypatch):
    env = make_env()
    t0 = datetime(2026, 12, 20, 14, 0, tzinfo=timezone.utc)
    pid = _seed_published_post(env, "clipster-heal-1", "clipster", t0 - timedelta(minutes=2), "heal1")

    submit_calls = {"n": 0}
    refresh_calls = {"n": 0}

    def fake_submit(conn, cfg, post_id, campaign_id):
        submit_calls["n"] += 1
        if submit_calls["n"] == 1:
            return Submission("", str(post_id), campaign_id, "needs_login", "clipster: missing session_token")
        return Submission("sub-1", str(post_id), campaign_id, "submitted", "clipster-ref-ok")

    def fake_refresh(m, pdir, **kw):
        refresh_calls["n"] += 1
        return KeepaliveResult(ok=True, marketplace=m, status="oauth_reauthed", auth={"session_token": "new"})

    monkeypatch.setattr("autoclip.submit.submit", fake_submit)
    monkeypatch.setattr(session_keepalive, "refresh_marketplace_session", fake_refresh)

    # Seed an old strike to verify successful retry clears backoff
    record_needs_login_backoff(env.conn, "clipster", now=t0 - timedelta(hours=3))

    out = loop.submit_stage(env.conn, env.cfg, now=t0)
    assert out == [{"action": "submit", "post": pid, "campaign": "clipster-heal-1", "status": "submitted"}]
    assert refresh_calls["n"] == 1
    assert submit_calls["n"] == 2
    assert db.kv_get(env.conn, "submit:needs_login_strikes:clipster") is None


def test_submit_stage_needs_login_backs_off_and_skips_without_browser(make_env, monkeypatch):
    env = make_env()
    t0 = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)
    _seed_published_post(env, "clipster-back-1", "clipster", t0 - timedelta(minutes=2), "back1")

    submit_calls = {"n": 0}
    refresh_calls = {"n": 0}

    def fake_submit(conn, cfg, post_id, campaign_id):
        submit_calls["n"] += 1
        return Submission("", str(post_id), campaign_id, "needs_login", "clipster: expired")

    def fake_refresh(m, pdir, **kw):
        refresh_calls["n"] += 1
        return KeepaliveResult(ok=False, marketplace=m, status="needs_human_auth", reason="password_prompt")

    monkeypatch.setattr("autoclip.submit.submit", fake_submit)
    monkeypatch.setattr(session_keepalive, "refresh_marketplace_session", fake_refresh)

    # Strike 1 -> 15 min cooldown
    loop.submit_stage(env.conn, env.cfg, now=t0)
    assert submit_calls["n"] == 1
    assert refresh_calls["n"] == 1
    assert db.kv_get(env.conn, "submit:needs_login_strikes:clipster") == "1"

    # 2 minutes later (would previously spin every 65s!) -> ZERO submit or refresh calls!
    out_skip = loop.submit_stage(env.conn, env.cfg, now=t0 + timedelta(minutes=2))
    assert out_skip == []
    assert submit_calls["n"] == 1
    assert refresh_calls["n"] == 1

    # 16 minutes later -> strike 2 -> 30 min cooldown
    loop.submit_stage(env.conn, env.cfg, now=t0 + timedelta(minutes=16))
    assert submit_calls["n"] == 2
    assert db.kv_get(env.conn, "submit:needs_login_strikes:clipster") == "2"
    rem = needs_login_cooldown_remaining(env.conn, "clipster", now=t0 + timedelta(minutes=16))
    assert abs(rem - 30 * 60) < 1.0


def test_tick_runs_keepalive_guarded_by_interval(make_env, monkeypatch):
    env = make_env()
    t0 = datetime(2026, 12, 20, 16, 0, tzinfo=timezone.utc)
    st = loop.State()
    ka_calls: list[datetime] = []

    def fake_ka(conn, cfg, now=None, **kw):
        ka_calls.append(now)
        return {"clipster": KeepaliveResult(ok=True, marketplace="clipster", status="refreshed")}

    monkeypatch.setattr(session_keepalive, "maybe_keepalive_marketplaces", fake_ka)
    monkeypatch.setattr(loop, "post_stage", lambda *a, **k: [])
    monkeypatch.setattr(loop, "submit_stage", lambda *a, **k: [])
    monkeypatch.setattr(loop, "recheck_stage", lambda *a, **k: [])
    monkeypatch.setattr(loop, "due", lambda *a, **k: False)
    monkeypatch.setattr(loop, "refresh_rule_links", lambda *a, **k: 0)
    monkeypatch.setattr(loop, "refresh_member_rules", lambda *a, **k: 0)
    monkeypatch.setattr(st.pool, "submit", lambda *a, **k: None)

    try:
        out1 = loop.tick(env.conn, env.cfg, st, now=t0, check_updates=False)
        assert out1.get("keepalive") == {"clipster": "refreshed"}
        assert len(ka_calls) == 1

        # 30s later: guarded in-memory, does not re-run keepalive
        out2 = loop.tick(env.conn, env.cfg, st, now=t0 + timedelta(seconds=30), check_updates=False)
        assert "keepalive" not in out2
        assert len(ka_calls) == 1

        # 65s later: gate opens again
        out3 = loop.tick(env.conn, env.cfg, st, now=t0 + timedelta(seconds=65), check_updates=False)
        assert out3.get("keepalive") == {"clipster": "refreshed"}
        assert len(ka_calls) == 2
    finally:
        st.pool.shutdown(wait=False)
        st.research_pool.shutdown(wait=False)


# ---------------------------------------------------------------------------------------------------
# 8. Deterministic required-sound auto-quarantine
# ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("required sound missing on clip", True),
        ("Approved sounds only for this campaign", True),
        ("Clip must use approved sound from library", True),
        ("Submission rejected: must use an approved sound", True),
        ("missing required audio track", True),
        ("missing required sound", True),
        ("campaign requires an approved sound", True),
        ("post not public yet", False),
        ("good sound quality", False),
        ("", False),
    ],
)
def test_is_campaign_sound_rejection(text, expected):
    assert loop.is_campaign_sound_rejection(text) is expected


def test_quarantine_sound_blocked_campaign_and_skip_in_clip_selection(make_env, monkeypatch):
    env = make_env()
    t0 = datetime(2026, 12, 20, 17, 0, tzinfo=timezone.utc)

    # Create target campaign with 2 ready clips + 1 already posted clip, plus an unaffected campaign
    camp_bad = Campaign(
        id="cr-sound-bad",
        source="contentrewards",
        url="https://contentrewards.com/c/sound-bad",
        title="Podcast Sound Required Campaign",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 2.5},
        status="joined",
    )
    camp_ok = Campaign(
        id="cr-sound-ok",
        source="contentrewards",
        url="https://contentrewards.com/c/sound-ok",
        title="Podcast Normal Campaign",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 2.0},
        status="joined",
    )
    db.save_campaign(env.conn, camp_bad)
    db.save_campaign(env.conn, camp_ok)
    from autoclip import memberrules

    memberrules.store(env.conn, camp_bad.id, "standard campaign rules", t0)
    memberrules.store(env.conn, camp_ok.id, "standard campaign rules", t0)

    for cid, camp_id, status in (
        ("c-bad-r1", "cr-sound-bad", "ready"),
        ("c-bad-r2", "cr-sound-bad", "ready"),
        ("c-bad-p1", "cr-sound-bad", "posted"),
        ("c-ok-r1", "cr-sound-ok", "ready"),
    ):
        fp = env.home / f"{cid}.mp4"
        fp.write_bytes(b"video")
        db.save_clip(
            env.conn,
            ClipRecord(
                id=cid,
                campaign_id=camp_id,
                source_sha256="sha-x",
                path=str(fp),
                duration_s=20.0,
                score=85.0,
                originality=["card"],
            ),
            status=status,
        )

    # Trigger via submit_stage rejection
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, verified_public, posted_at) "
        "VALUES ('c-bad-p1', ?, 'instagram', 'k-snd', 'published', 'https://www.instagram.com/reel/SND1/', 1, ?)",
        (env.cfg.accounts[0].id, (t0 - timedelta(minutes=2)).isoformat(timespec="seconds")),
    )
    env.conn.commit()

    monkeypatch.setattr(
        "autoclip.submit.submit",
        lambda conn, cfg, post_id, campaign_id: Submission(
            "sub-snd", str(post_id), campaign_id, "expired", "required sound missing: approved sounds only"
        ),
    )

    out = loop.submit_stage(env.conn, env.cfg, now=t0)
    assert out and out[0]["status"] == "expired"

    # kv marker written & both ready clips of cr-sound-bad excluded; posted clip & cr-sound-ok untouched!
    assert db.kv_get(env.conn, "campaign_sound_blocked:cr-sound-bad") is not None
    statuses = dict(env.conn.execute("SELECT id, status FROM clips").fetchall())
    assert statuses["c-bad-r1"] == "excluded"
    assert statuses["c-bad-r2"] == "excluded"
    assert statuses["c-bad-p1"] == "posted"
    assert statuses["c-ok-r1"] == "ready"

    # Even if a brand-new ready clip is inserted for cr-sound-bad, scan_clips / campaign_block skip it until cleared!
    fp_new = env.home / "c-bad-new.mp4"
    fp_new.write_bytes(b"video")
    db.save_clip(
        env.conn,
        ClipRecord(
            id="c-bad-new",
            campaign_id="cr-sound-bad",
            source_sha256="sha-y",
            path=str(fp_new),
            duration_s=20.0,
            score=99.0,
            originality=["card"],
        ),
        status="ready",
    )
    assert loop.campaign_block(env.conn, camp_bad, now=t0) == "required sound"
    cands, _stats = loop.scan_clips(env.conn, env.cfg.accounts[0], t0, mark=False)
    cand_camps = [camp.id for _, _, camp in cands]
    assert "cr-sound-bad" not in cand_camps
    assert "cr-sound-ok" in cand_camps

    # Direct quarantine call returns exact count of remaining ready clips
    q = loop.quarantine_sound_blocked_campaign(env.conn, "cr-sound-bad", "must use approved sound")
    assert q == 1
    assert env.conn.execute("SELECT status FROM clips WHERE id='c-bad-new'").fetchone()["status"] == "excluded"
