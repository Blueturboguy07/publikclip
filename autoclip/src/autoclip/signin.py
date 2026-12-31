"""Handleless one-click account sign-in, browser fallback, and agent next-step planner (OB2-OB8).

Hard rules:
  - The manual sign-in verbs accept no credentials. Desktop sign-in uses its separate stdin worker.
  - Session checks run headless; where a visible window is unavoidable (interactive sign-in, passkeys/2FA,
    or platform upload flows that reject headless), callers report that honestly.
  - Newly connected accounts are always saved with `active: true, posting: false` (OB5).
  - Read-only verbs (`browser-status`, `account-signin-status`, `next`) never create AUTOCLIP_HOME,
    state.db, accounts.yaml, or any file, and never acquire `loop.lock`.
  - Browser fallback priority (OB4): installed Chrome -> installed Edge on Windows -> Playwright Chromium.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from . import connections, db, remote, winprocess
from .config import Account, Config, iso, load, log_event
from .post import browser as post_browser

PLATFORMS = ("youtube", "instagram", "tiktok")

DEFAULT_LOGIN_URLS: dict[str, str] = {
    "youtube": "https://studio.youtube.com/",
    "instagram": "https://www.instagram.com/accounts/login/",
    "tiktok": "https://www.tiktok.com/login",
}

VISIBLE_SIGNIN_REASON = (
    "Platform sign-in opens a real browser window so you can complete login, 2FA, or passkeys directly. "
    "Passwords never pass through publikclip."
)

VISIBLE_POSTING_NOTE = (
    "Session checks run in the background (headless). Interactive sign-in always opens a visible browser window; "
    "automated posting may also open a visible window when a platform blocks headless uploads."
)

POLL_INTERVAL_S = 1.2
AWAKE_TIMEOUT_S = 600.0
SLEEP_JUMP_THRESHOLD_S = 10.0
# First page load without internet: this many tries, this far apart, then a clear error (OB8).
FIRST_LOAD_TRIES = 3
FIRST_LOAD_RETRY_S = 1.0
WINDOW_CLOSED_TEXT = "Sign-in window closed before finishing. Click the platform to try again."
# Cancel: the watcher gets this long to close its browser by itself, then it is stopped.
CANCEL_GRACE_S = 3.0
CANCEL_STOP_S = 6.0

_CHANNEL_ID_RE = re.compile(r"(?<![A-Za-z0-9_-])(UC[A-Za-z0-9_-]{22})(?![A-Za-z0-9_-])")
_AT_HANDLE_RE = re.compile(r"@([A-Za-z0-9._-]{1,64})")
_IG_RESERVED = frozenset({
    "",
    "accounts",
    "explore",
    "reels",
    "direct",
    "stories",
    "p",
    "tv",
    "about",
    "legal",
    "developer",
    "api",
    "challenge",
    "session",
    "emails",
    "download",
})
_TT_RESERVED = frozenset({
    "",
    "login",
    "signup",
    "foryou",
    "following",
    "explore",
    "live",
    "upload",
    "tiktokstudio",
    "messages",
    "notifications",
    "search",
    "music",
    "tag",
})
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")


def login_url(platform: str) -> str:
    """Return the login URL for `platform`, allowing local test overrides via AUTOCLIP_LOGIN_URL_<PLATFORM>."""
    plat = platform.strip().lower()
    override = os.environ.get(f"AUTOCLIP_LOGIN_URL_{plat.upper()}", "").strip()
    if override:
        return override
    return DEFAULT_LOGIN_URLS[plat]


def check_url_override(platform: str) -> str | None:
    """Optional local test URL override for headless account-check (OB8)."""
    plat = platform.strip().lower()
    for key in (f"AUTOCLIP_CHECK_URL_{plat.upper()}", f"AUTOCLIP_LOGIN_URL_{plat.upper()}"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    return None


def _sessions_dir(home: Path) -> Path:
    return home.expanduser() / "signin_sessions"


def _session_file(home: Path, session_id: str) -> Path:
    return _sessions_dir(home) / f"{session_id}.json"


def _cancel_file(sfile: Path) -> Path:
    return sfile.with_suffix(".cancel")


def _cancel_requested(sfile: Path) -> bool:
    if _cancel_file(sfile).exists():
        return True
    return (_read_session(sfile) or {}).get("status") == "cancelled"


def _staging_profile_dir(home: Path, session_id: str) -> Path:
    return home.expanduser() / "profiles" / f"_pending_{session_id}"


def _write_session(path: Path, data: dict[str, Any]) -> None:
    from . import appbridge

    data["updated_at"] = iso(datetime.now(timezone.utc))
    appbridge._atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _read_session(path: Path) -> dict[str, Any] | None:
    try:
        try:
            raw = path.read_text(encoding="utf-8")
        except PermissionError:  # Windows, in the moment another process puts the new file in place
            time.sleep(0.1)
            raw = path.read_text(encoding="utf-8")
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def _list_sessions_readonly(home: Path) -> list[dict[str, Any]]:
    sdir = _sessions_dir(home)
    if not sdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    try:
        files = sorted(sdir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []
    for f in files[:20]:
        doc = _read_session(f)
        if doc is not None:
            out.append(doc)
    return out


def _cleanup_staging(profile_dir: Path, *, wait_s: float = 3.0) -> None:
    """Delete a pending sign-in folder. A browser that is still closing can write into it, so try again briefly."""
    if not profile_dir.name.startswith("_pending_"):
        return
    end = time.monotonic() + wait_s
    while True:
        try:
            if not profile_dir.exists():
                return
            shutil.rmtree(profile_dir, ignore_errors=True)
            if not profile_dir.exists():
                return
        except OSError:
            pass
        if time.monotonic() >= end:
            return
        time.sleep(0.2)


def _wait_until(done: Callable[[], bool], limit_s: float) -> bool:
    end = time.monotonic() + limit_s
    while not done():
        if time.monotonic() >= end:
            return False
        time.sleep(0.1)
    return True


def _platform_name(platform: str) -> str:
    return {"youtube": "YouTube", "instagram": "Instagram", "tiktok": "TikTok"}.get(platform, platform.title())


def _pause(page: Any, seconds: float) -> None:
    """Wait on the page, not beside it: only then does the library notice a window closed in the meantime."""
    t0 = time.monotonic()
    try:
        page.wait_for_timeout(int(seconds * 1000))
    except Exception:  # noqa: BLE001
        pass  # window gone or still loading: the caller looks at the page next
    rest = seconds - (time.monotonic() - t0)
    if rest > 0:
        time.sleep(rest)


def _is_network_error(e: BaseException) -> bool:
    """The page could not be reached at all. A slow page or a redirect mid-load is not that."""
    text = str(e)
    return "net::ERR_" in text and "net::ERR_ABORTED" not in text


def _move_profile_safely(src: Path, dst: Path) -> Path:
    """Move a closed browser profile dir to `dst` with Windows handle-release retries; falls back to `src`."""
    try:
        src_r = src.expanduser().resolve()
        dst_r = dst.expanduser().resolve()
    except OSError:
        return src
    if src_r == dst_r:
        return dst
    dst_r.parent.mkdir(parents=True, exist_ok=True)
    if dst_r.exists():
        # Never clobber an active profile; if stale and unlocked, replace cleanly.
        if post_browser.chrome_holds_profile(dst_r):
            return src
        backup = dst_r.parent / f".old_{dst_r.name}_{uuid.uuid4().hex[:6]}"
        try:
            os.replace(dst_r, backup)
            shutil.rmtree(backup, ignore_errors=True)
        except OSError:
            shutil.rmtree(dst_r, ignore_errors=True)
    for attempt in range(10):
        try:
            shutil.move(str(src_r), str(dst_r))
            return dst_r
        except OSError:
            if attempt < 9:
                time.sleep(0.25)
    return src_r


def _rel_profile_dir(home: Path, profile_dir: Path) -> str:
    try:
        rel = profile_dir.expanduser().resolve().relative_to(home.expanduser().resolve())
        return rel.as_posix()
    except ValueError:
        return str(profile_dir)


# ---- browser-status & browser-install (OB4) -------------------------------------------------------------------


def verb_browser_status() -> dict[str, Any]:
    """Strictly read-only browser capability check (OB4): Chrome -> Edge (Windows) -> Playwright Chromium."""
    spec = post_browser.resolve_browser()
    return {
        "ok": True,
        "ready": spec is not None,
        "kind": spec.kind if spec else None,
        "label": spec.label if spec else None,
        "executable": str(spec.executable_path) if (spec and spec.executable_path) else None,
        "needs_download": spec is None,
        "headless_checks": True,
        "visible_window_reason": VISIBLE_SIGNIN_REASON,
        "visible_window_note": VISIBLE_POSTING_NOTE,
    }


def verb_browser_install() -> dict[str, Any]:
    """Install Playwright/Patchright Chromium once if no supported browser is installed (OB4)."""
    spec_before = post_browser.resolve_browser()
    if spec_before is not None:
        return {
            "ok": True,
            "ready": True,
            "installed_now": False,
            "kind": spec_before.kind,
            "label": spec_before.label,
            "executable": str(spec_before.executable_path) if spec_before.executable_path else None,
            "detail": f"Using {spec_before.label}.",
        }
    ok, code, msg = post_browser.install_chromium()
    if not ok:
        return {"ok": False, "code": code, "error": msg}
    spec_after = post_browser.resolve_browser()
    return {
        "ok": True,
        "ready": spec_after is not None,
        "installed_now": True,
        "kind": spec_after.kind if spec_after else "chromium",
        "label": spec_after.label if spec_after else "Chromium",
        "executable": str(spec_after.executable_path) if (spec_after and spec_after.executable_path) else None,
        "detail": msg,
    }


# ---- page inspection for YouTube, Instagram, TikTok (OB2, OB3, OB8) ------------------------------------------


def _safe_url(page: Any) -> str:
    try:
        return str(getattr(page, "url", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def _safe_title(page: Any) -> str:
    try:
        return str(page.title() or "")
    except Exception:  # noqa: BLE001
        return ""


_UNSET = object()


def _safe_eval(page: Any, expr: str, arg: Any = _UNSET) -> Any:
    try:
        if arg is _UNSET:
            return page.evaluate(expr)
        return page.evaluate(expr, arg)
    except Exception:  # noqa: BLE001
        return None


def _clean_handle(raw: Any) -> str:
    s = str(raw or "").strip()
    if s.startswith("@"):
        s = s[1:].strip()
    return s


def other_channel(seen: str | None, expected: str | None) -> str:
    """Say in names, never in channel codes, that the sign-in reached another YouTube channel than the account's."""
    seen, expected = _clean_handle(seen or ""), _clean_handle(expected or "")
    if seen and expected and _norm_handle(seen) != _norm_handle(expected):
        return f"Signed in as @{seen}, expected @{expected}."
    return f"Signed in to a different YouTube channel, expected @{expected}." if expected else "Signed in to a different YouTube channel."


