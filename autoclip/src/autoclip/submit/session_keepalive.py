"""Zero-spend deterministic marketplace session keepalive & exponential needs_login backoff.

Pure deterministic Python — ZERO LLM, AI, or agent imports or calls.
Always uses the locked real persistent Chrome profile (never a discarded temp clone) so
single-use rotating refresh tokens (such as Clipster's) persist cleanly back to disk.
Cross-platform (Windows + macOS).
"""

from __future__ import annotations

import inspect
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .. import connections, db
from ..config import iso, log_event
from ..post import browser as browser_mod

VALID_STATUSES = frozenset(
    {
        "fresh",
        "refreshed",
        "oauth_reauthed",
        "needs_human_auth",
        "skipped",
        "error",
    }
)

NEEDS_LOGIN_BACKOFF_MINUTES: tuple[int, ...] = (15, 30, 60, 120)

DEFAULT_HYDRATE_TIMEOUT_MS = 8000
DEFAULT_POLL_INTERVAL_MS = 400
DEFAULT_LOCK_TIMEOUT_S = 5.0
NAV_TIMEOUT_MS = 20_000


@dataclass
class KeepaliveResult:
    ok: bool
    marketplace: str
    status: str
    auth: object | None = None
    reason: str = ""


MARKETPLACE_KEEPALIVE: dict[str, dict[str, Any]] = {
    "clipster": {
        "interval_s": 40 * 60,
        "url": "https://www.clipster.com/discover",
        "host_suffix": "clipster.com",
        "cookie_names": ("session_token", "__Secure-next-auth.session-token", "access_token"),
        "sign_in_selector": "button#header-sign-in-button",
        "google_button_selector": 'button[aria-label*="Google"], button:has-text("Continue with Google")',
        "logged_in_selector": "button#profile-menu-button",
        "logged_in_selectors": (
            "button#profile-menu-button",
            'a[href="/activity/campaigns"]',
            'a[href="/earnings"]',
        ),
        "logged_out_selectors": (
            "button#header-sign-in-button",
            'a[href="/login"]',
            'a[href*="client.clipster.com/login"]',
            'a[href^="/login"]',
        ),
    },
    "contentrewards": {
        "interval_s": 180 * 60,
        "url": "https://contentrewards.com/c/settings",
        "host_suffix": "contentrewards.com",
        "cookie_names": (
            "session_token",
            "__Secure-next-auth.session-token",
            "next-auth.session-token",
            "access_token",
        ),
        "sign_in_selector": 'a[href^="/login"]',
        "google_button_selector": 'button[aria-label*="Google"], button:has-text("Continue with Google")',
        "logged_in_selector": "",
        "logged_in_selectors": (),
        "logged_out_selectors": (
            'a[href^="/login"]',
            'a[href="/login"]',
        ),
    },
    "vyro": {
        "interval_s": 180 * 60,
        "url": "https://app.vyro.com/",
        "host_suffix": "vyro.com",
        "cookie_names": ("vyro_sid", "connect.sid", "session_token", "access_token"),
        "sign_in_selector": 'a[href="/login"], a[href^="/login"], button:has-text("Log in"), button:has-text("Sign in")',
        "google_button_selector": 'button[aria-label*="Google"], button:has-text("Continue with Google")',
        "logged_in_selector": 'a[href="/campaigns/add-clips"]',
        "logged_in_selectors": (
            'a[href="/campaigns/add-clips"]',
            'a[href="/earnings"]',
        ),
        "logged_out_selectors": (
            'a[href="/login"]',
            'a[href^="/login"]',
        ),
    },
}

_LOGIN_PATH_RE = re.compile(r"/(log-?in|sign-?in|sign_in)(/|$)", re.I)
_HUMAN_AUTH_URL_RE = re.compile(
    r"(challenge|checkpoint|captcha|2fa|two[-_]?factor|otp|totp|mfa|recovery|verify[-_]?identity"
    r"|accounts\.google\.com/.*/(pwd|challenge|identifier|signin/v2/challenge))",
    re.I,
)

