"""Marketplace connections (RESEARCH.md section 9.1, lane R4).

A connection is a persistent Chrome profile the owner signed in to BY HAND (the same approach as
post/browser.open_profile and submit/contentrewards._profile_dir). No password ever passes through this
module: `check` only looks at the page, `connect` only opens a headed window and watches while the owner signs in.

Hard rules (HC-4, HC-6, E30, E36, AC-14):
  * only the `marketplace_connections` table is written. NEVER account_events (no db.record_event here);
  * the stored `detail` comes from the fixed vocabulary DETAILS and is at most 200 characters; page text,
    cookies, usernames and emails are never stored or logged;
  * a PAUSE file makes `check` and `connect` refuse with detail `paused` (no browser opened, status unchanged);
  * a profile held by another session gives detail `busy` and keeps the previous stored status;
  * a CAPTCHA or challenge page leaves the status unchanged with detail `challenge_seen`.

`opener` is the injectable browser seam: a callable like post.browser.open_profile, a context manager yielding
(context, page). It is called as opener(profile_dir, headless=..., cfg=...) (only the keywords it accepts).
"""

from __future__ import annotations

import dataclasses
import inspect
import os
import re
import shutil
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .config import iso, log_event

MARKETPLACES = ("contentrewards", "vyro", "clipster")

STATUSES = ("not_connected", "connected", "needs_login", "unverified", "busy")

# Fixed vocabulary of the stored `detail` column.
DETAILS = (
    "ok",
    "paused",
    "challenge_seen",
    "login_page",
    "no_marker",
    "busy",
    "window_closed",
    "timeout",
    "not_connected",
    "error",
)

MAX_DETAIL_CHARS = 200

# Public landing pages only. None of these paths is in scout/http.py BLOCKED_PREFIXES.
HOME_URLS = {
    "contentrewards": "https://contentrewards.com/",
    "vyro": "https://app.vyro.com/",
    "clipster": "https://www.clipster.com/discover",
}

LOGGED_OUT_LINK = 'a[href^="/login"]'

CONNECTED_SELECTORS: dict[str, tuple[str, ...]] = {
    "vyro": (
        'a[href="/campaigns/add-clips"]',
        'a[href="/earnings"]',
    ),
    "clipster": (
        "button#profile-menu-button",
        'a[href="/activity/campaigns"]',
        'a[href="/earnings"]',
    ),
}

LOGIN_SELECTORS: dict[str, tuple[str, ...]] = {
    "contentrewards": (
        LOGGED_OUT_LINK,
        'a[href="/login"]',
    ),
    "vyro": (
        'a[href="/login"]',
        LOGGED_OUT_LINK,
    ),
    "clipster": (
        'a[href="/login"]',
        'a[href*="client.clipster.com/login"]',
        "button#header-sign-in-button",
        LOGGED_OUT_LINK,
    ),
}

CHECK_LOCK_TIMEOUT_S = 5.0
POLL_INTERVAL_S = 3.0
NAV_TIMEOUT_MS = 30_000

_LOGIN_PATH = re.compile(r"/(log-?in|sign-?in|sign_in)(/|$)", re.I)


class _PathStr(str):
    """A str that also compares equal to the equivalent Path (so callers may compare either way)."""

    def __eq__(self, other: object) -> bool:
        if isinstance(other, os.PathLike):
            return str(self) == os.fspath(other)
        return str.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    __hash__ = str.__hash__


@dataclass
class Connection:
    marketplace: str
    profile_dir: str = ""
    status: str = "not_connected"
    detail: str = ""
    last_checked_at: str | None = None
    last_connected_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "marketplace": str(self.marketplace),
            "profile_dir": str(self.profile_dir),
            "status": str(self.status),
            "detail": str(self.detail),
            "last_checked_at": None if self.last_checked_at is None else str(self.last_checked_at),
            "last_connected_at": None if self.last_connected_at is None else str(self.last_connected_at),
        }


# ---------------------------------------------------------------------------------------------------
# paths and adapters
# ---------------------------------------------------------------------------------------------------


def _require(marketplace: str) -> str:
    if marketplace not in MARKETPLACES:
        raise ValueError(f"unknown marketplace: {marketplace!r} (known: {', '.join(MARKETPLACES)})")
    return marketplace


def profile_dir_for(cfg: Any, marketplace: str) -> Path:
    """contentrewards reuses settings.marketplace_profile_dir (exactly like submit/contentrewards._profile_dir)
    or profiles/marketplace_contentrewards; the others use profiles/marketplace_<name>."""
    _require(marketplace)
    if marketplace == "contentrewards":
        p = (getattr(cfg, "settings", None) or {}).get("marketplace_profile_dir")
        if p:
            return Path(str(p)).expanduser()
    return cfg.profiles_dir / f"marketplace_{marketplace}"