def _norm_handle(raw: Any) -> str:
    return _clean_handle(raw).lower()


def _is_login_or_challenge_page(platform: str, page: Any, url: str) -> tuple[bool, str | None]:
    """Return (is_waiting_on_login_or_challenge, optional_detail)."""
    low = url.lower()
    parsed = urlparse(low)
    host = parsed.netloc
    path = parsed.path or ""

    has_pw = bool(
        _safe_eval(
            page,
            """() => {
                if (document.querySelector('[data-signin-page="true"], [data-autoclip-login="true"]')) return true;
                const pw = document.querySelector('input[type="password"]');
                if (!pw) return false;
                const st = window.getComputedStyle(pw);
                return st && st.display !== 'none' && st.visibility !== 'hidden';
            }""",
        )
    )
    if has_pw:
        return True, None

    if platform == "youtube":
        if "/challenge" in path:
            return True, "Complete the security check in the browser window."
        if "accounts.google.com" in host or "/signin" in path or "/servicelogin" in path or "/login" in path:
            return True, None
    elif platform == "instagram":
        if "/accounts/login" in path or path == "/login" or "/login/" in path:
            return True, None
        if "/challenge" in path or "/two_factor" in path:
            return True, "Complete the Instagram security check in the browser window."
    elif platform == "tiktok":
        if "/login" in path or "/signup" in path:
            return True, None
        if "/verify" in path or "captcha" in low:
            return True, "Complete the TikTok verification check in the browser window."

    return False, None


def _extract_youtube_channels(page: Any, url: str) -> list[dict[str, str]]:
    """Detect a multi-channel YouTube switcher page and extract [{channel_id, handle, title}]."""
    raw = _safe_eval(
        page,
        """() => {
            const url = (window.location.href || '').toLowerCase();
            const isSwitcher =
                url.includes('channel_switcher') ||
                !!document.querySelector('ytd-channel-switcher-page-renderer, [data-channel-switcher="true"], [data-autoclip-channels]');
            const items = [];
            const seen = new Set();
            const add = (cid, handle, title) => {
                const id = String(cid || '').trim();
                if (!/^UC[A-Za-z0-9_-]{22}$/.test(id) || seen.has(id)) return;
                seen.add(id);
                items.push({
                    channel_id: id,
                    handle: String(handle || '').trim().replace(/^@/, ''),
                    title: String(title || '').trim()
                });
            };

            const jsonHost = document.querySelector('[data-autoclip-channels]');
            if (jsonHost) {
                try {
                    const arr = JSON.parse(jsonHost.getAttribute('data-autoclip-channels') || '[]');
                    if (Array.isArray(arr)) {
                        for (const c of arr) add(c.channel_id || c.id, c.handle, c.title || c.name);
                    }
                } catch (_) {}
            }

            const choiceNodes = document.querySelectorAll('[data-channel-choice], [data-channel-id]');
            if (isSwitcher || choiceNodes.length >= 2) {
                for (const el of choiceNodes) {
                    const cid = el.getAttribute('data-channel-id') || '';
                    const h = el.getAttribute('data-handle') || el.getAttribute('data-channel-handle') || '';
                    const t = el.getAttribute('data-title') || (el.textContent || '').trim().split('\\n')[0] || '';
                    add(cid, h, t);
                }
            }

            if (isSwitcher && items.length < 2) {
                for (const a of document.querySelectorAll('a[href*="/channel/UC"]')) {
                    const href = a.getAttribute('href') || '';
                    const m = href.match(/\\/channel\\/(UC[A-Za-z0-9_-]{22})/);
                    if (!m) continue;
                    const txt = (a.textContent || '').trim();
                    const hm = txt.match(/@([A-Za-z0-9._-]{1,64})/);
                    const title = txt.replace(/@[A-Za-z0-9._-]+/g, '').trim().split('\\n')[0] || '';
                    add(m[1], hm ? hm[1] : '', title);
                }
            }
            return items;
        }""",
    )
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("channel_id") or "").strip()
        if not _CHANNEL_ID_RE.fullmatch(cid) or cid in seen:
            continue
        seen.add(cid)
        handle = _clean_handle(item.get("handle") or "")
        title = str(item.get("title") or "").strip()
        out.append({"channel_id": cid, "handle": handle or cid, "title": title or (f"@{handle}" if handle else cid)})
    return out


def _extract_youtube_identity(page: Any, url: str) -> tuple[str | None, str | None]:
    """Return (handle, channel_id) strictly from the current signed-in YouTube page."""
    cid: str | None = None
    m_url_cid = _CHANNEL_ID_RE.search(url)
    if m_url_cid:
        cid = m_url_cid.group(1)

    handle: str | None = None
    m_url_h = re.search(r"/@([A-Za-z0-9._-]{1,64})", url)
    if m_url_h:
        handle = _clean_handle(m_url_h.group(1))

    info = _safe_eval(
        page,
        """() => {
            const out = { signedIn: false, handle: '', channelId: '' };
            const marker = document.querySelector('[data-autoclip-handle]');
            if (marker) {
                out.handle = (marker.getAttribute('data-autoclip-handle') || '').trim();
                out.channelId = (marker.getAttribute('data-channel-id') || '').trim();
                out.signedIn = true;
                return out;
            }
            if (document.querySelector('[data-autoclip-signed-in="true"]')) {
                out.signedIn = true;
            }
            const sels = ['#channel-handle', 'ytd-channel-name', '#entity-name', 'yt-formatted-string', 'a[href*="/@"]'];
            for (const sel of sels) {
                const nodes = document.querySelectorAll(sel);
                for (let i = 0; i < Math.min(nodes.length, 8); i++) {
                    const n = nodes[i];
                    const href = n.getAttribute ? (n.getAttribute('href') || '') : '';
                    const hmHref = href.match(/\\/@([A-Za-z0-9._-]{1,64})/);
                    if (hmHref) {
                        out.handle = hmHref[1];
                        out.signedIn = true;
                        break;
                    }
                    const txt = (n.textContent || '').trim();
                    const hm = txt.match(/@([A-Za-z0-9._-]{1,64})/);
                    if (hm) {
                        out.handle = hm[1];
                        out.signedIn = true;
                        break;
                    }
                }
                if (out.handle) break;
            }
            if (!out.channelId) {
                const chEl = document.querySelector('[data-channel-id]');
                if (chEl) out.channelId = (chEl.getAttribute('data-channel-id') || '').trim();
            }
            if (!out.channelId) {
                const link = document.querySelector('a[href*="/channel/UC"]');
                if (link) {
                    const m = (link.getAttribute('href') || '').match(/\\/channel\\/(UC[A-Za-z0-9_-]{22})/);
                    if (m) out.channelId = m[1];
                }
            }
            return out;
        }""",
    )
    if isinstance(info, dict):
        if not handle and info.get("handle"):
            handle = _clean_handle(info["handle"])
        if not cid and info.get("channelId") and _CHANNEL_ID_RE.fullmatch(str(info["channelId"])):
            cid = str(info["channelId"])
        signed_in = bool(info.get("signedIn")) or bool(cid and "studio.youtube.com" in url.lower())
    else:
        signed_in = bool(cid and "studio.youtube.com" in url.lower())

    if not signed_in and not handle:
        return None, None
    return handle, cid