_PASSWORD_SELECTORS: tuple[str, ...] = (
    'input[type="password"]',
    'input[name="Passwd"]',
    'input[name="password"]',
)
_OTP_SELECTORS: tuple[str, ...] = (
    'input[autocomplete="one-time-code"]',
    'input[name*="totp" i]',
    'input[name*="otp" i]',
    'input[name="totpPin"]',
    'input[id*="totp" i]',
)
_CAPTCHA_SELECTORS: tuple[str, ...] = (
    'iframe[src*="recaptcha" i]',
    'iframe[src*="hcaptcha" i]',
    'iframe[src*="turnstile" i]',
    'iframe[src*="challenges.cloudflare" i]',
    '[id*="captcha" i]',
    ".g-recaptcha",
    ".h-captcha",
)
_GOOGLE_ACCOUNT_CHOOSER_SELECTORS: tuple[str, ...] = (
    'div[data-identifier]',
    'li[data-identifier]',
    '[data-email]',
    'div[role="link"][data-authuser]',
    'button[data-email]',
)
_GOOGLE_CONSENT_SELECTORS: tuple[str, ...] = (
    'button:has-text("Continue")',
    'button:has-text("Allow")',
    "#submit_approve_access",
    'button:has-text("Confirm")',
)

_STORAGE_TOKEN_JS = """() => {
  const out = {};
  const keyRe = /(session_token|access_token|accessToken|sessionToken|auth_token|authToken|id_token|idToken|jwt|token)/i;
  for (const store of [window.localStorage, window.sessionStorage]) {
    if (!store) continue;
    try {
      for (let i = 0; i < store.length; i++) {
        const k = store.key(i);
        if (!k || !keyRe.test(k)) continue;
        const v = String(store.getItem(k) || "").trim();
        if (v && v.length >= 16 && v.length <= 4096) {
          out[k] = v;
        }
      }
    } catch (e) {}
  }
  return out;
}"""


def _norm_marketplace(marketplace: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (marketplace or "").lower())