def adapter_for(marketplace: str) -> Any:
    """The scout adapter instance for this marketplace (scout._adapter_classes())."""
    _require(marketplace)
    from .scout import _adapter_classes

    return _adapter_classes()[marketplace]()


# ---------------------------------------------------------------------------------------------------
# storage (marketplace_connections only)
# ---------------------------------------------------------------------------------------------------


def _clean_detail(detail: str) -> str:
    d = detail if detail in DETAILS else "error"
    return d[:MAX_DETAIL_CHARS]


def _row_to_conn(row: Any) -> Connection:
    return Connection(
        marketplace=row["marketplace"],
        profile_dir=_PathStr(row["profile_dir"]),
        status=row["status"],
        detail=row["detail"] or "",
        last_checked_at=row["last_checked_at"],
        last_connected_at=row["last_connected_at"],
    )


def _get(conn: sqlite3.Connection, cfg: Any, marketplace: str) -> Connection:
    row = conn.execute("SELECT * FROM marketplace_connections WHERE marketplace=?", (marketplace,)).fetchone()
    if row is None:
        return Connection(marketplace, _PathStr(profile_dir_for(cfg, marketplace)), "not_connected", "", None, None)
    return _row_to_conn(row)


def _save(conn: sqlite3.Connection, c: Connection) -> Connection:
    c.detail = _clean_detail(c.detail)
    conn.execute(
        "INSERT INTO marketplace_connections(marketplace, profile_dir, status, detail, last_checked_at, "
        "last_connected_at, created_at) VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(marketplace) DO UPDATE SET profile_dir=excluded.profile_dir, status=excluded.status, "
        "detail=excluded.detail, last_checked_at=excluded.last_checked_at, "
        "last_connected_at=excluded.last_connected_at",
        (c.marketplace, str(c.profile_dir), c.status, c.detail, c.last_checked_at, c.last_connected_at, iso()),
    )
    conn.commit()
    return c


def _log(cfg: Any, level: str, msg: str, marketplace: str, **fields: Any) -> None:
    try:
        log_event(cfg, "connections", level, msg, marketplace=marketplace, **fields)
    except Exception:
        pass


# ---------------------------------------------------------------------------------------------------
# browser seam
# ---------------------------------------------------------------------------------------------------


class _LockCfg:
    """The real cfg with a shorter profile lock timeout (check waits 5 s, never the default 15 minutes)."""

    def __init__(self, cfg: Any, timeout_s: float) -> None:
        self._cfg = cfg
        self.profile_lock_timeout_s = timeout_s

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cfg, name)


def _default_opener() -> Callable[..., Any]:
    from .post import browser

    return browser.open_profile


def _open(opener: Callable[..., Any], pdir: Path, headless: bool, cfg: Any) -> Any:
    """Call the opener with the keywords it accepts (headless, cfg)."""
    want = {"headless": headless, "cfg": cfg}
    try:
        params = inspect.signature(opener).parameters
        if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            want = {k: v for k, v in want.items() if k in params}
    except (TypeError, ValueError):
        pass
    return opener(pdir, **want)


def _is_busy_exc(e: BaseException) -> bool:
    from .post.browser import LockBusy, ProfileBusy

    return isinstance(e, (ProfileBusy, LockBusy))


def _page_closed(ctx: Any, page: Any) -> bool:
    try:
        if page.is_closed():
            return True
    except AttributeError:
        pass
    except Exception:
        return True
    try:
        pages = ctx.pages
        if isinstance(pages, (list, tuple)) and len(pages) == 0:
            return True
    except Exception:
        pass
    return False


def _goto(page: Any, url: str) -> None:
    goto = getattr(page, "goto", None)
    if goto is not None:
        goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)


# ---------------------------------------------------------------------------------------------------
# page probe (never types or clicks)
# ---------------------------------------------------------------------------------------------------

_P_CONNECTED = "connected"
_P_LOGIN = "needs_login"
_P_CHALLENGE = "challenge"
_P_NOMARKER = "unverified"


def _has_any_selector(page: Any, selectors: tuple[str, ...]) -> bool | None:
    """True when any selector matches, False when all return 0, None when locator probing raises."""
    locator_fn = getattr(page, "locator", None)
    if locator_fn is None:
        return None
    saw_ok = False
    for sel in selectors:
        try:
            cnt = locator_fn(sel).count()
            saw_ok = True
            if cnt and int(cnt) > 0:
                return True
        except AttributeError:
            continue
        except Exception:
            continue
    return False if saw_ok else None