def _dismiss_instagram_popups(page: Any, url: str) -> bool:
    """Dismiss post-login Instagram pop-ups ('Save login info?', 'Turn on Notifications', cookie modal).

    Returns True when a popup button was clicked so the caller can re-inspect on the next tick.
    """
    low = url.lower()
    on_onetap = "/accounts/onetap" in low
    clicked = bool(
        _safe_eval(
            page,
            """(onOnetap) => {
                const norm = s => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                const visible = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const st = window.getComputedStyle(el);
                    return st && st.display !== 'none' && st.visibility !== 'hidden';
                };
                const bodyText = norm(document.body ? document.body.innerText : '');
                const hasPopupHint =
                    onOnetap ||
                    bodyText.includes('save your login info') ||
                    bodyText.includes('save login info') ||
                    bodyText.includes('turn on notifications') ||
                    !!document.querySelector('[role="dialog"], [data-autoclip-popup="true"]');
                if (!hasPopupHint) return false;

                const targets = [
                    'not now',
                    'decline optional cookies',
                    'only allow essential cookies'
                ];
                const candidates = document.querySelectorAll('button, [role="button"], a');
                for (const el of candidates) {
                    if (!visible(el)) continue;
                    const label = norm(el.innerText || el.textContent || el.getAttribute('aria-label'));
                    if (targets.includes(label)) {
                        el.click();
                        return true;
                    }
                }
                return false;
            }""",
            on_onetap,
        )
    )
    return clicked


def _extract_instagram_handle(ctx: Any, page: Any, url: str) -> str | None:
    """Read signed-in Instagram handle strictly from the page (never invented)."""
    info = _safe_eval(
        page,
        """() => {
            const out = { signedIn: false, handle: '' };
            const marker = document.querySelector('[data-autoclip-handle]');
            if (marker) {
                out.handle = (marker.getAttribute('data-autoclip-handle') || '').trim();
                out.signedIn = true;
                return out;
            }
            if (document.querySelector('[data-autoclip-signed-in="true"]')) {
                out.signedIn = true;
            }
            const profLink = document.querySelector('a[data-testid="profile-link"]');
            if (profLink) {
                const href = profLink.getAttribute('href') || '';
                const parts = href.split('?')[0].split('/').filter(Boolean);
                if (parts.length === 1) {
                    out.handle = parts[0];
                    out.signedIn = true;
                    return out;
                }
            }
            for (const a of document.querySelectorAll('a[href]')) {
                const hasProfileImg = a.querySelector('[aria-selected] img, img[alt*="profile picture" i]');
                const aria = (a.getAttribute('aria-label') || '').toLowerCase();
                if (!hasProfileImg && aria !== 'profile') continue;
                const href = a.getAttribute('href') || '';
                if (!href.startsWith('/')) continue;
                const parts = href.split('?')[0].split('/').filter(Boolean);
                if (parts.length === 1) {
                    out.handle = parts[0];
                    out.signedIn = true;
                    return out;
                }
            }
            return out;
        }""",
    )
    handle: str | None = None
    signed_in = False
    if isinstance(info, dict):
        signed_in = bool(info.get("signedIn"))
        cand = _clean_handle(info.get("handle") or "")
        if cand and cand.lower() not in _IG_RESERVED:
            handle = cand

    # On real instagram.com also verify authenticated session cookie ds_user_id is present.
    host = urlparse(url).netloc.lower()
    if "instagram.com" in host:
        try:
            cookies = ctx.cookies(url) or []
        except Exception:  # noqa: BLE001
            cookies = []
        ds_ids = {c.get("value") for c in cookies if isinstance(c, dict) and c.get("name") == "ds_user_id" and c.get("value")}
        if not ds_ids:
            return None

    return handle if (signed_in and handle) else None


def _tiktok_accounts_disagree(tt_mod: Any, page: Any) -> bool:
    """True when the page's own account blocks name more than one signed-in account."""
    collect = getattr(tt_mod, "_handles_from_hydration_html", None)
    try:
        return callable(collect) and len(collect(page.content() or "")) > 1
    except Exception:  # noqa: BLE001
        return False


def _extract_tiktok_handle(page: Any, url: str) -> str | None:
    """Read signed-in TikTok handle strictly from the page (never invented)."""
    from . import appbridge

    tt_mod, _c, _e = appbridge._load_tiktok_module()
    if tt_mod is not None:
        reader = getattr(tt_mod, "read_signed_in_handle", None)
        if callable(reader):
            try:
                found = reader(page)
                if found:
                    return _clean_handle(found)
            except Exception:  # noqa: BLE001
                pass
        if _tiktok_accounts_disagree(tt_mod, page):
            return None

    m_url = re.search(r"/@([A-Za-z0-9._-]{1,64})", url)
    if m_url and m_url.group(1).lower() not in _TT_RESERVED:
        return _clean_handle(m_url.group(1))

    info = _safe_eval(
        page,
        """() => {
            const out = { signedIn: false, handle: '' };
            const marker = document.querySelector('[data-autoclip-handle]');
            if (marker) {
                out.handle = (marker.getAttribute('data-autoclip-handle') || '').trim();
                out.signedIn = true;
                return out;
            }
            if (document.querySelector('[data-autoclip-signed-in="true"]')) {
                out.signedIn = true;
            }
            const icon = document.querySelector('[data-e2e="profile-icon"], a[data-e2e="nav-profile"]');
            if (icon) {
                const a = icon.closest ? (icon.closest('a[href]') || icon) : icon;
                const href = a.getAttribute ? (a.getAttribute('href') || '') : '';
                const m = href.match(/\\/@([A-Za-z0-9._-]{1,64})/);
                if (m) {
                    out.handle = m[1];
                    out.signedIn = true;
                    return out;
                }
            }
            return out;
        }""",
    )
    if isinstance(info, dict) and info.get("signedIn") and info.get("handle"):
        cand = _clean_handle(info["handle"])
        if cand and cand.lower() not in _TT_RESERVED:
            return cand
    return None


def _clean_user_id(raw: Any) -> str | None:
    val = str(raw or "").strip()
    if not val or len(val) > 128 or any(c.isspace() for c in val):
        return None
    return val


def _extract_instagram_user_id(ctx: Any, page: Any, url: str) -> str | None:
    """Read stable Instagram numeric user id from ds_user_id cookie or page marker (AC2)."""
    from .post.instagram import cookie_user_id

    uid = _clean_user_id(cookie_user_id(ctx, url))
    if uid:
        return uid
    marker = _safe_eval(
        page,
        """() => {
            const el = document.querySelector('[data-autoclip-user-id]');
            return el ? (el.getAttribute('data-autoclip-user-id') || '').trim() : '';
        }""",
    )
    return _clean_user_id(marker)


def _extract_tiktok_user_id(page: Any) -> str | None:
    """Read stable TikTok user id from hydration app-context JSON or page marker (AC2)."""
    from . import appbridge

    tt_mod, _c, _e = appbridge._load_tiktok_module()
    if tt_mod is not None:
        reader = getattr(tt_mod, "read_signed_in_user_id", None)
        if callable(reader):
            try:
                found = _clean_user_id(reader(page))
                if found:
                    return found
            except Exception:  # noqa: BLE001
                pass
    marker = _safe_eval(
        page,
        """() => {
            const el = document.querySelector('[data-autoclip-user-id]');
            if (el) return (el.getAttribute('data-autoclip-user-id') || '').trim();
            const scripts = document.querySelectorAll('script#__UNIVERSAL_DATA_FOR_REHYDRATION__, script#SIGI_STATE');
            for (const sc of scripts) {
                try {
                    const data = JSON.parse(sc.textContent || '{}');
                    const u = (data.__DEFAULT_SCOPE__ && data.__DEFAULT_SCOPE__['webapp.app-context'] && data.__DEFAULT_SCOPE__['webapp.app-context'].user)
                        || (data.AppContext && data.AppContext.appContext && data.AppContext.appContext.user);
                    if (u && typeof u === 'object') {
                        const id = u.uid || u.secUid || u.id || '';
                        if (id) return String(id).trim();
                    }
                } catch (_) {}
            }
            return '';
        }""",
    )
    return _clean_user_id(marker)