def _utc_now(now: datetime | None = None) -> datetime:
    dt = now or datetime.now(timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _profile_has_data(pdir: Path) -> bool:
    if not pdir.is_dir():
        return False
    return any(
        (pdir / rel).exists()
        for rel in ("Default", "Local State", "Cookies", "Network")
    )


class _LockCfg:
    """Thin wrapper overriding `profile_lock_timeout_s` without mutating `cfg`."""

    def __init__(self, cfg: Any, timeout_s: float) -> None:
        self._cfg = cfg
        self.profile_lock_timeout_s = float(timeout_s)

    def __getattr__(self, name: str) -> Any:
        if self._cfg is None:
            raise AttributeError(name)
        return getattr(self._cfg, name)


def _open_with_seam(opener: Callable[..., Any], pdir: Path, headless: bool, cfg: Any) -> Any:
    want: dict[str, Any] = {"headless": headless, "cfg": cfg}
    try:
        params = inspect.signature(opener).parameters
        if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            want = {k: v for k, v in want.items() if k in params}
    except (TypeError, ValueError):
        pass
    return opener(pdir, **want)


def _selector_visible_or_present(page: Any, selector: str) -> bool:
    if not selector:
        return False
    locator_fn = getattr(page, "locator", None)
    if locator_fn is None:
        return False
    try:
        loc = locator_fn(selector)
        cnt = int(loc.count() or 0)
        if cnt <= 0:
            return False
        first = getattr(loc, "first", loc)
        is_vis = getattr(first, "is_visible", None)
        if callable(is_vis):
            try:
                return bool(is_vis())
            except Exception:
                return True
        return True
    except Exception:
        return False


def _any_selector_present(page: Any, selectors: tuple[str, ...]) -> bool:
    for sel in selectors:
        if _selector_visible_or_present(page, sel):
            return True
    return False


def _click_first(page: Any, selectors: tuple[str, ...], *, timeout_ms: int = 5000) -> bool:
    locator_fn = getattr(page, "locator", None)
    if locator_fn is None:
        return False
    for sel in selectors:
        if not sel:
            continue
        try:
            loc = locator_fn(sel)
            cnt = int(loc.count() or 0)
            if cnt <= 0:
                continue
            target = getattr(loc, "first", loc)
            is_vis = getattr(target, "is_visible", None)
            if callable(is_vis):
                try:
                    if not is_vis():
                        continue
                except Exception:
                    pass
            try:
                target.click(timeout=timeout_ms)
            except TypeError:
                target.click()
            return True
        except Exception:
            continue
    return False


def _detect_human_auth_wall(page: Any) -> str | None:
    """Return a non-empty reason if password, 2FA/OTP, challenge URL, or CAPTCHA is present."""
    raw_url = str(getattr(page, "url", "") or "")
    if raw_url and _HUMAN_AUTH_URL_RE.search(raw_url):
        return f"challenge_url:{raw_url[:120]}"

    if _any_selector_present(page, _PASSWORD_SELECTORS):
        return "password_prompt"
    if _any_selector_present(page, _OTP_SELECTORS):
        return "otp_or_2fa_prompt"
    if _any_selector_present(page, _CAPTCHA_SELECTORS):
        return "captcha_detected"

    try:
        block = browser_mod.detect_block(page)
        if block is not None and block.kind in ("captcha", "challenge", "action_block"):
            return f"browser_block:{block.kind}"
    except Exception:
        pass
    return None


def _is_login_url(page: Any, marketplace: str) -> bool:
    raw_url = str(getattr(page, "url", "") or "")
    if not raw_url:
        return False
    try:
        parsed = urlparse(raw_url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
    except Exception:
        return False
    if _LOGIN_PATH_RE.search(path):
        return True
    if marketplace == "clipster" and "client.clipster.com" in host and "login" in path.lower():
        return True
    return False


def _extract_cookies_only(context: Any, host_suffix: str, cookie_names: tuple[str, ...]) -> dict[str, str]:
    found: dict[str, str] = {}
    cookies_fn = getattr(context, "cookies", None)
    if not callable(cookies_fn):
        return found
    try:
        items = cookies_fn() or []
    except Exception:
        return found
    now_ts = time.time()
    for c in items:
        if not isinstance(c, dict):
            continue
        domain = str(c.get("domain") or "").lower()
        name = str(c.get("name") or "")
        value = str(c.get("value") or "").strip()
        expires = c.get("expires")
        if isinstance(expires, (int, float)) and expires > 0 and expires < now_ts:
            continue
        if host_suffix in domain and name in cookie_names and value:
            found[name] = value
    return found


def _extract_from_context(
    context: Any,
    page: Any,
    *,
    host_suffix: str,
    cookie_names: tuple[str, ...],
    captured_bearer: dict[str, str] | None = None,
) -> dict[str, str]:
    """Extract auth cookies, intercepted Bearer tokens, and storage tokens from a live context/page."""
    found = _extract_cookies_only(context, host_suffix, cookie_names)
    if captured_bearer:
        tok = str(captured_bearer.get("bearer_token") or "").strip()
        if tok:
            found["bearer_token"] = tok

    eval_fn = getattr(page, "evaluate", None)
    if callable(eval_fn) and not found.get("bearer_token"):
        try:
            storage_tokens = eval_fn(_STORAGE_TOKEN_JS)
            if isinstance(storage_tokens, dict):
                for k, v in storage_tokens.items():
                    sv = str(v or "").strip()
                    if not sv:
                        continue
                    if k in cookie_names and k not in found:
                        found[k] = sv
                    elif "bearer_token" not in found:
                        found["bearer_token"] = sv
        except Exception:
            pass
    return found


def _page_logged_out(page: Any, marketplace: str, spec: dict[str, Any]) -> bool:
    if _is_login_url(page, marketplace):
        return True
    out_sels = tuple(spec.get("logged_out_selectors") or ())
    if marketplace == "contentrewards":
        # Match contentrewards.py: logged out if a[href^="/login"] is present.
        if _any_selector_present(page, out_sels):
            return True
        return False
    if _any_selector_present(page, out_sels):
        return True
    return False


def _page_has_logged_in_marker(page: Any, marketplace: str, spec: dict[str, Any]) -> bool:
    if _is_login_url(page, marketplace):
        return False
    if marketplace == "contentrewards":
        if _page_logged_out(page, marketplace, spec):
            return False
        raw_url = str(getattr(page, "url", "") or "").lower()
        return "contentrewards.com" in raw_url or not raw_url
    in_sels = tuple(spec.get("logged_in_selectors") or ())
    if not in_sels and spec.get("logged_in_selector"):
        in_sels = (str(spec["logged_in_selector"]),)
    if in_sels and _any_selector_present(page, in_sels):
        return True
    return False


def _wait_step(page: Any, ms: int, sleep_fn: Callable[[float], None] | None) -> None:
    if ms <= 0:
        return
    if sleep_fn is not None:
        sleep_fn(ms / 1000.0)
        return
    wft = getattr(page, "wait_for_timeout", None)
    if callable(wft):
        try:
            wft(ms)
            return
        except Exception:
            pass
    time.sleep(ms / 1000.0)


def _poll_hydration(
    context: Any,
    page: Any,
    marketplace: str,
    spec: dict[str, Any],
    *,
    host_suffix: str,
    cookie_names: tuple[str, ...],
    captured_bearer: dict[str, str],
    initial_cookies: dict[str, str],
    hydrate_timeout_ms: int,
    poll_interval_ms: int,
    sleep_fn: Callable[[float], None] | None,
) -> tuple[str, dict[str, str], str]:
    """Poll up to `hydrate_timeout_ms` for SPA hydration and auth cookies/tokens.

    Returns `(outcome, auth_dict, reason)` where `outcome` is one of:
    `"fresh"`, `"refreshed"`, `"needs_human_auth"`, `"logged_out"`.
    """
    deadline = time.monotonic() + max(0.0, hydrate_timeout_ms / 1000.0)
    max_polls = max(1, (max(0, hydrate_timeout_ms) // max(1, poll_interval_ms)) + 1)
    polls = 0
    last_auth: dict[str, str] = {}

    while True:
        polls += 1
        wall = _detect_human_auth_wall(page)
        if wall:
            return "needs_human_auth", {}, wall

        auth = _extract_from_context(
            context,
            page,
            host_suffix=host_suffix,
            cookie_names=cookie_names,
            captured_bearer=captured_bearer,
        )
        if auth:
            last_auth = auth

        if marketplace == "contentrewards":
            if auth and not _page_logged_out(page, marketplace, spec):
                st = "refreshed" if (auth != initial_cookies or polls > 1) else "fresh"
                return st, auth, "session_hydrated"
            if _page_has_logged_in_marker(page, marketplace, spec) and not _page_logged_out(page, marketplace, spec):
                return ("fresh" if polls == 1 else "refreshed"), auth, "session_active"
        else:
            if auth and not _is_login_url(page, marketplace):
                st = "refreshed" if (auth != initial_cookies or polls > 1) else "fresh"
                return st, auth, "session_hydrated"

        now_m = time.monotonic()
        if now_m >= deadline or polls >= max_polls:
            break
        step_ms = min(poll_interval_ms, max(10, int((deadline - now_m) * 1000)))
        _wait_step(page, step_ms, sleep_fn)

    # Final check: if a logged-in DOM marker is present and not logged out (e.g. session without exposed token)
    if _page_has_logged_in_marker(page, marketplace, spec) and not _page_logged_out(page, marketplace, spec):
        return ("fresh" if polls == 1 else "refreshed"), last_auth, "logged_in_marker"

    return "logged_out", last_auth, "logged_out"


def _active_oauth_page(context: Any, primary_page: Any) -> Any:
    pages = getattr(context, "pages", None)
    if isinstance(pages, (list, tuple)) and len(pages) > 1:
        for p in reversed(pages):
            try:
                if getattr(p, "is_closed", lambda: False)():
                    continue
                u = str(getattr(p, "url", "") or "").lower()
                if "accounts.google.com" in u or "oauth" in u or p is not primary_page:
                    return p
            except Exception:
                continue
    return primary_page


def _attempt_google_oauth_flow(
    context: Any,
    page: Any,
    marketplace: str,
    spec: dict[str, Any],
    *,
    host_suffix: str,
    cookie_names: tuple[str, ...],
    captured_bearer: dict[str, str],
    hydrate_timeout_ms: int,
    poll_interval_ms: int,
    sleep_fn: Callable[[float], None] | None,
) -> KeepaliveResult:
    """Deterministically attempt one-click Google OAuth; hard-stop on password/2FA/OTP/CAPTCHA."""
    wall = _detect_human_auth_wall(page)
    if wall:
        return KeepaliveResult(ok=False, marketplace=marketplace, status="needs_human_auth", reason=wall)

    google_sel = str(spec.get("google_button_selector") or "")
    sign_in_sel = str(spec.get("sign_in_selector") or "")

    # Step 1: If Google button isn't visible yet, click Sign In to open modal/login page.
    if google_sel and not _selector_visible_or_present(page, google_sel):
        if sign_in_sel:
            _click_first(page, (sign_in_sel,))
            _wait_step(page, min(600, max(poll_interval_ms, 200)), sleep_fn)

    wall = _detect_human_auth_wall(page)
    if wall:
        return KeepaliveResult(ok=False, marketplace=marketplace, status="needs_human_auth", reason=wall)

    # Step 2: Click "Continue with Google"
    if not google_sel or not _click_first(page, (google_sel,)):
        return KeepaliveResult(
            ok=False,
            marketplace=marketplace,
            status="needs_human_auth",
            reason="google_oauth_button_not_found",
        )

    _wait_step(page, min(800, max(poll_interval_ms, 250)), sleep_fn)

    # Step 3: Walk through Google account chooser / consent button if shown, aborting immediately on any wall.
    for _ in range(4):
        oauth_page = _active_oauth_page(context, page)
        wall = _detect_human_auth_wall(oauth_page)
        if wall:
            return KeepaliveResult(ok=False, marketplace=marketplace, status="needs_human_auth", reason=wall)
        if oauth_page is not page:
            wall_primary = _detect_human_auth_wall(page)
            if wall_primary:
                return KeepaliveResult(
                    ok=False, marketplace=marketplace, status="needs_human_auth", reason=wall_primary
                )

        cur_url = str(getattr(oauth_page, "url", "") or "").lower()
        if host_suffix in cur_url and not _is_login_url(oauth_page, marketplace):
            break

        clicked = _click_first(oauth_page, _GOOGLE_ACCOUNT_CHOOSER_SELECTORS)
        if not clicked:
            clicked = _click_first(oauth_page, _GOOGLE_CONSENT_SELECTORS)
        if not clicked:
            break
        _wait_step(oauth_page, min(800, max(poll_interval_ms, 250)), sleep_fn)

    # Final wall check before hydration poll
    for p in (_active_oauth_page(context, page), page):
        wall = _detect_human_auth_wall(p)
        if wall:
            return KeepaliveResult(ok=False, marketplace=marketplace, status="needs_human_auth", reason=wall)

    # Navigate back to marketplace target URL if we aren't on the marketplace host yet
    cur_main_url = str(getattr(page, "url", "") or "").lower()
    if host_suffix not in cur_main_url:
        goto = getattr(page, "goto", None)
        if callable(goto):
            try:
                goto(str(spec["url"]), wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            except Exception:
                pass

    outcome, auth, reason = _poll_hydration(
        context,
        page,
        marketplace,
        spec,
        host_suffix=host_suffix,
        cookie_names=cookie_names,
        captured_bearer=captured_bearer,
        initial_cookies={},
        hydrate_timeout_ms=hydrate_timeout_ms,
        poll_interval_ms=poll_interval_ms,
        sleep_fn=sleep_fn,
    )
    if outcome in ("fresh", "refreshed"):
        return KeepaliveResult(
            ok=True,
            marketplace=marketplace,
            status="oauth_reauthed",
            auth=auth or None,
            reason="google_oauth_reauthed",
        )
    return KeepaliveResult(
        ok=False,
        marketplace=marketplace,
        status="needs_human_auth",
        auth=None,
        reason=reason if outcome == "needs_human_auth" else "oauth_did_not_authenticate",
    )


def refresh_marketplace_session(
    marketplace: str,
    profile_dir: Path | str,
    *,
    cfg: Any = None,
    headless: bool = True,
    hydrate_timeout_ms: int = DEFAULT_HYDRATE_TIMEOUT_MS,
    poll_interval_ms: int = DEFAULT_POLL_INTERVAL_MS,
    attempt_google_oauth: bool = True,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    opener: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    host_suffix: str | None = None,
    cookie_names: tuple[str, ...] | None = None,
    probe_url: str | None = None,
) -> KeepaliveResult:
    """Open the locked real persistent profile for `marketplace`, hydrate SPA cookies/tokens, and
    optionally self-heal via one-click Google OAuth. Never uses a discarded temp clone."""
    m = _norm_marketplace(marketplace)
    spec = dict(MARKETPLACE_KEEPALIVE.get(m) or {})
    if not spec and not (host_suffix and cookie_names and probe_url):
        return KeepaliveResult(ok=False, marketplace=m or str(marketplace), status="skipped", reason="unknown_marketplace")

    eff_url = probe_url or str(spec.get("url") or "")
    eff_host = host_suffix or str(spec.get("host_suffix") or "")
    eff_cookies = tuple(cookie_names or spec.get("cookie_names") or ())
    spec["url"] = eff_url
    spec["host_suffix"] = eff_host
    spec["cookie_names"] = eff_cookies

    pdir = Path(profile_dir).expanduser()
    if opener is None and not _profile_has_data(pdir):
        return KeepaliveResult(ok=False, marketplace=m, status="skipped", reason="profile_not_initialized")

    use_opener = opener if opener is not None else browser_mod.open_profile
    ocfg = _LockCfg(cfg, lock_timeout_s) if opener is None else cfg
    captured_bearer: dict[str, str] = {}

    try:
        with _open_with_seam(use_opener, pdir, headless, ocfg) as pair:
            context, page = pair
            initial_cookies = _extract_cookies_only(context, eff_host, eff_cookies)

            on_fn = getattr(page, "on", None)
            if callable(on_fn):
                def _on_req(req: Any) -> None:
                    try:
                        hdrs = getattr(req, "headers", None) or {}
                        auth_hdr = hdrs.get("authorization") or hdrs.get("Authorization") or ""
                        if isinstance(auth_hdr, str) and auth_hdr.lower().startswith("bearer ") and len(auth_hdr) > 12:
                            captured_bearer["bearer_token"] = auth_hdr[7:].strip()
                    except Exception:
                        pass

                try:
                    on_fn("request", _on_req)
                except Exception:
                    pass

            goto = getattr(page, "goto", None)
            if callable(goto) and eff_url:
                try:
                    goto(eff_url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                except Exception:
                    pass

            outcome, auth, reason = _poll_hydration(
                context,
                page,
                m,
                spec,
                host_suffix=eff_host,
                cookie_names=eff_cookies,
                captured_bearer=captured_bearer,
                initial_cookies=initial_cookies,
                hydrate_timeout_ms=hydrate_timeout_ms,
                poll_interval_ms=poll_interval_ms,
                sleep_fn=sleep_fn,
            )

            if outcome in ("fresh", "refreshed"):
                return KeepaliveResult(
                    ok=True,
                    marketplace=m,
                    status=outcome,
                    auth=auth or None,
                    reason=reason,
                )
            if outcome == "needs_human_auth":
                return KeepaliveResult(
                    ok=False,
                    marketplace=m,
                    status="needs_human_auth",
                    auth=None,
                    reason=reason,
                )

            if not attempt_google_oauth:
                return KeepaliveResult(
                    ok=False,
                    marketplace=m,
                    status="needs_human_auth",
                    auth=None,
                    reason="logged_out",
                )

            return _attempt_google_oauth_flow(
                context,
                page,
                m,
                spec,
                host_suffix=eff_host,
                cookie_names=eff_cookies,
                captured_bearer=captured_bearer,
                hydrate_timeout_ms=hydrate_timeout_ms,
                poll_interval_ms=poll_interval_ms,
                sleep_fn=sleep_fn,
            )
    except (browser_mod.ProfileBusy, browser_mod.LockBusy) as exc:
        return KeepaliveResult(
            ok=False,
            marketplace=m,
            status="skipped",
            reason=f"profile_busy:{exc}"[:160],
        )
    except Exception as exc:  # noqa: BLE001
        return KeepaliveResult(
            ok=False,
            marketplace=m,
            status="error",
            reason=f"{type(exc).__name__}: {exc}"[:200],
        )


# ---------------------------------------------------------------------------------------------------
# deterministic kv backoff helpers
# ---------------------------------------------------------------------------------------------------


def needs_login_cooldown_remaining(
    conn: sqlite3.Connection,
    marketplace: str,
    now: datetime | None = None,
) -> float:
    """Return remaining needs_login cooldown seconds for `marketplace`, or `0.0` if none/expired."""
    m = _norm_marketplace(marketplace)
    if not m:
        return 0.0
    raw = db.kv_get(conn, f"submit:needs_login_until:{m}")
    if not raw:
        return 0.0
    try:
        until = datetime.fromisoformat(raw)
    except ValueError:
        return 0.0
    until_utc = until if until.tzinfo else until.replace(tzinfo=timezone.utc)
    now_utc = _utc_now(now)
    rem = (until_utc - now_utc).total_seconds()
    return rem if rem > 0.0 else 0.0


def record_needs_login_backoff(
    conn: sqlite3.Connection,
    marketplace: str,
    now: datetime | None = None,
) -> int:
    """Increment `submit:needs_login_strikes:<m>`, set `submit:needs_login_until:<m>`, return minutes applied."""
    m = _norm_marketplace(marketplace)
    now_utc = _utc_now(now)
    raw_strikes = db.kv_get(conn, f"submit:needs_login_strikes:{m}", "0")
    try:
        prev = max(0, int(raw_strikes or 0))
    except ValueError:
        prev = 0
    strikes = prev + 1
    idx = min(strikes - 1, len(NEEDS_LOGIN_BACKOFF_MINUTES) - 1)
    minutes = int(NEEDS_LOGIN_BACKOFF_MINUTES[idx])
    until = now_utc + timedelta(minutes=minutes)
    db.kv_set(conn, f"submit:needs_login_strikes:{m}", str(strikes))
    db.kv_set(conn, f"submit:needs_login_until:{m}", iso(until))
    return minutes


def clear_needs_login_backoff(conn: sqlite3.Connection, marketplace: str) -> None:
    """Clear both `submit:needs_login_strikes:<m>` and `submit:needs_login_until:<m>`."""
    m = _norm_marketplace(marketplace)
    if not m:
        return
    conn.execute(
        "DELETE FROM kv WHERE key IN (?, ?)",
        (f"submit:needs_login_strikes:{m}", f"submit:needs_login_until:{m}"),
    )
    conn.commit()


# ---------------------------------------------------------------------------------------------------
# proactive periodic keepalive
# ---------------------------------------------------------------------------------------------------


def maybe_keepalive_marketplaces(
    conn: sqlite3.Connection,
    cfg: Any,
    now: datetime | None = None,
    *,
    marketplaces: tuple[str, ...] | None = None,
    headless: bool = True,
    attempt_google_oauth: bool = True,
    refresh_fn: Callable[..., KeepaliveResult] | None = None,
) -> dict[str, KeepaliveResult]:
    """Proactively keep configured marketplace browser sessions fresh on their per-marketplace intervals.

    Skips marketplaces without an initialized profile directory, within their keepalive interval, or
    currently in `needs_login` exponential backoff. Never raises uncaught exceptions into the main loop.
    """
    results: dict[str, KeepaliveResult] = {}
    try:
        if getattr(cfg, "paused", False):
            return results
        now_utc = _utc_now(now)
        targets = marketplaces or tuple(MARKETPLACE_KEEPALIVE.keys())
        runner = refresh_fn or refresh_marketplace_session

        for raw_m in targets:
            m = _norm_marketplace(raw_m)
            spec = MARKETPLACE_KEEPALIVE.get(m)
            if not spec:
                continue
            try:
                pdir = Path(connections.profile_dir_for(cfg, m))
                if not _profile_has_data(pdir):
                    results[m] = KeepaliveResult(
                        ok=False, marketplace=m, status="skipped", reason="no_profile"
                    )
                    continue

                if needs_login_cooldown_remaining(conn, m, now=now_utc) > 0.0:
                    results[m] = KeepaliveResult(
                        ok=False, marketplace=m, status="skipped", reason="needs_login_cooldown"
                    )
                    continue

                last_dt = db.kv_time(conn, f"keepalive:last:{m}")
                interval_s = float(spec["interval_s"])
                if last_dt is not None:
                    last_utc = last_dt if last_dt.tzinfo else last_dt.replace(tzinfo=timezone.utc)
                    elapsed_s = (now_utc - last_utc).total_seconds()
                    if 0.0 <= elapsed_s < interval_s:
                        results[m] = KeepaliveResult(
                            ok=False, marketplace=m, status="skipped", reason="within_interval"
                        )
                        continue

                res = runner(
                    m,
                    pdir,
                    cfg=cfg,
                    headless=headless,
                    attempt_google_oauth=attempt_google_oauth,
                )
                results[m] = res

                if res.status != "skipped":
                    db.kv_set(conn, f"keepalive:last:{m}", iso(now_utc))

                if res.ok:
                    clear_needs_login_backoff(conn, m)
                    try:
                        log_event(
                            cfg,
                            "keepalive",
                            "info",
                            "marketplace session keepalive ok",
                            marketplace=m,
                            status=res.status,
                            reason=res.reason,
                        )
                    except Exception:
                        pass
                elif res.status == "needs_human_auth":
                    backoff_min = record_needs_login_backoff(conn, m, now=now_utc)
                    try:
                        log_event(
                            cfg,
                            "keepalive",
                            "warn",
                            "marketplace session requires human auth",
                            marketplace=m,
                            reason=res.reason,
                            backoff_min=backoff_min,
                        )
                    except Exception:
                        pass
            except Exception as exc:  # noqa: BLE001
                results[m] = KeepaliveResult(
                    ok=False,
                    marketplace=m,
                    status="error",
                    reason=f"{type(exc).__name__}: {exc}"[:200],
                )
    except Exception:  # noqa: BLE001
        return results
    return results