def _probe(page: Any, marketplace: str = "contentrewards") -> str:
    """Classify the current page using live-verified DOM markers. Reads only; stores nothing."""
    from .post.browser import detect_block

    block = detect_block(page)
    if block is not None:
        if block.kind == "login_required":
            return _P_LOGIN
        return _P_CHALLENGE  # captcha, challenge, action_block: never touched, never solved
    try:
        raw_url = str(getattr(page, "url", "") or "")
        parsed = urlparse(raw_url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
    except Exception:
        host, path = "", ""
    if _LOGIN_PATH.search(path) or (marketplace == "clipster" and "client.clipster.com" in host and "login" in path.lower()):
        return _P_LOGIN

    if marketplace == "contentrewards":
        logged_out = _has_any_selector(page, LOGIN_SELECTORS["contentrewards"])
        if logged_out is None:
            return _P_NOMARKER
        if logged_out:
            return _P_LOGIN
        return _P_CONNECTED

    if marketplace in ("vyro", "clipster"):
        # Note: vyro.com marketing site always renders a Log in link even when signed in on app.vyro.com,
        # so on marketing root without a verified app marker we stay unverified unless on app.vyro.com / clipster.
        connected = _has_any_selector(page, CONNECTED_SELECTORS[marketplace])
        if connected is True:
            return _P_CONNECTED
        if marketplace == "vyro" and host in ("vyro.com", "www.vyro.com"):
            return _P_NOMARKER
        logged_out = _has_any_selector(page, LOGIN_SELECTORS[marketplace])
        if logged_out is True:
            return _P_LOGIN
        return _P_NOMARKER

    return _P_NOMARKER


# ---------------------------------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------------------------------


def _unchanged(conn: sqlite3.Connection, cfg: Any, marketplace: str, detail: str, *, touched: bool) -> Connection:
    """Keep the stored status, record only the detail (and the check time when a page was really read)."""
    c = _get(conn, cfg, marketplace)
    c.detail = detail
    if touched:
        c.last_checked_at = iso()
    return _save(conn, c)


def _busy(conn: sqlite3.Connection, cfg: Any, marketplace: str) -> Connection:
    """The profile is held by another session: report status `busy`, store only the detail (the previous status and
    times stay, so a later list still shows what was last known)."""
    saved = _unchanged(conn, cfg, marketplace, "busy", touched=False)
    return dataclasses.replace(saved, status="busy")


def check(conn: sqlite3.Connection, cfg: Any, marketplace: str, *, opener: Callable[..., Any] | None = None) -> Connection:
    """Open the profile headless (5 s lock timeout), load the marketplace home and report the login state.
    Never types, clicks sign-in or submits anything. Never raises except ValueError for an unknown marketplace."""
    _require(marketplace)
    try:
        if cfg.paused:
            return _unchanged(conn, cfg, marketplace, "paused", touched=False)
        pdir = profile_dir_for(cfg, marketplace)
        if opener is None:
            use, ocfg = _default_opener(), _LockCfg(cfg, CHECK_LOCK_TIMEOUT_S)
        else:
            use, ocfg = opener, cfg
        try:
            with _open(use, pdir, True, ocfg) as (ctx, page):
                _goto(page, HOME_URLS[marketplace])
                state = _probe(page, marketplace)
                wait_fn = getattr(page, "wait_for_timeout", None)
                if state == _P_NOMARKER and callable(wait_fn):
                    for _ in range(8):
                        wait_fn(500)
                        state = _probe(page, marketplace)
                        if state != _P_NOMARKER:
                            break
        except Exception as e:
            if _is_busy_exc(e):
                return _busy(conn, cfg, marketplace)
            raise
        c = _get(conn, cfg, marketplace)
        c.profile_dir = _PathStr(pdir)
        now = iso()
        c.last_checked_at = now
        if state == _P_CONNECTED:
            c.status, c.detail, c.last_connected_at = "connected", "ok", now
        elif state == _P_LOGIN:
            c.status, c.detail = "needs_login", "login_page"
        elif state == _P_CHALLENGE:
            c.detail = "challenge_seen"  # status unchanged
        else:
            c.status, c.detail = "unverified", "no_marker"
        return _save(conn, c)
    except Exception as e:
        _log(cfg, "warn", "connection check failed", marketplace, error_type=type(e).__name__)
        try:
            return _unchanged(conn, cfg, marketplace, "error", touched=False)
        except Exception:
            return Connection(marketplace, _PathStr(profile_dir_for(cfg, marketplace)), "not_connected", "error")


def connect(
    conn: sqlite3.Connection,
    cfg: Any,
    marketplace: str,
    *,
    timeout_s: float = 600.0,
    opener: Callable[..., Any] | None = None,
    sleep: Callable[[float], Any] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Connection:
    """Open the profile headed on the marketplace home and poll every 3 s until connected, the window is
    closed, or timeout_s passes. The owner does the sign-in by hand. Result status: connected, unverified
    (window closed with no marker available), needs_login (timeout, or window closed on a logged-out
    marketplace that has a marker), or unchanged with detail paused, busy, challenge_seen or error."""
    _require(marketplace)
    try:
        if cfg.paused:
            return _unchanged(conn, cfg, marketplace, "paused", touched=False)
        pdir = profile_dir_for(cfg, marketplace)
        use = opener if opener is not None else _default_opener()
        last = ""  # last probe state
        outcome = ""  # connected | closed | timeout
        try:
            with _open(use, pdir, False, cfg) as (ctx, page):
                _goto(page, HOME_URLS[marketplace])
                start = clock()
                while True:
                    try:
                        last = _probe(page, marketplace)
                    except Exception:
                        if _page_closed(ctx, page):
                            outcome = "closed"
                            break
                        last = ""
                    if last == _P_CONNECTED:
                        outcome = "connected"
                        break
                    if _page_closed(ctx, page):
                        outcome = "closed"
                        break
                    if clock() - start >= timeout_s:
                        outcome = "timeout"
                        break
                    sleep(POLL_INTERVAL_S)
        except Exception as e:
            if _is_busy_exc(e):
                return _busy(conn, cfg, marketplace)
            raise
        c = _get(conn, cfg, marketplace)
        c.profile_dir = _PathStr(pdir)
        now = iso()
        c.last_checked_at = now
        if outcome == "connected":
            c.status, c.detail, c.last_connected_at = "connected", "ok", now
        elif last == _P_CHALLENGE:
            c.detail = "challenge_seen"  # status unchanged
        elif outcome == "closed":
            if last == _P_NOMARKER or last == "":
                c.status, c.detail = "unverified", "window_closed"
            else:
                c.status, c.detail = "needs_login", "window_closed"
        else:
            c.status, c.detail = "needs_login", "timeout"
        return _save(conn, c)
    except Exception as e:
        _log(cfg, "warn", "connection connect failed", marketplace, error_type=type(e).__name__)
        try:
            return _unchanged(conn, cfg, marketplace, "error", touched=False)
        except Exception:
            return Connection(marketplace, _PathStr(profile_dir_for(cfg, marketplace)), "not_connected", "error")


def _purgeable(cfg: Any, pdir: Path) -> bool:
    """True only when pdir resolves to a directory strictly inside cfg.home/profiles."""
    try:
        root = Path(cfg.profiles_dir).resolve()
        target = pdir.resolve()
    except Exception:
        return False
    return target != root and root in target.parents


def disconnect(conn: sqlite3.Connection, cfg: Any, marketplace: str, purge: bool = False) -> Connection:
    """Set not_connected. With purge, also delete the profile directory, but only if it lives under
    cfg.home/profiles (resolved paths) and no session holds it; otherwise it is left alone and logged."""
    _require(marketplace)
    pdir = profile_dir_for(cfg, marketplace)
    c = _get(conn, cfg, marketplace)
    c.profile_dir = _PathStr(pdir)
    c.status, c.detail = "not_connected", "not_connected"
    if purge:
        if not _purgeable(cfg, pdir):
            _log(cfg, "warn", "purge refused: profile is outside the profiles directory", marketplace)
        elif pdir.exists() or pdir.is_symlink():
            try:
                from .post.browser import ProfileBusy, profile_lock

                try:
                    with profile_lock(cfg.home, pdir, timeout_s=CHECK_LOCK_TIMEOUT_S):
                        if pdir.is_symlink() or pdir.is_file():
                            pdir.unlink()
                        else:
                            shutil.rmtree(pdir)
                except ProfileBusy:
                    c.status, c.detail = _get(conn, cfg, marketplace).status, "busy"
                    _log(cfg, "warn", "purge skipped: profile is in use", marketplace)
            except Exception as e:
                c.detail = "error"
                _log(cfg, "warn", "purge failed", marketplace, error_type=type(e).__name__)
    return _save(conn, c)


def list_connections(conn: sqlite3.Connection, cfg: Any) -> list[Connection]:
    """Always one Connection per MARKETPLACES entry, in that order; not_connected when absent. Read only."""
    return [_get(conn, cfg, m) for m in MARKETPLACES]