def inspect_signin_page(platform: str, ctx: Any, page: Any) -> tuple[str, dict[str, Any]]:
    """Inspect the live browser page during interactive sign-in.

    Returns (outcome, payload) where outcome is one of:
      - 'waiting': still on login/2FA/challenge page
      - 'popup_dismissed': dismissed an Instagram post-login popup; re-check next tick
      - 'pick_channel': YouTube account owns multiple channels; user picks one in app
      - 'signed_in': verified signed-in state with real handle (and channel_id for YouTube)
    """
    url = _safe_url(page)
    if not url or url.startswith("about:"):
        return "waiting", {}

    waiting, detail = _is_login_or_challenge_page(platform, page, url)
    if waiting:
        return "waiting", {"detail": detail} if detail else {}

    if platform == "youtube":
        channels = _extract_youtube_channels(page, url)
        if len(channels) >= 2:
            return "pick_channel", {"channels": channels}
        handle, cid = _extract_youtube_identity(page, url)
        if handle or cid:
            payload: dict[str, Any] = {"handle": handle or cid, "channel_id": cid}
            if cid:
                payload["platform_user_id"] = cid
            return "signed_in", payload
        return "waiting", {}

    if platform == "instagram":
        if _dismiss_instagram_popups(page, url):
            return "popup_dismissed", {"detail": "Dismissed Instagram pop-up..."}
        handle = _extract_instagram_handle(ctx, page, url)
        if handle:
            user_id = _extract_instagram_user_id(ctx, page, url)
            payload = {"handle": handle}
            if user_id:
                payload["instagram_user_id"] = user_id
                payload["platform_user_id"] = user_id
            return "signed_in", payload
        return "waiting", {}

    if platform == "tiktok":
        handle = _extract_tiktok_handle(page, url)
        if handle:
            tt_uid = _extract_tiktok_user_id(page)
            payload = {"handle": handle}
            if tt_uid:
                payload["platform_user_id"] = tt_uid
            return "signed_in", payload
        return "waiting", {}

    return "waiting", {}


# ---- finalizing a verified sign-in into accounts.yaml + state.db (OB2, OB5, OB6) -----------------------------


def _save_account_check(
    conn: Any,
    account_id: str,
    *,
    state: str,
    handle_seen: str | None,
    expected_handle: str,
    why: str | None,
    checked_at: datetime,
) -> None:
    db.kv_set(
        conn,
        f"{db.ACCOUNT_CHECK_PREFIX}{account_id}",
        json.dumps({
            "state": state,
            "handle_seen": handle_seen,
            "why": why,
            "checked_at": iso(checked_at),
            "expected_handle": _norm_handle(expected_handle),
        }),
    )


def _remove_replaced_account(cfg: Config, replace_account_id: str | None, saved_id: str | None) -> None:
    """Remove an old account only after the replacement account was saved (AC4)."""
    from . import appbridge

    if not replace_account_id or not saved_id or replace_account_id == saved_id:
        return
    fresh = load(cfg.home)
    old = fresh.account(replace_account_id)
    if old is None:
        return
    try:
        appbridge.yaml_remove_account(fresh.accounts_file, replace_account_id)
    except Exception:  # noqa: BLE001
        return
    # Best-effort cleanup of old profile if unused and inside home/profiles.
    try:
        profiles_root = (fresh.home / "profiles").resolve()
        old_p = old.profile_dir.resolve()
        reloaded = load(cfg.home)
        still_used = any(a.profile_dir.resolve() == old_p for a in reloaded.accounts)
        if not still_used and old_p.is_dir() and profiles_root in old_p.parents and not post_browser.chrome_holds_profile(old_p):
            shutil.rmtree(old_p, ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass
    log_event(fresh, "signin", "info", "replaced old account after clean switch", old_id=replace_account_id, new_id=saved_id)


def _finalize_account(
    cfg: Config,
    *,
    platform: str,
    handle: str,
    profile_dir: Path,
    channel_id: str | None = None,
    instagram_user_id: str | None = None,
    platform_user_id: str | None = None,
    existing_account_id: str | None = None,
    replace_account_id: str | None = None,
    now: datetime | None = None,
) -> tuple[str, dict[str, Any]]:
    """Save or verify an account after a closed browser sign-in session.

    Returns (status, payload) where status is 'connected' or 'wrong_account'.
    Always enforces OB5 (`posting: false` on new accounts), OB6 (`wrong_account` never posts),
    AC2 (store stable platform user id when available), and AC4 (atomic optional replace).
    """
    with post_browser.file_lock(cfg.home / "locks" / "signin-finalize.lock", wait_seconds=15.0):
        status, payload = _save_signed_in_account(
            cfg, platform, handle, profile_dir, channel_id, instagram_user_id,
            platform_user_id, existing_account_id, now,
        )
        if status == "connected" and replace_account_id:
            saved_id = (payload.get("account") or {}).get("id")
            _remove_replaced_account(cfg, replace_account_id, saved_id)
            if saved_id and saved_id != replace_account_id:
                payload["replaced_account_id"] = replace_account_id
        return status, payload


def _save_signed_in_account(
    cfg: Config,
    platform: str,
    handle: str,
    profile_dir: Path,
    channel_id: str | None,
    instagram_user_id: str | None,
    platform_user_id: str | None,
    existing_account_id: str | None,
    now: datetime | None,
) -> tuple[str, dict[str, Any]]:
    from . import appbridge

    ts = now or datetime.now(timezone.utc)
    clean_h = _clean_handle(handle)
    fresh = load(cfg.home)
    platform_accounts = [a for a in fresh.accounts if a.platform == platform]
    channel_id = channel_id if platform == "youtube" and _CHANNEL_ID_RE.fullmatch(channel_id or "") else None
    stable_uid = channel_id if platform == "youtube" else _clean_user_id(platform_user_id or instagram_user_id)
    ig_uid = _clean_user_id(instagram_user_id or (stable_uid if platform == "instagram" else None))
    channel_match = next((a for a in platform_accounts if channel_id and a.channel_id == channel_id), None)
    uid_match = next(
        (a for a in platform_accounts if stable_uid and platform != "youtube" and a.platform_user_id == stable_uid),
        None,
    )

    def remember_instagram(conn: Any, account_id: str) -> None:
        if platform == "instagram" and ig_uid:
            db.kv_set(conn, db.instagram_identity_key(account_id, clean_h), ig_uid, commit=False)

    # Case 1: Re-authenticating an explicit existing account row (`--id`).
    if existing_account_id:
        acct = fresh.account(existing_account_id)
        if acct is None:
            return "error", {"code": "not_found", "error": f"Account {existing_account_id!r} was removed while signing in."}
        expected_h = _clean_handle(acct.handle)
        if acct.platform != platform:
            return "error", {"code": "wrong_platform", "error": "The account is on a different platform."}
        if acct.channel_id and channel_id:
            why = None if acct.channel_id == channel_id else other_channel(clean_h, acct.handle)
        elif channel_match is not None and channel_match.id != acct.id:
            why = "That YouTube channel is already connected to a different account."
        elif expected_h and _norm_handle(clean_h) != _norm_handle(expected_h):
            why = f"Signed in as @{clean_h}, expected @{expected_h}."
        else:
            why = None
        if why:
            if getattr(acct, "posting", False):
                try:
                    appbridge.yaml_update_account(fresh.accounts_file, acct.id, {"posting": False})
                except Exception:  # noqa: BLE001
                    pass
            conn = appbridge._rw_db(fresh)
            try:
                _save_account_check(
                    conn,
                    acct.id,
                    state="wrong_account",
                    handle_seen=clean_h,
                    expected_handle=expected_h,
                    why=why,
                    checked_at=ts,
                )
                conn.commit()
            finally:
                conn.close()
            reloaded = load(cfg.home)
            re_acct = reloaded.account(acct.id)
            acct_obj = None
            if re_acct is not None:
                with appbridge._ro_db(reloaded.db_path) as rconn:
                    acct_obj = appbridge._build_account_obj(re_acct, rconn, reloaded, ts)
            return "wrong_account", {
                "account": acct_obj,
                "handle_seen": clean_h,
                "expected_handle": expected_h,
                "error": why,
                "code": "wrong_account",
            }

        # Matching existing account: save channel_id if YouTube and previously missing, record connected.
        updates: dict[str, Any] = {}
        if platform == "youtube" and channel_id and not acct.channel_id:
            updates["channel_id"] = channel_id
        if platform != "youtube" and stable_uid and not acct.platform_user_id:
            updates["platform_user_id"] = stable_uid
        if acct.created_at is None and acct.schedule_start is None:
            updates["connected_at"] = ts.astimezone().date().isoformat()  # added before the app stored the day (CA1)
        if updates:
            try:
                appbridge.yaml_update_account(fresh.accounts_file, acct.id, updates)
            except Exception:  # noqa: BLE001
                pass
        conn = appbridge._rw_db(fresh)
        try:
            remember_instagram(conn, acct.id)
            _save_account_check(
                conn,
                acct.id,
                state="connected",
                handle_seen=clean_h,
                expected_handle=expected_h or clean_h,
                why=None,
                checked_at=ts,
            )
            conn.commit()
        finally:
            conn.close()
        reloaded = load(cfg.home)
        re_acct = reloaded.account(acct.id)
        with appbridge._ro_db(reloaded.db_path) as rconn:
            acct_obj = appbridge._build_account_obj(re_acct, rconn, reloaded, ts) if re_acct else None
        log_event(reloaded, "signin", "info", "account reconnected", account_id=acct.id, platform=platform)
        return "connected", {"account": acct_obj, "handle_seen": clean_h, "reconnected": True}

    # A known YouTube channel can only reconnect the row owning that channel ID.
    by_handle = next(
        (a for a in platform_accounts if _norm_handle(a.handle) == _norm_handle(clean_h)), None,
    )
    if platform == "youtube" and (channel_id or (by_handle and by_handle.channel_id)):
        existing_match = channel_match
    elif uid_match is not None:
        existing_match = uid_match
    else:
        existing_match = by_handle

    if existing_match is not None:
        final_profile = _move_profile_safely(profile_dir, existing_match.profile_dir)
        updates = {"profile_dir": _rel_profile_dir(fresh.home, final_profile)}
        # The handle may be a channel-ID label or may belong to a different configured row.
        if clean_h != channel_id and by_handle in (None, existing_match) and _norm_handle(existing_match.handle) != _norm_handle(clean_h):
            updates["handle"] = clean_h
        if platform != "youtube" and stable_uid and not existing_match.platform_user_id:
            updates["platform_user_id"] = stable_uid
        if existing_match.created_at is None and existing_match.schedule_start is None:
            updates["connected_at"] = ts.astimezone().date().isoformat()  # added before the app stored the day (CA1)
        appbridge.yaml_update_account(fresh.accounts_file, existing_match.id, updates)
        reloaded = load(cfg.home)
        conn = appbridge._rw_db(reloaded)
        try:
            remember_instagram(conn, existing_match.id)
            _save_account_check(
                conn,
                existing_match.id,
                state="connected",
                handle_seen=clean_h,
                # The handle the account keeps. A channel shown by its id only is still that account.
                expected_handle=updates.get("handle") or existing_match.handle,
                why=None,
                checked_at=ts,
            )
            conn.commit()
        finally:
            conn.close()
        re_acct = reloaded.account(existing_match.id)
        with appbridge._ro_db(reloaded.db_path) as rconn:
            acct_obj = appbridge._build_account_obj(re_acct, rconn, reloaded, ts) if re_acct else None
        log_event(reloaded, "signin", "info", "existing account reconnected", account_id=existing_match.id, platform=platform)
        return "connected", {"account": acct_obj, "handle_seen": clean_h, "reconnected": True}

    # Brand new account: always active=True, posting=False (OB5).
    if platform == "youtube":
        used = {_norm_handle(a.handle) for a in platform_accounts}
        if not clean_h or _norm_handle(clean_h) in used:
            base = channel_id or clean_h or "youtube"
            clean_h = base
            suffix = 2
            while _norm_handle(clean_h) in used:
                clean_h = f"{base[:72]}_{suffix}"
                suffix += 1

    existing_ids = {a.id for a in fresh.accounts}
    aid = appbridge._make_account_id(platform, clean_h, existing_ids)
    target_profile = fresh.home / "profiles" / aid
    registered_profiles = {a.profile_dir.resolve() for a in fresh.accounts}
    if profile_dir.resolve() in registered_profiles:
        return "error", {"code": "profile_in_use", "error": "This browser profile belongs to a connected account."}
    final_profile = profile_dir if target_profile.exists() or target_profile.resolve() in registered_profiles else _move_profile_safely(profile_dir, target_profile)
    entry: dict[str, Any] = {
        "id": aid,
        "platform": platform,
        "handle": clean_h,
        "profile_dir": _rel_profile_dir(fresh.home, final_profile),
        "active": True,
        "posting": False,
    }
    if platform == "youtube" and channel_id and _CHANNEL_ID_RE.fullmatch(channel_id):
        entry["channel_id"] = channel_id
    elif platform != "youtube" and stable_uid:
        entry["platform_user_id"] = stable_uid

    appbridge.add_connected_account(fresh, entry)
    reloaded = load(cfg.home)
    conn = appbridge._rw_db(reloaded)
    try:
        remember_instagram(conn, aid)
        _save_account_check(
            conn,
            aid,
            state="connected",
            handle_seen=clean_h,
            expected_handle=clean_h,
            why=None,
            checked_at=ts,
        )
        conn.commit()
    finally:
        conn.close()

    re_acct = reloaded.account(aid)
    with appbridge._ro_db(reloaded.db_path) as rconn:
        acct_obj = appbridge._build_account_obj(re_acct, rconn, reloaded, ts) if re_acct else None
    log_event(reloaded, "signin", "info", "account connected", account_id=aid, platform=platform)
    return "connected", {"account": acct_obj, "handle_seen": clean_h, "reconnected": False}


# ---- detached worker & bridge verbs (OB2, OB3, OB4, OB6) -----------------------------------------------------


def _spawn_signin_worker(cfg: Config, session_id: str) -> subprocess.Popen[Any]:
    from . import appbridge

    home_str = str(cfg.home.expanduser().resolve())
    cmd = [
        sys.executable,
        "-m",
        "autoclip.appbridge",
        "_signin_worker",
        "--home",
        home_str,
        "--session",
        session_id,
    ]
    env = {**os.environ, "AUTOCLIP_HOME": home_str}
    return subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **appbridge._detached_popen_kwargs(),
    )


def run_signin_worker(
    home: Path,
    session_id: str,
    *,
    opener: Callable[..., Any] | None = None,
    installer: Callable[..., tuple[bool, str, str]] | None = None,
    poll_interval_s: float = POLL_INTERVAL_S,
    awake_timeout_s: float = AWAKE_TIMEOUT_S,
) -> int:
    """Detached worker: installs Chromium if needed, opens visible sign-in window, watches until signed in or closed."""
    cfg = load(home)
    cfg.profile_lock_timeout_s = connections.CHECK_LOCK_TIMEOUT_S
    sfile = _session_file(cfg.home, session_id)
    doc = _read_session(sfile)
    if doc is None:
        return 1
    if _cancel_requested(sfile):
        return 0

    platform = str(doc.get("platform") or "").strip().lower()
    existing_id = doc.get("existing_account_id") or None
    profile_dir = Path(str(doc.get("profile_dir") or _staging_profile_dir(cfg.home, session_id)))
    target_url = str(doc.get("login_url") or login_url(platform))
    doc["worker_pid"] = os.getpid()

    def save(**updates: Any) -> None:
        doc.update(updates)
        if _cancel_requested(sfile):
            return
        _write_session(sfile, doc)

    # 1. Ensure a supported browser exists (OB4: Chrome -> Edge -> one-time Chromium download).
    if opener is None:
        spec = post_browser.resolve_browser()
        if spec is None:
            save(
                status="downloading_browser",
                progress_pct=2,
                detail="Downloading Chromium (one-time)...",
            )
            install_fn = installer or post_browser.install_chromium

            def on_progress(pct: int, msg: str) -> None:
                save(status="downloading_browser", progress_pct=pct, detail=msg)

            if _cancel_requested(sfile):
                return 0
            ok, code, msg = install_fn(progress_cb=on_progress)
            if not ok:
                if not existing_id:
                    _cleanup_staging(profile_dir)
                save(status="error", code=code, error=msg, detail=msg)
                return 1
            spec = post_browser.resolve_browser()
        if spec is not None:
            doc["browser_kind"] = spec.kind
            doc["browser_label"] = spec.label

    save(
        status="opening",
        progress_pct=100,
        detail="Opening browser window...",
    )

    if _cancel_requested(sfile):
        return 0
    use_opener = opener if opener is not None else connections._default_opener()
    detected_outcome: str | None = None
    detected_payload: dict[str, Any] = {}

    try:
        with connections._open(use_opener, profile_dir, False, cfg) as (ctx, page):
            for attempt in range(1, FIRST_LOAD_TRIES + 1):
                try:
                    connections._goto(page, target_url)
                except Exception as e:  # noqa: BLE001
                    if "has been closed" in str(e):
                        detected_outcome = "closed"
                        break
                    if not _is_network_error(e):
                        break  # slow page or redirect: the window stays open and the person can go on
                    if attempt == FIRST_LOAD_TRIES:
                        detected_outcome = "offline"
                        break
                    save(status="opening", detail="The page did not load. Trying again...")
                    time.sleep(FIRST_LOAD_RETRY_S)
                else:
                    break
            if detected_outcome is None:
                save(
                    status="waiting",
                    detail="Browser window open. Finish signing in there.",
                )

            awake_elapsed = 0.0
            while detected_outcome is None:
                if _cancel_requested(sfile):
                    break

                if connections._page_closed(ctx, page):
                    break

                try:
                    outcome, payload = inspect_signin_page(platform, ctx, page)
                except Exception:  # noqa: BLE001
                    # Transient error (e.g. navigation mid-redirect or waking from sleep).
                    outcome, payload = "waiting", {}

                if outcome == "popup_dismissed":
                    save(status="waiting", detail=payload.get("detail") or "Dismissing pop-up...")
                    time.sleep(min(poll_interval_s, 0.8))
                    continue

                if outcome == "pick_channel":
                    # Let cookies flush briefly before closing the browser and letting the user pick in-app.
                    time.sleep(0.8)
                    detected_outcome = "pick_channel"
                    detected_payload = payload
                    break

                if outcome == "signed_in":
                    # Brief settle so cookies and local storage flush cleanly before closing browser (OB3).
                    time.sleep(1.0)
                    detected_outcome = "signed_in"
                    detected_payload = payload
                    break

                if payload.get("detail") and payload.get("detail") != doc.get("detail"):
                    save(status="waiting", detail=payload["detail"])

                if awake_elapsed >= awake_timeout_s:
                    detected_outcome = "timeout"
                    break

                t0 = time.time()
                _pause(page, poll_interval_s)
                wall_dt = max(0.0, time.time() - t0)
                if wall_dt > SLEEP_JUMP_THRESHOLD_S:
                    # Laptop slept: do not burn awake timeout while asleep.
                    awake_elapsed += poll_interval_s
                    log_event(cfg, "signin", "info", "sleep recovered during signin", session_id=session_id)
                    save(
                        status="waiting",
                        detail="Resumed after sleep. Finish signing in in the browser window.",
                    )
                else:
                    awake_elapsed += wall_dt
    except post_browser.ProfileBusy:
        save(
            status="error",
            code="profile_busy",
            error="This account's browser window is already open. Close it and try again.",
        )
        return 1
    except post_browser.BrowserMissingError as e:
        if not existing_id:
            _cleanup_staging(profile_dir)
        save(status="error", code="browser_missing", error=str(e))
        return 1
    except Exception as e:  # noqa: BLE001
        if not existing_id:
            _cleanup_staging(profile_dir)
        if "has been closed" in str(e):  # closed while the browser was still starting
            save(status="closed", code="window_closed", error=WINDOW_CLOSED_TEXT)
            return 0
        log_event(cfg, "signin", "warn", f"sign-in failed: {e}"[:500], session_id=session_id)
        save(status="error", code="signin_failed", error="The sign-in window could not be opened. Please try again.")
        return 1

    # Browser context is now cleanly closed (cookies flushed to disk).
    if _cancel_requested(sfile):
        if not existing_id:
            _cleanup_staging(profile_dir)
        return 0

    if detected_outcome == "pick_channel":
        save(
            status="pick_channel",
            channels=detected_payload.get("channels") or [],
            detail="Multiple YouTube channels found. Pick the channel you want to connect.",
        )
        return 0

    if detected_outcome == "signed_in":
        try:
            final_status, final_payload = _finalize_account(
                cfg,
                platform=platform,
                handle=str(detected_payload.get("handle") or ""),
                profile_dir=profile_dir,
                channel_id=detected_payload.get("channel_id"),
                instagram_user_id=detected_payload.get("instagram_user_id"),
                platform_user_id=detected_payload.get("platform_user_id"),
                existing_account_id=existing_id,
                replace_account_id=doc.get("replace_account_id") or None,
            )
        except Exception as e:  # noqa: BLE001
            save(status="error", code="write_failed", error=f"Signed in, but could not save account: {e}")
            return 1
        save(
            status=final_status,
            detail="Connected." if final_status == "connected" else final_payload.get("error"),
            **final_payload,
        )
        return 0

    if detected_outcome == "offline":
        if not existing_id:
            _cleanup_staging(profile_dir)
        msg = f"Could not reach {_platform_name(platform)}. Check your internet connection and try again."
        save(status="error", code="offline", error=msg, detail=msg)
        return 1

    if detected_outcome == "timeout":
        if not existing_id:
            _cleanup_staging(profile_dir)
        save(
            status="timeout",
            code="timeout",
            error="Sign-in timed out before completing. Click the platform to try again.",
        )
        return 0

    # User closed the window before signing in.
    if not existing_id:
        _cleanup_staging(profile_dir)
    save(
        status="closed",
        code="window_closed",
        error=WINDOW_CLOSED_TEXT,
    )
    return 0


def verb_account_signin_start(
    cfg: Config,
    *,
    platform: str,
    account_id: str | None = None,
    clean: bool = False,
    replace_account_id: str | None = None,
    spawner: Callable[[Config, str], Any] | None = None,
) -> dict[str, Any]:
    """Start a handleless, reconnect, or clean-profile switch browser sign-in session (OB2, OB4, OB6, AC4)."""
    plat = str(platform or "").strip().lower()
    if plat not in PLATFORMS:
        return {"ok": False, "code": "invalid_platform", "error": f"Platform must be one of {', '.join(PLATFORMS)}."}

    replace_id = str(replace_account_id or "").strip() or None
    if replace_id:
        clean = True
        old_acct = cfg.account(replace_id)
        if old_acct is None:
            return {"ok": False, "code": "not_found", "error": f"No account with id {replace_id!r}."}
        if old_acct.platform != plat:
            return {
                "ok": False,
                "code": "platform_mismatch",
                "error": f"Account {replace_id!r} is on {old_acct.platform}, not {plat}.",
            }

    existing: Account | None = None
    if account_id and not clean:
        existing = cfg.account(account_id)
        if existing is None:
            return {"ok": False, "code": "not_found", "error": f"No account with id {account_id!r}."}
        if existing.platform != plat:
            return {
                "ok": False,
                "code": "platform_mismatch",
                "error": f"Account {account_id!r} is on {existing.platform}, not {plat}.",
            }
        if post_browser.chrome_holds_profile(existing.profile_dir):
            return {
                "ok": False,
                "code": "profile_busy",
                "error": "A browser window is already open for this account. Close it and try again.",
            }

    session_id = f"si_{uuid.uuid4().hex[:12]}"
    profile_dir = existing.profile_dir if existing is not None else _staging_profile_dir(cfg.home, session_id)
    spec = post_browser.resolve_browser()
    initial_status = "opening" if spec is not None else "downloading_browser"
    initial_detail = "Opening browser window..." if spec is not None else "Downloading Chromium (one-time)..."

    doc: dict[str, Any] = {
        "session_id": session_id,
        "platform": plat,
        "existing_account_id": existing.id if existing is not None else None,
        "expected_handle": existing.handle if existing is not None else None,
        "clean_profile": bool(clean),
        "replace_account_id": replace_id,
        "profile_dir": str(profile_dir.expanduser()),
        "login_url": login_url(plat),
        "status": initial_status,
        "progress_pct": 100 if spec is not None else 0,
        "detail": initial_detail,
        "browser_kind": spec.kind if spec else None,
        "browser_label": spec.label if spec else None,
        "visible_window": True,
        "visible_window_reason": VISIBLE_SIGNIN_REASON,
        "channels": [],
        "account": None,
        "handle_seen": None,
        "reconnected": False,
        "error": None,
        "code": None,
        "worker_pid": None,
        "created_at": iso(datetime.now(timezone.utc)),
    }
    sfile = _session_file(cfg.home, session_id)
    try:
        _write_session(sfile, doc)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "code": "write_failed", "error": f"Could not create sign-in session: {e}"}

    spawn = spawner or _spawn_signin_worker
    try:
        proc = spawn(cfg, session_id)
        pid = getattr(proc, "pid", None)
        latest = _read_session(sfile)
        if isinstance(pid, int) and pid > 0 and latest and not latest.get("worker_pid") and not _cancel_requested(sfile):
            latest["worker_pid"] = pid
            _write_session(sfile, latest)
    except Exception as e:  # noqa: BLE001
        if existing is None:
            _cleanup_staging(profile_dir)
        return {"ok": False, "code": "spawn_failed", "error": f"Could not start sign-in watcher: {e}"}

    return {
        "ok": True,
        "session_id": session_id,
        "platform": plat,
        "status": initial_status,
        "browser_ready": spec is not None,
        "browser_kind": spec.kind if spec else None,
        "visible_window": True,
        "visible_window_reason": VISIBLE_SIGNIN_REASON,
        "detail": initial_detail,
    }


def verb_account_signin_status(cfg: Config, *, session_id: str) -> dict[str, Any]:
    """Read-only status check for an active or completed sign-in session."""
    sid = str(session_id or "").strip()
    if not _SESSION_ID_RE.fullmatch(sid):
        return {"ok": False, "code": "invalid_session", "error": "Invalid session id."}
    sfile = _session_file(cfg.home, sid)
    doc = _read_session(sfile)
    if doc is None:
        return {"ok": False, "code": "not_found", "error": f"No sign-in session {sid!r}."}

    status = str(doc.get("status") or "error")
    pid = doc.get("worker_pid")
    if status in ("downloading_browser", "opening", "waiting") and isinstance(pid, int) and pid > 0:
        if not post_browser._pid_alive(pid):
            # Re-read once in case worker exited right after writing the final status.
            fresh_doc = _read_session(sfile)
            if fresh_doc is not None and fresh_doc.get("status") not in ("downloading_browser", "opening", "waiting"):
                doc = fresh_doc
                status = str(doc.get("status") or status)
            else:
                status = "closed"
                doc = dict(doc)
                doc["status"] = "closed"
                doc["code"] = "window_closed"
                doc["error"] = WINDOW_CLOSED_TEXT

    return {
        "ok": True,
        "session_id": sid,
        "platform": doc.get("platform"),
        "status": status,
        "progress_pct": doc.get("progress_pct"),
        "detail": doc.get("detail"),
        "browser_kind": doc.get("browser_kind"),
        "browser_label": doc.get("browser_label"),
        "visible_window": True,
        "visible_window_reason": doc.get("visible_window_reason") or VISIBLE_SIGNIN_REASON,
        "channels": doc.get("channels") or [],
        "account": doc.get("account"),
        "handle_seen": doc.get("handle_seen"),
        "expected_handle": doc.get("expected_handle"),
        "reconnected": bool(doc.get("reconnected", False)),
        "error": doc.get("error"),
        "code": doc.get("code"),
    }


def verb_account_signin_pick(
    cfg: Config,
    *,
    session_id: str,
    channel_id: str,
    handle: str | None = None,
) -> dict[str, Any]:
    """Finalize a multi-channel YouTube sign-in session with the user's chosen channel (OB2, OB5)."""
    sid = str(session_id or "").strip()
    if not _SESSION_ID_RE.fullmatch(sid):
        return {"ok": False, "code": "invalid_session", "error": "Invalid session id."}
    cid = str(channel_id or "").strip()
    if not _CHANNEL_ID_RE.fullmatch(cid):
        return {"ok": False, "code": "invalid_channel_id", "error": "YouTube channel id must look like UC followed by 22 characters."}

    sfile = _session_file(cfg.home, sid)
    doc = _read_session(sfile)
    if doc is None:
        return {"ok": False, "code": "not_found", "error": f"No sign-in session {sid!r}."}
    if doc.get("platform") != "youtube":
        return {"ok": False, "code": "invalid_platform", "error": "Channel selection is only for YouTube sign-in sessions."}
    if doc.get("status") != "pick_channel":
        return {
            "ok": False,
            "code": "invalid_state",
            "error": f"Session {sid!r} is not waiting for a channel choice (state: {doc.get('status')}).",
        }

    channels = doc.get("channels") or []
    chosen = next((c for c in channels if isinstance(c, dict) and c.get("channel_id") == cid), None)
    if chosen is None:
        return {"ok": False, "code": "channel_not_in_session", "error": f"Channel {cid!r} was not listed in this sign-in session."}

    chosen_handle = _clean_handle(handle or chosen.get("handle") or chosen.get("title") or cid)
    profile_dir = Path(str(doc.get("profile_dir") or _staging_profile_dir(cfg.home, sid)))
    existing_id = doc.get("existing_account_id") or None

    try:
        final_status, final_payload = _finalize_account(
            cfg,
            platform="youtube",
            handle=chosen_handle,
            profile_dir=profile_dir,
            channel_id=cid,
            platform_user_id=cid,
            existing_account_id=existing_id,
            replace_account_id=doc.get("replace_account_id") or None,
        )
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "code": "write_failed", "error": f"Could not save selected YouTube channel: {e}"}

    doc.update(
        status=final_status,
        detail="Connected." if final_status == "connected" else final_payload.get("error"),
        **final_payload,
    )
    _write_session(sfile, doc)

    if final_status != "connected":
        return {
            "ok": False,
            "code": final_payload.get("code") or final_status,
            "error": final_payload.get("error") or "Selected channel did not match this account.",
            "account": final_payload.get("account"),
            "handle_seen": final_payload.get("handle_seen"),
        }

    return {
        "ok": True,
        "account": final_payload.get("account"),
        "reconnected": bool(final_payload.get("reconnected", False)),
    }


def signin_worker_entry(home: Path, session_id: str) -> int:
    if os.name == "nt":
        try:
            winprocess.contain_current_process()
        except OSError:
            sfile = _session_file(home, session_id)
            doc = _read_session(sfile)
            if doc and not _cancel_requested(sfile):
                doc.update(status="error", code="signin_failed", error="Could not start the sign-in worker.")
                _write_session(sfile, doc)
            return 1
    return run_signin_worker(home, session_id)


def _windows_signin_tree(cfg: Config, sid: str, snap: winprocess.Snapshot) -> tuple[list[int], list[winprocess.Process]]:
    from .appbridge import _paths_equal

    workers = []
    processes = snap.processes
    for process in processes.values():
        args = winprocess.argv(process.command)
        if (len(args) == 8 and args[1:5] == ["-m", "autoclip.appbridge", "_signin_worker", "--home"]
                and args[6:] == ["--session", sid] and _paths_equal(args[5], cfg.home)):
            workers.append(process.pid)
    worker_ids = set(workers)
    tree = [p for p in processes.values() if any(a.pid in worker_ids for a in snap.lineage(p))]
    return workers, tree


def _cancel_windows_worker(cfg: Config, sid: str, snap: winprocess.Snapshot) -> bool:
    workers, tree = _windows_signin_tree(cfg, sid, snap)
    _wait_until(lambda: not any(post_browser._pid_alive(pid) for pid in workers), CANCEL_GRACE_S)
    current = winprocess.snapshot()
    if current is None:
        return False
    _, current_tree = _windows_signin_tree(cfg, sid, current)
    remaining = {p for p in tree + current_tree if current.processes.get(p.pid) == p}
    for process in sorted(remaining, key=lambda p: p.created):
        if not any(p in remaining for p in list(current.lineage(process))[1:]):
            with winprocess.same_process(process) as verified:
                if verified:
                    remote.kill_tree(process.pid)
    if not remaining:
        return True
    if _wait_until(lambda: not any(post_browser._pid_alive(p.pid) for p in remaining), CANCEL_STOP_S):
        return True
    # An old worker may have exited before taskkill reached it, leaving a child.
    current = winprocess.snapshot()
    if current is None:
        return False
    for process in remaining:
        if current.processes.get(process.pid) == process:
            with winprocess.same_process(process) as verified:
                if verified:
                    remote.kill_tree(process.pid)
    return _wait_until(lambda: not any(post_browser._pid_alive(p.pid) for p in remaining), CANCEL_STOP_S)


def _cancel_unix_worker(cfg: Config, sid: str) -> bool:
    expected = f" -m autoclip.appbridge _signin_worker --home {cfg.home.resolve()} --session {sid}"
    workers = [pid for pid, cmd in remote.list_processes() if cmd.endswith(expected)]
    for pid in workers:
        if _wait_until(lambda: not post_browser._pid_alive(pid), CANCEL_GRACE_S):
            continue
        if not any(other == pid and cmd.endswith(expected) for other, cmd in remote.list_processes()):
            continue
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if not _wait_until(lambda: not post_browser._pid_alive(pid), CANCEL_STOP_S):
            return False
    return True


def verb_account_signin_cancel(cfg: Config, *, session_id: str) -> dict[str, Any]:
    """Cancel the sign-in and confirm its processes have stopped before cleaning up."""
    from .appbridge import _atomic_write

    sid = str(session_id or "").strip()
    if not _SESSION_ID_RE.fullmatch(sid):
        return {"ok": False, "code": "invalid_session", "error": "Invalid session id."}
    sfile = _session_file(cfg.home, sid)
    doc = _read_session(sfile)
    if doc is None:
        return {"ok": True, "cancelled": True}
    if doc.get("status") in {"connected", "wrong_account", "closed", "timeout", "error"}:
        return {"ok": True, "cancelled": False}

    failure = {"ok": False, "code": "cancel_failed", "error": "Could not stop sign-in. Try again."}
    try:
        before = winprocess.snapshot() if os.name == "nt" else None
        _atomic_write(_cancel_file(sfile), "")
        doc.update(status="cancelled", detail="Cancelled.")
        _write_session(sfile, doc)
        if os.name == "nt":
            stopped = before is not None and _cancel_windows_worker(cfg, sid, before)
        else:
            stopped = _cancel_unix_worker(cfg, sid)
        if not stopped:
            return failure

        if not doc.get("existing_account_id"):
            pdir = _staging_profile_dir(cfg.home, sid)
            if not _wait_until(lambda: not post_browser.chrome_holds_profile(pdir), CANCEL_STOP_S):
                return failure
            _cleanup_staging(pdir)
        doc = _read_session(sfile) or doc
        doc.update(status="cancelled", detail="Cancelled.")
        _write_session(sfile, doc)
    except OSError:
        return failure
    return {"ok": True, "cancelled": True}


# ---- `autoclip app next` read-only agent planner (OB7) --------------------------------------------------------


def verb_next(
    cfg: Config,
    *,
    now: datetime | None = None,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> dict[str, Any]:
    """Strictly read-only planner: prints the exact next action and CLI commands from empty home to running bot."""
    from . import appbridge

    st = appbridge.verb_status(cfg, now=now, procs=procs)
    if not st.get("ok"):
        return st
    br = verb_browser_status()
    accounts: list[dict[str, Any]] = list(st.get("accounts") or [])
    bot_info: dict[str, Any] = dict(st.get("bot") or {})
    llm = st.get("llm")
    bot_running = bot_info.get("running")
    paused = bool(cfg.paused)

    connected = [a for a in accounts if a.get("state") == "connected"]
    posting_on = [a for a in connected if a.get("posting")]
    needing_attention = [
        {"id": a["id"], "platform": a["platform"], "handle": a["handle"], "state": a["state"], "why": a.get("state_why")}
        for a in accounts
        if a.get("state") in ("not_connected", "sign_in_again", "wrong_account", "blocked", "paused")
    ]

    # Inspect any active/pending sign-in sessions strictly read-only.
    pending_sessions: list[dict[str, Any]] = []
    pick_session: dict[str, Any] | None = None
    waiting_session: dict[str, Any] | None = None
    for s in _list_sessions_readonly(cfg.home):
        s_state = str(s.get("status") or "")
        pid = s.get("worker_pid")
        if s_state == "pick_channel":
            if pick_session is None:
                pick_session = s
            pending_sessions.append({"session_id": s.get("session_id"), "platform": s.get("platform"), "status": s_state})
        elif s_state in ("downloading_browser", "opening", "waiting"):
            if isinstance(pid, int) and pid > 0 and post_browser._pid_alive(pid):
                if waiting_session is None:
                    waiting_session = s
                pending_sessions.append({"session_id": s.get("session_id"), "platform": s.get("platform"), "status": s_state})

    home_str = str(cfg.home.expanduser())

    def _steps(current_stage: str) -> list[dict[str, Any]]:
        order = [
            ("no_browser", "Ensure a browser is installed", "autoclip app browser-install", False, bool(br["ready"])),
            ("choose_llm", "Pick who runs the AI", "autoclip app set-llm --engine claude", False, llm is not None),
            ("connect_account", "Connect at least one account (human signs in)", "autoclip app account-signin-start --platform youtube", True, len(connected) > 0),
            ("enable_posting", "Confirm once and turn posting on for an account", "autoclip app account-set --id <account_id> --posting true", True, len(posting_on) > 0),
            ("start_bot", "Start the bot loop", "autoclip app bot-start", False, bot_running is True),
        ]
        rows: list[dict[str, Any]] = []
        for key, label, cmd, human, done in order:
            status_word = "done" if done else ("next" if key == current_stage else "todo")
            rows.append({"stage": key, "label": label, "cmd": cmd, "human_required": human, "status": status_word})
        return rows

    stage = "running"
    ready = False
    human_required = False
    why_human: str | None = None
    summary = ""
    commands: list[dict[str, Any]] = []

    if not br["ready"]:
        stage = "no_browser"
        summary = "No supported browser (Chrome, Edge on Windows, or Playwright Chromium) is installed yet. Install Chromium once."
        commands = [
            {"cmd": "autoclip app browser-install", "description": "Download Playwright Chromium once (requires internet).", "human_required": False},
            {"cmd": "autoclip app browser-status", "description": "Verify browser readiness after install.", "human_required": False},
        ]
    elif pick_session is not None:
        stage = "pick_channel"
        sid = str(pick_session.get("session_id") or "")
        ch_list = pick_session.get("channels") or []
        first_cid = ch_list[0]["channel_id"] if ch_list and isinstance(ch_list[0], dict) else "UC..."
        summary = f"YouTube sign-in found {len(ch_list)} channels. Pick which channel to connect."
        commands = [
            {
                "cmd": f"autoclip app account-signin-pick --session {sid} --channel-id {first_cid}",
                "description": "Save the chosen YouTube channel (replace channel-id with the desired channel).",
                "human_required": False,
                "channels": ch_list,
            },
        ]
    elif waiting_session is not None:
        stage = "finish_signin"
        human_required = True
        why_human = VISIBLE_SIGNIN_REASON
        sid = str(waiting_session.get("session_id") or "")
        plat = str(waiting_session.get("platform") or "")
        summary = f"A {plat} sign-in browser window is open. Ask the human to finish signing in there, then poll status."
        commands = [
            {"cmd": f"autoclip app account-signin-status --session {sid}", "description": "Poll until status is connected, pick_channel, wrong_account, or closed.", "human_required": False},
            {"cmd": f"autoclip app account-signin-cancel --session {sid}", "description": "Cancel if the human wants to stop signing in.", "human_required": False},
        ]
    elif llm is None:
        stage = "choose_llm"
        summary = "Choose which AI engine the bot uses (publik, claude, gemini, or ollama)."
        commands = [
            {"cmd": "autoclip app set-llm --engine claude", "description": "Use local Claude Code (or pass publik, gemini, or ollama).", "human_required": False},
        ]
    elif len(accounts) == 0:
        stage = "connect_account"
        human_required = True
        why_human = VISIBLE_SIGNIN_REASON
        summary = "No accounts are connected yet. Start browser sign-in for YouTube, Instagram, or TikTok and have the human sign in."
        commands = [
            {"cmd": "autoclip app account-signin-start --platform youtube", "description": "Open a real browser window for YouTube sign-in (or instagram / tiktok).", "human_required": True},
            {"cmd": "autoclip app account-signin-status --session <session_id>", "description": "Poll until the handle is read and saved automatically (posting starts off).", "human_required": False},
        ]
    elif len(connected) == 0:
        stage = "fix_account"
        first = accounts[0]
        aid = first["id"]
        plat = first["platform"]
        astate = first["state"]
        if astate == "paused":
            summary = f"Account @{first['handle']} ({plat}) is paused. Resume it to connect."
            commands = [
                {"cmd": f"autoclip app account-set --id {aid} --active true", "description": "Resume this account.", "human_required": False},
            ]
        elif astate == "not_connected":
            human_required = True
            why_human = VISIBLE_SIGNIN_REASON
            summary = f"Account @{first['handle']} ({plat}) has not been verified yet. Run a headless check first, or open sign-in."
            commands = [
                {"cmd": f"autoclip app account-check --id {aid}", "description": "Verify saved browser session headlessly.", "human_required": False},
                {"cmd": f"autoclip app account-signin-start --platform {plat} --id {aid}", "description": "If check fails, open a visible window so the human can sign in.", "human_required": True},
            ]
        else:
            human_required = True
            why_human = VISIBLE_SIGNIN_REASON
            summary = f"Account @{first['handle']} ({plat}) is {astate}. Have the human sign in again."
            commands = [
                {"cmd": f"autoclip app account-signin-start --platform {plat} --id {aid}", "description": "Open browser sign-in for this account.", "human_required": True},
                {"cmd": "autoclip app account-signin-status --session <session_id>", "description": "Poll until status is connected.", "human_required": False},
            ]
    elif len(posting_on) == 0:
        stage = "enable_posting"
        human_required = True
        why_human = "Nothing posts automatically until the human confirms once and turns posting on for an account (OB5)."
        first_c = connected[0]
        summary = f"Account @{first_c['handle']} ({first_c['platform']}) is connected with posting off. Confirm once with the human before enabling posting."
        commands = [
            {"cmd": f"autoclip app account-set --id {first_c['id']} --posting true", "description": "Turn posting on after the human confirms.", "human_required": True},
            {"cmd": "autoclip app bot-start", "description": "Or start the bot now with posting still off (scout and clip only).", "human_required": False},
        ]
    elif paused:
        stage = "unpause_home"
        summary = f"A PAUSE file exists in {home_str}. Remove it when ready to resume bot actions."
        commands = [
            {"cmd": f"rm -f \"{Path(home_str) / 'PAUSE'}\"", "description": "Remove the PAUSE file to resume.", "human_required": False},
        ]
    elif bot_running is not True:
        stage = "start_bot"
        summary = f"{len(connected)} connected account(s) ({len(posting_on)} with posting on). Start the bot."
        commands = [
            {"cmd": "autoclip app bot-start", "description": "Start the local bot loop.", "human_required": False},
            {"cmd": "autoclip app status", "description": "Confirm bot.running is true.", "human_required": False},
        ]
    else:
        stage = "running"
        ready = True
        summary = f"Bot is running (pid {bot_info.get('pid')}) with {len(connected)} connected account(s) and {len(posting_on)} posting."
        commands = [
            {"cmd": "autoclip app status", "description": "Inspect live accounts, clips, and bot state.", "human_required": False},
            {"cmd": "autoclip app bot-stop", "description": "Stop the local bot when needed.", "human_required": False},
        ]

    from . import connect_setup

    setup = connect_setup.status(cfg)
    return {
        "ok": True,
        "home": home_str,
        "connection_setup": {
            **setup,
            "start": "autoclip app connect-run-start",
            "progress": "autoclip app connect-run-status",
            "stop": "autoclip app connect-run-stop",
        },
        "ready": ready,
        "stage": stage,
        "human_required": human_required,
        "why_human": why_human,
        "summary": summary,
        "commands": commands,
        "visible_window_note": VISIBLE_POSTING_NOTE,
        "state": {
            "browser_ready": bool(br["ready"]),
            "browser_kind": br["kind"],
            "llm": llm,
            "accounts_total": len(accounts),
            "accounts_connected": len(connected),
            "accounts_posting_on": len(posting_on),
            "accounts_needing_attention": needing_attention,
            "pending_sessions": pending_sessions,
            "bot_running": bot_running,
            "bot_pid": bot_info.get("pid"),
            "paused": paused,
        },
        "all_steps": _steps(stage),
    }
