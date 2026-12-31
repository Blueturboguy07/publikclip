"""TikTok web upload through TikTok Studio (tiktok.com/tiktokstudio/upload).

No TikTok account was used to build or test this module. Every selector below is
SELECTOR-UNVERIFIED on the live site: selectors are derived from TikTok's public
TikTok Studio web upload and Content Disclosure documentation, use ARIA roles
and visible text first with structural fallbacks, and live in the single
ELEMENTS table below so they can be updated in one place when TikTok changes its
markup.

Flow:
  1. Open TikTok Studio upload on the account's persistent Chrome profile.
  2. Stop immediately on any login, warning, captcha, challenge or action block
     (never press past any security check or warning).
  3. Verify the signed-in handle matches the account's stored handle before
     touching the file input; a different or unreadable handle stops with
     WrongTikTokHandleError (failed_safe).
  4. Select the video file and wait until upload processing finishes.
  5. Enter caption, enforce public visibility ("Everyone" / "Public"), and when
     the clip is paid turn on TikTok's own Content Disclosure switch and select
     "Branded content" or "Your brand".
  6. Mark the post unknown immediately before clicking Post (point of no return).
  7. Confirm the post by finding it on https://www.tiktok.com/@<handle> and
     return its https://www.tiktok.com/@<handle>/video/<id> link.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from typing import Any, Callable

from . import browser as B
from . import captions
from .browser import BlockedError, Outcome, ShareUnknown, StepError

HOME_URL = "https://www.tiktok.com/"
LOGIN_URL = "https://www.tiktok.com/login"
UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload"
PROFILE_URL_TEMPLATE = "https://www.tiktok.com/@{handle}"
VIDEO_URL_TEMPLATE = "https://www.tiktok.com/@{handle}/video/{video_id}"

CAPTION_MAX_LEN = 2200

DISCLOSURE_YOUR_BRAND = "your_brand"
DISCLOSURE_BRANDED_CONTENT = "branded_content"
DISCLOSURE_LABELS: dict[str, str] = {
    DISCLOSURE_YOUR_BRAND: "Your brand",
    DISCLOSURE_BRANDED_CONTENT: "Branded content",
}

# Why a warm-up was held back before the Post click: verdicts on the clip, not poster faults (WU3).
REFUSED_COPYRIGHT = "not published, copyright:"
REFUSED_CHECKS = "not published, TikTok's checks are not clean:"
CHECKS_SLOW = "not published, TikTok's checks did not finish:"
REFUSED_NO_CHECK = "not published, TikTok offered no copyright check and the clip is not cleared:"

_HANDLE_RE = re.compile(r"^[a-z0-9._]{1,64}$")
_PROFILE_HREF_RE = re.compile(r"/@([A-Za-z0-9._]{1,64})(?:[/?#]|$)")
_VIDEO_HREF_RE = re.compile(r"/(?:@([A-Za-z0-9._]{1,64})/)?video/(\d{5,30})\b")
_PUBLIC_TEXT_RE = re.compile(r"\b(everyone|public)\b", re.I)


class WrongTikTokHandleError(StepError):
    """Raised when the signed-in TikTok handle is missing or does not match accounts.yaml."""


@dataclass(frozen=True)
class ElementCandidate:
    """One way to locate a page element, evaluated in order inside ELEMENTS."""

    kind: str  # "role" | "label" | "placeholder" | "text" | "css"
    value: str
    name: str | re.Pattern[str] | None = None
    note: str = "SELECTOR-UNVERIFIED"


# Single table of every page element used by the TikTok upload and profile-confirmation flow.
# Role and visible text come first; attribute / CSS fallbacks come last.
ELEMENTS: dict[str, tuple[ElementCandidate, ...]] = {
    "profile_handle": (
        ElementCandidate("role", "link", re.compile(r"^(?:profile|view profile|my profile)$", re.I)),
        ElementCandidate("role", "button", re.compile(r"^(?:account|my account|profile|my profile)$", re.I)),
        ElementCandidate("css", 'a[data-e2e="nav-profile"]'),
        ElementCandidate("css", '[data-e2e="header-profile"], [data-e2e="account-handle"], [data-testid="account-handle"]'),
        ElementCandidate("css", '[aria-label="Account" i] a[href^="/@"], a[aria-label="Profile" i][href^="/@"]'),
    ),
    "login_trigger": (
        ElementCandidate("role", "button", re.compile(r"^log in$|^sign in$", re.I)),
        ElementCandidate("role", "link", re.compile(r"^log in$|^sign in$", re.I)),
        ElementCandidate("css", '[data-e2e="top-login-button"], [data-e2e="login-modal"]'),
    ),
    "file_input": (
        ElementCandidate("css", 'input[type="file"][accept*="video"]'),
        ElementCandidate("css", 'input[type="file"]'),
    ),
    "select_video_btn": (
        ElementCandidate("role", "button", re.compile(r"select videos?|select file|upload video", re.I)),
        ElementCandidate("text", re.compile(r"select videos?|select file to upload", re.I)),
    ),
    "upload_ready": (
        ElementCandidate("role", "textbox", re.compile(r"caption|description", re.I)),
        ElementCandidate("role", "button", re.compile(r"change video|replace|edit video", re.I)),
        ElementCandidate("text", re.compile(r"\buploaded\b", re.I)),
        ElementCandidate("css", '[contenteditable="true"][role="textbox"]'),
    ),
    "caption_box": (
        ElementCandidate("role", "textbox", re.compile(r"caption|description", re.I)),
        ElementCandidate("label", re.compile(r"caption|description", re.I)),
        ElementCandidate("placeholder", re.compile(r"caption|description|share more about your video", re.I)),
        ElementCandidate("css", '[data-e2e="caption-editor"] [contenteditable="true"]'),
        ElementCandidate("css", '.public-DraftEditor-content[contenteditable="true"]'),
        ElementCandidate("css", '[contenteditable="true"][role="textbox"]'),
        ElementCandidate("css", 'textarea[name*="caption" i], textarea[name*="desc" i], textarea'),
    ),
    "visibility_trigger": (
        ElementCandidate("role", "combobox", re.compile(r"who can watch|visibility|privacy|everyone|public|friends|only me", re.I)),
        ElementCandidate("label", re.compile(r"who can watch|visibility|privacy", re.I)),
        ElementCandidate("role", "button", re.compile(r"who can watch|everyone|public|friends|only me", re.I)),
        ElementCandidate("css", '[data-e2e="video_visibility_container"] [role="combobox"]'),
        ElementCandidate("css", 'select[name*="visibility" i], select[name*="privacy" i]'),
        ElementCandidate("css", '[data-e2e="visibility-select"], [data-testid="visibility-select"]'),
    ),
    "visibility_public_option": (
        ElementCandidate("role", "option", re.compile(r"^(everyone|public)\b", re.I)),
        ElementCandidate("role", "menuitem", re.compile(r"^(everyone|public)\b", re.I)),
        ElementCandidate("role", "radio", re.compile(r"^(everyone|public)\b", re.I)),
        ElementCandidate("text", re.compile(r"^(everyone|public)$", re.I)),
    ),
    "show_more_btn": (
        ElementCandidate("role", "button", re.compile(r"show more|see more|more options", re.I)),
        ElementCandidate("text", re.compile(r"^show more$|^see more$", re.I)),
    ),
    "disclosure_switch": (
        ElementCandidate("role", "switch", re.compile(r"disclose (post|video) content|content disclosure", re.I)),
        ElementCandidate("role", "checkbox", re.compile(r"disclose (post|video) content|content disclosure", re.I)),
        ElementCandidate("label", re.compile(r"disclose (post|video) content|content disclosure", re.I)),
        ElementCandidate("css", '[data-e2e="disclose_content_container"] [role="switch"]'),
        ElementCandidate("css", '[data-e2e="disclosure-switch"], [data-testid="disclosure-switch"]'),
    ),
    "disclosure_your_brand": (
        ElementCandidate("role", "checkbox", re.compile(r"your brand", re.I)),
        ElementCandidate("role", "radio", re.compile(r"your brand", re.I)),
        ElementCandidate("label", re.compile(r"your brand", re.I)),
        ElementCandidate("text", re.compile(r"^your brand\b", re.I)),
    ),
    "disclosure_branded_content": (
        ElementCandidate("role", "checkbox", re.compile(r"branded content", re.I)),
        ElementCandidate("role", "radio", re.compile(r"branded content", re.I)),
        ElementCandidate("label", re.compile(r"branded content", re.I)),
        ElementCandidate("text", re.compile(r"^branded content\b", re.I)),
    ),
    "post_button": (
        ElementCandidate("role", "button", re.compile(r"^post$|^publish$", re.I)),
        ElementCandidate("css", 'button[data-e2e="post_video_button"], button[data-e2e="post-button"]'),
    ),
    "copyright_switch": (
        ElementCandidate("role", "switch", re.compile(r"copyright", re.I)),
        ElementCandidate("role", "checkbox", re.compile(r"copyright", re.I)),
        ElementCandidate("label", re.compile(r"run a copyright check|copyright check", re.I)),
        ElementCandidate("css", '[data-e2e*="copyright" i] input[type="checkbox"], [data-e2e*="copyright" i] [role="switch"]'),
    ),
    "copyright_status": (
        ElementCandidate(
            "text",
            re.compile(
                r"(?:no (?:copyright )?issues? found|no (?:copyright )?issues? detected|"
                r"copyright check (?:passed|complete|failed|unavailable|not available)|"
                r"sound copyright check|copyright (?:issue|claim|strike|violation|infringement|warning|restriction|detected|found)|"
                r"checking (?:(?:your )?(?:video|audio|sound) )?for copyright|audio (?:will be |may be )?muted|"
                r"unable to (?:check|(?:run|complete) (?:the )?copyright check)|only available for videos)",
                re.I,
            ),
        ),
        ElementCandidate("css", '[role="status"][id*="copyright" i], [role="alert"][id*="copyright" i]'),
        ElementCandidate("css", '[data-e2e*="copyright" i]'),
        ElementCandidate("css", '[class*="copyright" i]'),
    ),
    "post_success": (
        ElementCandidate("role", "heading", re.compile(r"your video (has been|is being) uploaded|video published|post published", re.I)),
        ElementCandidate("text", re.compile(r"your video (has been|is being) uploaded|video published|view profile|manage your posts", re.I)),
    ),
    "profile_video_links": (
        ElementCandidate("css", 'a[href*="/video/"]'),
    ),
    "video_caption": (
        ElementCandidate("css", '[data-e2e="browse-video-desc"], [data-e2e="video-desc"]'),
        ElementCandidate("css", 'meta[name="description"]'),
    ),
}


def normalize_handle(raw: str | None) -> str:
    """Return a canonical lowercase TikTok handle without leading @, or '' if invalid/empty."""
    s = (raw or "").strip()
    if not s:
        return ""
    if "://" in s or s.startswith("/@"):
        m = _PROFILE_HREF_RE.search(s)
        if m:
            s = m.group(1)
    s = s.lstrip("@").strip().lower()
    if not _HANDLE_RE.fullmatch(s):
        return ""
    return s


def normalize_disclosure(raw: str | None) -> str:
    """Normalize paid disclosure choice to 'your_brand' or 'branded_content'."""
    key = re.sub(r"[\s-]+", "_", (raw or "").strip().lower())
    if key in ("", "branded_content", "branded", "third_party", "paid_partnership"):
        return DISCLOSURE_BRANDED_CONTENT
    if key in ("your_brand", "own_brand", "self"):
        return DISCLOSURE_YOUR_BRAND
    raise StepError(f"unsupported TikTok disclosure option {raw!r} (use 'your_brand' or 'branded_content')")


def _urls(base_url: str | None) -> tuple[str, str, str]:
    if base_url:
        root = base_url.rstrip("/")
        return f"{root}/tiktokstudio/upload", f"{root}/@{{handle}}", f"{root}/@{{handle}}/video/{{video_id}}"
    return UPLOAD_URL, PROFILE_URL_TEMPLATE, VIDEO_URL_TEMPLATE


def video_url(handle: str, video_id: str, *, base_url: str | None = None) -> str:
    h = normalize_handle(handle)
    _, _, tmpl = _urls(base_url)
    return tmpl.format(handle=h, video_id=str(video_id).strip())


def profile_url(handle: str, *, base_url: str | None = None) -> str:
    h = normalize_handle(handle)
    _, tmpl, _ = _urls(base_url)
    return tmpl.format(handle=h)


# ---------------------------------------------------------------------------------------------------
# locator resolution against the single ELEMENTS table
# ---------------------------------------------------------------------------------------------------


def _candidate_locator(scope: Any, cand: ElementCandidate) -> Any:
    if cand.kind == "role":
        if cand.name is not None:
            return scope.get_by_role(cand.value, name=cand.name)
        return scope.get_by_role(cand.value)
    if cand.kind == "label":
        return scope.get_by_label(cand.value)
    if cand.kind == "placeholder":
        return scope.get_by_placeholder(cand.value)
    if cand.kind == "text":
        return scope.get_by_text(cand.value)
    return scope.locator(cand.value)


def _scopes(page: Any) -> list[Any]:
    """Main page first, then any attached child frames (TikTok's legacy upload page used an iframe)."""
    out: list[Any] = [page]
    try:
        for fr in getattr(page, "frames", ()) or ():
            if fr is not page:
                out.append(fr)
    except Exception:
        pass
    return out


def resolve(page: Any, key: str, *, require_visible: bool = True) -> tuple[Any, Any] | None:
    """Return (scope, locator) for the first matching candidate in ELEMENTS[key], else None."""
    cands = ELEMENTS[key]
    for scope in _scopes(page):
        for cand in cands:
            try:
                loc = _candidate_locator(scope, cand)
                n = loc.count()
            except Exception:
                continue
            if n <= 0:
                continue
            for idx in range(min(n, 6)):
                item = loc.nth(idx)
                if not require_visible:
                    return scope, item
                try:
                    if item.is_visible():
                        return scope, item
                except Exception:
                    continue
    return None


_UPLOAD_PROGRESS = re.compile(r"([\d.]+\s*[KMG]?B)\s*/\s*[\d.]+\s*[KMG]?B", re.I)
UPLOAD_MAX_S = 1500.0


def _upload_progress(page: Any) -> str:
    """The amount already uploaded as the page shows it ("1.73MB/19.64MB"), or "" when it shows none."""
    try:
        m = _UPLOAD_PROGRESS.search(page.locator("body").inner_text(timeout=2_000))
    except Exception:
        return ""
    return m.group(1) if m else ""


def _wait_for_upload(page: Any, *, timeout_s: float, evidence_dir: Path | str | None) -> tuple[Any, Any] | None:
    """Wait for the form. A slow upload that still moves gets more time; one that stands still for
    timeout_s does not, and nothing waits longer than UPLOAD_MAX_S."""
    started = time.monotonic()
    shown = ""
    while True:
        ready = _wait_for_element(
            page, "upload_ready", timeout_s=timeout_s, evidence_dir=evidence_dir, label="after-select"
        )
        if ready is not None:
            return ready
        now = _upload_progress(page)
        if not now or now == shown or time.monotonic() - started + timeout_s > UPLOAD_MAX_S:
            return None
        shown = now


def _wait_for_element(
    page: Any,
    key: str,
    *,
    timeout_s: float,
    evidence_dir: Path | str | None,
    label: str,
    require_visible: bool = True,
) -> tuple[Any, Any] | None:
    deadline = time.monotonic() + timeout_s
    while True:
        B.ensure_clear(page, "tiktok", evidence_dir, label)
        found = resolve(page, key, require_visible=require_visible)
        if found is not None:
            return found
        if time.monotonic() >= deadline:
            return None
        try:
            page.wait_for_timeout(250)
        except Exception:
            time.sleep(0.25)


# ---------------------------------------------------------------------------------------------------
# handle verification
# ---------------------------------------------------------------------------------------------------


def _signed_in_users(html: str) -> list[dict[str, Any]]:
    """The signed-in user objects on the page, strictly from TikTok's own app-context JSON.

    Never reads video/profile author objects or top-level generic `user` keys that could belong to
    another creator. TikTok Studio (the upload page) keeps its copy in `__Creator_Center_Context__`,
    with the JSON HTML-escaped inside the script.
    """
    found: list[dict[str, Any]] = []
    for script_id, path in (
        ("__UNIVERSAL_DATA_FOR_REHYDRATION__", ("__DEFAULT_SCOPE__", "webapp.app-context", "user")),
        ("SIGI_STATE", ("AppContext", "appContext", "user")),
        ("__Creator_Center_Context__", ("commonAppContext", "user")),
    ):
        m = re.search(rf'<script[^>]*id="{script_id}"[^>]*>(.*?)</script>', html, re.S | re.I)
        if not m:
            continue
        raw = m.group(1)
        if script_id == "__Creator_Center_Context__" and "&quot;" in raw:
            raw = unescape(raw)
        try:
            node = json.loads(raw)
        except Exception:
            continue
        for key in path:
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, dict):
            found.append(node)
    return found


def _handles_from_hydration_html(html: str) -> set[str]:
    """Collect every distinct signed-in uniqueId from TikTok's signed-in app-context JSON."""
    seen = (normalize_handle(u.get("uniqueId") or u.get("handle") or u.get("username")) for u in _signed_in_users(html))
    return {h for h in seen if h}


def _user_ids_from_hydration_html(html: str) -> set[str]:
    """Collect distinct signed-in user ids strictly from TikTok's signed-in app-context JSON (AC2)."""
    found: set[str] = set()
    for user in _signed_in_users(html):
        raw = user.get("uid") or user.get("secUid") or user.get("id")
        val = str(raw or "").strip()
        if val and len(val) <= 128 and not any(c.isspace() for c in val):
            found.add(val)
    return found


def read_signed_in_user_id(page: Any) -> str | None:
    """Return a single unambiguous signed-in TikTok user id from the page, or None."""
    try:
        marker = page.evaluate(
            """() => {
                const el = document.querySelector('[data-autoclip-user-id]');
                return el ? (el.getAttribute('data-autoclip-user-id') || '').trim() : '';
            }"""
        )
        val = str(marker or "").strip()
        if val and len(val) <= 128 and not any(c.isspace() for c in val):
            return val
    except Exception:
        pass
    try:
        html = page.content() or ""
    except Exception:
        return None
    ids = _user_ids_from_hydration_html(html)
    return next(iter(ids)) if len(ids) == 1 else None


def _in_own_account_chrome(item: Any) -> bool:
    """True when `item` sits inside header/nav/account-menu chrome (not inside main/article feed)."""
    try:
        return bool(
            item.evaluate(
                """el => {
                    if (el.closest('main, article, [data-e2e="recommend-list-item-container"], [data-e2e="comment-list"]')) {
                        return false;
                    }
                    return Boolean(
                        el.matches('[data-e2e="nav-profile"], [data-e2e="header-profile"], [data-e2e="account-handle"], [data-testid="account-handle"]') ||
                        el.closest('header, nav, [role="navigation"], [role="menu"], [aria-label="Account" i], [data-e2e="nav-profile"], [data-e2e="header-profile"]')
                    );
                }"""
            )
        )
    except Exception:
        return False


def _extract_handle_from_account_item(item: Any, cand: ElementCandidate) -> str:
    for attr in ("data-handle", "href", "aria-label", "title"):
        try:
            val = item.get_attribute(attr) or ""
        except Exception:
            val = ""
        if not val:
            continue
        if attr == "href":
            m = _PROFILE_HREF_RE.search(val)
            if m:
                h = normalize_handle(m.group(1))
                if h:
                    return h
        elif attr == "data-handle":
            h = normalize_handle(val)
            if h:
                return h
        else:
            m = re.search(r"@([A-Za-z0-9._]{1,64})", val)
            if m:
                h = normalize_handle(m.group(1))
                if h:
                    return h
    try:
        txt = (item.inner_text(timeout=1000) or "").strip()
    except Exception:
        txt = ""
    if txt:
        m = re.search(r"@([A-Za-z0-9._]{1,64})", txt)
        if m:
            h = normalize_handle(m.group(1))
            if h:
                return h
        if cand.kind == "css" and "account-handle" in str(cand.value):
            h = normalize_handle(txt)
            if h:
                return h
    return ""


def read_signed_in_handle(page: Any) -> str | None:
    """Return the signed-in TikTok handle on `page` (lowercase, no @), or None if unreadable/ambiguous.

    Reads ONLY from signed-in app-context hydration data or the signed-in user's own account/profile
    navigation chrome, never from links to other creators on the page. If multiple distinct handles
    are seen or ownership cannot be confirmed, returns None so the upload stops safely.
    """
    try:
        html = page.content() or ""
    except Exception:
        html = ""
    # Every own-account source on the page has to agree (TK3), so none of them returns early.
    handles: set[str] = _handles_from_hydration_html(html) if html else set()
    for scope in _scopes(page):
        for cand in ELEMENTS["profile_handle"]:
            try:
                loc = _candidate_locator(scope, cand)
                n = loc.count()
            except Exception:
                continue
            for idx in range(min(n, 6)):
                item = loc.nth(idx)
                if not _in_own_account_chrome(item):
                    continue
                h = _extract_handle_from_account_item(item, cand)
                if h:
                    handles.add(h)
    if len(handles) == 1:
        return next(iter(handles))
    return None


def ensure_handle(page: Any, expected_handle: str | None, evidence_dir: Path | str | None) -> str:
    """Verify the signed-in TikTok account matches `expected_handle` before uploading.

    Stops with BlockedError when a login/captcha/warning screen is present, or
    WrongTikTokHandleError when the handle is missing or belongs to another account.
    """
    B.ensure_clear(page, "tiktok", evidence_dir, "handle-check")
    want = normalize_handle(expected_handle)
    if not want:
        raise WrongTikTokHandleError("wrong tiktok handle: no handle configured for this account")
    actual = read_signed_in_handle(page)
    if not actual:
        if resolve(page, "login_trigger", require_visible=True) is not None:
            B.save_evidence(page, evidence_dir, "blocked-login_required-handle")
            raise BlockedError("login_required", "tiktok shows logged-out state")
        B.save_evidence(page, evidence_dir, "wrong-handle-unreadable")
        raise WrongTikTokHandleError(
            f"wrong tiktok handle: could not determine signed-in TikTok handle (expected @{want})"
        )
    if actual != want:
        B.save_evidence(page, evidence_dir, "wrong-handle-mismatch")
        raise WrongTikTokHandleError(f"wrong tiktok handle: signed in as @{actual}, expected @{want}")
    return actual


# ---------------------------------------------------------------------------------------------------
# form controls: caption, visibility, paid content disclosure
# ---------------------------------------------------------------------------------------------------


def _is_checked(loc: Any) -> bool | None:
    try:
        aria = loc.get_attribute("aria-checked")
        if aria is not None:
            return aria.strip().lower() == "true"
    except Exception:
        pass
    try:
        return bool(loc.is_checked())
    except Exception:
        pass
    try:
        val = loc.get_attribute("data-state")
        if val is not None:
            return val.strip().lower() in ("checked", "on", "true")
    except Exception:
        pass
    return None


def _flip(control: Any) -> None:
    """Click a switch or checkbox. TikTok draws a slider over the real input, which then takes the click in its place."""
    before = _is_checked(control)
    try:
        control.click(timeout=3_000)
    except Exception:
        if _is_checked(control) == before:  # a click that did land must not be undone
            control.locator("xpath=..").click(timeout=7_000)


def _tag_name(loc: Any) -> str:
    try:
        return str(loc.evaluate("el => (el.tagName || '').toLowerCase()"))
    except Exception:
        return ""


def _read_text(loc: Any) -> str:
    try:
        tag = _tag_name(loc)
        if tag in ("input", "textarea"):
            return str(loc.input_value() or "")
        if tag == "select":
            return str(loc.evaluate("el => (el.options[el.selectedIndex] && el.options[el.selectedIndex].text) || el.value || ''"))
        return str(loc.inner_text(timeout=2000) or "")
    except Exception:
        return ""


_CONTENT_CHECK_OFFER_RE = re.compile(r"turn on automatic content checks", re.I)


def check_caption_length(caption_text: str) -> None:
    """Stop as failed_safe before selecting a file if caption exceeds TikTok's 2200-char limit."""
    text = caption_text or ""
    if len(text) > CAPTION_MAX_LEN:
        raise StepError(
            f"TikTok caption is {len(text)} characters, over the {CAPTION_MAX_LEN} character limit; refusing to truncate"
        )


def close_first_time_popups(page: Any) -> list[str]:
    """Close TikTok Studio's first-visit cards, which cover the form and swallow every click.

    Two kinds, seen on a new account on 2026-12-29: the tour bubbles ("Got it", one after another) and the offer to turn on
    automatic content checks (declined with Cancel, so no account setting changes). Any other dialog is left alone:
    it may be a warning that has to stop the post. Returns what was closed.
    """
    closed: list[str] = []
    for _ in range(8):
        offer = page.locator('[role="dialog"]').filter(has_text=_CONTENT_CHECK_OFFER_RE)
        tour = page.locator(".react-joyride__tooltip")
        try:
            if offer.count() and offer.first.is_visible():
                offer.first.get_by_role("button", name=re.compile(r"^cancel$", re.I)).first.click(timeout=5_000)
                closed.append("content check offer")
            elif tour.count() and tour.first.is_visible():
                tour.first.get_by_role("button", name=re.compile(r"^got it$", re.I)).first.click(timeout=5_000)
                closed.append("tour")
            else:
                break
        except Exception:
            break  # the step that needs the form reports what is in the way
        B.pause(0.5, 1.0)
    return closed


def _set_caption(page: Any, caption_text: str, evidence_dir: Path | str | None) -> None:
    check_caption_length(caption_text)
    found = resolve(page, "caption_box", require_visible=True)
    if found is None:
        B.save_evidence(page, evidence_dir, "no-caption-box")
        raise StepError("TikTok caption box not found")
    _, box = found
    text = caption_text or ""
    try:
        box.click(timeout=10_000)
    except Exception:
        B.human_click(page, box)
    B.pause(0.2, 0.5)
    # TikTok Studio pre-fills the caption box with the uploaded video's filename stem; clear it first.
    try:
        box.fill(text)
    except Exception:
        try:
            page.keyboard.press("Control+A")
            page.keyboard.press("Meta+A")
            page.keyboard.press("Backspace")
        except Exception:
            pass
        page.keyboard.insert_text(text)
    B.pause(0.2, 0.5)
    shown = _read_text(box)
    if text and not captions.shows(shown, text):
        B.save_evidence(page, evidence_dir, "caption-mismatch")
        raise StepError("TikTok caption box did not accept the expected caption text")


def _ensure_public_visibility(page: Any, evidence_dir: Path | str | None) -> None:
    found = resolve(page, "visibility_trigger", require_visible=True)
    if found is None:
        more = resolve(page, "show_more_btn", require_visible=True)
        if more is not None:  # Studio folds the settings away
            more[1].click(timeout=10_000)
            B.pause(0.5, 1.0)
            B.ensure_clear(page, "tiktok", evidence_dir, "settings-expand")
            found = resolve(page, "visibility_trigger", require_visible=True)
    if found is None:
        B.save_evidence(page, evidence_dir, "no-visibility-control")
        raise StepError("TikTok visibility control ('Who can watch this video') not found")
    _, trig = found
    if _tag_name(trig) == "select":
        selected = _read_text(trig)
        if not _PUBLIC_TEXT_RE.search(selected):
            picked = False
            for label in ("Everyone", "Public"):
                try:
                    trig.select_option(label=label)
                    picked = True
                    break
                except Exception:
                    continue
            if not picked:
                for val in ("everyone", "public", "0"):
                    try:
                        trig.select_option(value=val)
                        picked = True
                        break
                    except Exception:
                        continue
            B.ensure_clear(page, "tiktok", evidence_dir, "after-visibility")
        if not _PUBLIC_TEXT_RE.search(_read_text(trig)):
            B.save_evidence(page, evidence_dir, "visibility-not-public")
            raise StepError("could not set TikTok visibility to public (Everyone)")
        return

    if _PUBLIC_TEXT_RE.search(_read_text(trig)):
        return
    trig.click(timeout=10_000)
    B.pause(0.2, 0.5)
    B.ensure_clear(page, "tiktok", evidence_dir, "visibility-menu")
    opt = resolve(page, "visibility_public_option", require_visible=True)
    if opt is None:
        B.save_evidence(page, evidence_dir, "no-public-option")
        raise StepError("TikTok public visibility option ('Everyone' / 'Public') not found")
    opt[1].click(timeout=10_000)
    B.pause(0.2, 0.5)
    B.ensure_clear(page, "tiktok", evidence_dir, "after-visibility")
    if not _PUBLIC_TEXT_RE.search(_read_text(trig)):
        B.save_evidence(page, evidence_dir, "visibility-not-public")
        raise StepError("TikTok visibility did not switch to public (Everyone)")


def _configure_paid_disclosure(
    page: Any,
    *,
    is_paid: bool,
    disclosure: str,
    evidence_dir: Path | str | None,
) -> None:
    """Turn on TikTok's own Content Disclosure switch + choice for paid clips; keep off for unpaid/warmup."""
    if not is_paid:
        sw_found = resolve(page, "disclosure_switch", require_visible=True)
        if sw_found is None:
            hidden_sw = resolve(page, "disclosure_switch", require_visible=False)
            if hidden_sw is not None and _is_checked(hidden_sw[1]) is True:
                more = resolve(page, "show_more_btn", require_visible=True)
                if more is not None:
                    more[1].click(timeout=10_000)
                    B.pause(0.3, 0.5)
                    B.ensure_clear(page, "tiktok", evidence_dir, "disclosure-off-expand")
                sw_found = resolve(page, "disclosure_switch", require_visible=True) or hidden_sw
        if sw_found is not None and _is_checked(sw_found[1]) is True:
            _flip(sw_found[1])
            B.pause(0.2, 0.4)
            B.ensure_clear(page, "tiktok", evidence_dir, "disclosure-off")
            if _is_checked(sw_found[1]) is not False:
                B.save_evidence(page, evidence_dir, "disclosure-still-on")
                raise StepError("TikTok content disclosure switch did not turn off for unpaid clip")
        return

    mode = normalize_disclosure(disclosure)
    sw_found = resolve(page, "disclosure_switch", require_visible=True)
    if sw_found is None:
        more = resolve(page, "show_more_btn", require_visible=True)
        if more is not None:
            more[1].click(timeout=10_000)
            B.pause(0.3, 0.6)
            B.ensure_clear(page, "tiktok", evidence_dir, "after-show-more")
            sw_found = resolve(page, "disclosure_switch", require_visible=True)
    if sw_found is None:
        B.save_evidence(page, evidence_dir, "no-disclosure-switch")
        raise StepError("TikTok content disclosure switch not found for paid clip")

    _, sw = sw_found
    if _is_checked(sw) is not True:
        _flip(sw)
        B.pause(0.2, 0.5)
        B.ensure_clear(page, "tiktok", evidence_dir, "after-disclosure-switch")
    if _is_checked(sw) is not True:
        B.save_evidence(page, evidence_dir, "disclosure-switch-off")
        raise StepError("TikTok content disclosure switch did not turn on for paid clip")

    opt_key = "disclosure_your_brand" if mode == DISCLOSURE_YOUR_BRAND else "disclosure_branded_content"
    opt_found = _wait_for_element(
        page, opt_key, timeout_s=5.0, evidence_dir=evidence_dir, label="disclosure-option", require_visible=True
    )
    if opt_found is None:
        B.save_evidence(page, evidence_dir, f"no-disclosure-{mode}")
        raise StepError(f"TikTok disclosure option {DISCLOSURE_LABELS[mode]!r} not found")
    _, opt = opt_found
    if _is_checked(opt) is not True:
        _flip(opt)
        B.pause(0.2, 0.5)
        B.ensure_clear(page, "tiktok", evidence_dir, f"after-disclosure-{mode}")
    if _is_checked(opt) is not True:
        B.save_evidence(page, evidence_dir, f"disclosure-{mode}-unchecked")
        raise StepError(f"TikTok disclosure option {DISCLOSURE_LABELS[mode]!r} could not be selected")


_CP_HELPER_BLURB = re.compile(
    r"(?:(?<!to )run a copyright check\.?|we['\u2019]?ll check your video for potential copyright infringements? on used sounds?\.?|"
    r"we['\u2019]?ll check if your video has any unauthorized music that may cause it to be muted\.?|"
    r"you can also set automatic checks\.?|"
    r"if infringements? are found, you can edit your video before posting\.?|"
    r"note: results of copyright checks aren['\u2019]?t final\.?)\s*",
    re.I,
)
_CP_CHECKING = re.compile(r"\bchecking\b|\bin progress\b|\bscanning\b|\bplease wait\b|\bwill begin\b|\d%")
_CP_CHECKING_STATUS = re.compile(
    r"\bchecking (?:(?:your )?(?:video|audio|sound) )?for (?:copyright )?(?:issues?|claims?|infringements?)\b(?=\s*(?:[.?!|]|$))"
)
_CP_UNAVAILABLE = re.compile(
    r"\b(?:not available|unavailable|unable to (?:check|run|complete)|only available for videos|"
    r"longer than 1 minute|under 1 minute|shorter than 1 minute|too short|failed to check|could not check|try again)\b"
)
_CP_CLEAN = re.compile(
    r"\bno (?:copyright |sound |audio )?(?:issues?|claims?|strikes?|problems?|matches?|violations?|infringements?|restrictions?)"
    r"(?: (?:was|were|have been|has been))? (?:found|detected|identified)\b"
    r"|\b(?:sound )?copyright check (?:passed|complete|clear)\b"
)
_CP_STRIKE = re.compile(r"\bcopyright strike\b|\bstrike received\b|\baccount strike\b")
_CP_ISSUE = re.compile(
    r"\b(?:issue|claim|strike|violation|infringement|restricted|restriction|muted|removed|blocked|copyrighted|"
    r"not licensed|unlicensed|warning|problem|match|dispute|rights manager|music rights|audio is unavailable)\w*\b"
)


def copyright_result(status_text: str) -> str:
    """Classify TikTok's pre-publish copyright check text (WU3).

    Returns one of: 'absent', 'checking', 'unavailable', 'clean', 'claim', 'strike', 'unknown'.
    Strips the static toggle label and helper blurb first so an unchecked switch is 'absent', never a result.
    Any text that is neither clearly clean, checking, unavailable, nor absent is refused ('claim'/'strike'/'unknown').
    """
    raw = " ".join((status_text or "").split())
    if not raw:
        return "absent"
    stripped = _CP_HELPER_BLURB.sub(" ", raw)
    t = " ".join(stripped.lower().split()).strip(" .,:;-|")
    if all(part.strip(" .,:;-") in ("", "copyright check", "sound copyright check", "music copyright check") for part in t.split("|")):
        return "absent"
    rest = _CP_CLEAN.sub(" ", t)
    issue_text = _CP_CHECKING_STATUS.sub(" ", rest)
    if _CP_STRIKE.search(issue_text):
        return "strike"
    if _CP_ISSUE.search(issue_text):
        return "claim"
    if _CP_UNAVAILABLE.search(t):
        return "unavailable"
    if _CP_CHECKING.search(t):
        return "checking"
    return "clean" if rest != t else "unknown"


def stored_verdict(text: str | None) -> str:
    """'claim' or 'strike' when a stored TikTok post error or note reports a copyright issue, else ''."""
    s = (text or "").strip().removeprefix("step failed: ")
    if not s or not s.startswith(REFUSED_COPYRIGHT):
        return ""
    body = s.removeprefix(REFUSED_COPYRIGHT).strip()
    if body.startswith("Copyright strike:"):
        return "strike"
    res = copyright_result(body)
    return "strike" if res == "strike" else "claim"


def _read_copyright_status(page: Any) -> str:
    """Read visible copyright check status text from TikTok Studio's upload page, or '' if absent."""
    parts: list[str] = []
    seen: set[str] = set()
    for scope in _scopes(page):
        for cand in ELEMENTS["copyright_status"]:
            try:
                loc = _candidate_locator(scope, cand)
                n = min(loc.count(), 4)
            except Exception:
                continue
            for idx in range(n):
                item = loc.nth(idx)
                try:
                    if not item.is_visible():
                        continue
                    txt = " ".join((_read_text(item) or "").split())
                except Exception:
                    continue
                if txt and txt not in seen:
                    seen.add(txt)
                    parts.append(txt[:400])
    return " | ".join(parts)


def _run_copyright_check(
    page: Any,
    *,
    fallback_ok: bool,
    fallback_reason: str,
    timeout_s: float,
    evidence_dir: Path | str | None,
) -> str:
    """Use TikTok's pre-publish copyright check when present; apply the strict fallback when absent (WU3)."""
    toggled = False
    sw_found = resolve(page, "copyright_switch", require_visible=True)
    if sw_found is None:
        hidden_sw = resolve(page, "copyright_switch", require_visible=False)
        if hidden_sw is not None:
            more = resolve(page, "show_more_btn", require_visible=True)
            if more is not None:
                more[1].click(timeout=10_000)
                B.pause(0.2, 0.4)
                B.ensure_clear(page, "tiktok", evidence_dir, "copyright-expand")
            sw_found = resolve(page, "copyright_switch", require_visible=True) or hidden_sw
    if sw_found is not None and _is_checked(sw_found[1]) is False:
        _flip(sw_found[1])
        toggled = True
        B.pause(0.3, 0.6)
        B.ensure_clear(page, "tiktok", evidence_dir, "copyright-toggle")

    now_t = time.monotonic()
    deadline = now_t + max(0.0, float(timeout_s))
    absent_deadline = now_t + min(max(0.0, float(timeout_s)), 8.0) if toggled else now_t
    raw = ""
    verdict = "absent"
    while True:
        B.ensure_clear(page, "tiktok", evidence_dir, "copyright-check")
        raw = _read_copyright_status(page)
        verdict = copyright_result(raw)
        if verdict == "clean":
            return "copyright check: clean"
        if verdict in ("claim", "strike"):
            B.save_evidence(page, evidence_dir, "copyright-issue")
            prefix = "Copyright strike: " if verdict == "strike" else ""
            raise StepError(f"{REFUSED_COPYRIGHT} {prefix}{raw[:200]}")
        if verdict == "unknown":
            B.save_evidence(page, evidence_dir, "copyright-unknown")
            raise StepError(f"{REFUSED_CHECKS} {raw[:200]}")
        if verdict == "unavailable":
            break
        if verdict == "absent":
            if time.monotonic() >= absent_deadline:
                break
        elif verdict == "checking":
            if time.monotonic() >= deadline:
                B.save_evidence(page, evidence_dir, "copyright-slow")
                raise StepError(f"{CHECKS_SLOW} {raw[:200]}")
        try:
            page.wait_for_timeout(500)
        except Exception:
            break

    if fallback_ok:
        return "copyright check: not offered by page; cleared by source permission and no-commercial-music check"
    B.save_evidence(page, evidence_dir, "copyright-no-fallback")
    why = (fallback_reason or "clip is not cleared for publishing without a platform copyright check").strip()
    raise StepError(f"{REFUSED_NO_CHECK} {why[:200]}")


def _verify_pre_post_state(
    page: Any,
    *,
    is_paid: bool,
    disclosure: str,
    evidence_dir: Path | str | None,
) -> None:
    """Re-read visibility and content disclosure state immediately before clicking Post.

    Toggling one control on TikTok Studio can silently reset another (for example, selecting
    Branded content can alter visibility or vice versa). Abort safely if either drifted.
    """
    vis_found = resolve(page, "visibility_trigger", require_visible=True)
    if vis_found is None or not _PUBLIC_TEXT_RE.search(_read_text(vis_found[1])):
        B.save_evidence(page, evidence_dir, "pre-post-visibility-not-public")
        raise StepError("TikTok visibility is not public right before Post")

    if is_paid:
        mode = normalize_disclosure(disclosure)
        sw_found = resolve(page, "disclosure_switch", require_visible=True)
        if sw_found is None or _is_checked(sw_found[1]) is not True:
            B.save_evidence(page, evidence_dir, "pre-post-disclosure-switch-off")
            raise StepError("TikTok content disclosure switch is not on right before Post for paid clip")
        opt_key = "disclosure_your_brand" if mode == DISCLOSURE_YOUR_BRAND else "disclosure_branded_content"
        opt_found = resolve(page, opt_key, require_visible=True)
        if opt_found is None or _is_checked(opt_found[1]) is not True:
            B.save_evidence(page, evidence_dir, f"pre-post-disclosure-{mode}-unchecked")
            raise StepError(
                f"TikTok disclosure option {DISCLOSURE_LABELS[mode]!r} is not selected right before Post"
            )
    else:
        sw_found = resolve(page, "disclosure_switch", require_visible=True) or resolve(
            page, "disclosure_switch", require_visible=False
        )
        if sw_found is not None and _is_checked(sw_found[1]) is not False:
            B.save_evidence(page, evidence_dir, "pre-post-disclosure-on-unpaid")
            raise StepError("TikTok content disclosure switch is not off right before Post for unpaid clip")


# ---------------------------------------------------------------------------------------------------
# profile confirmation & recheck
# ---------------------------------------------------------------------------------------------------


def _extract_caption_from_video_html(html: str) -> str:
    """The caption in the video page's own data, or ''."""
    m = re.search(r'<script[^>]*id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', html, re.S | re.I)
    if m:
        try:
            data = json.loads(m.group(1))
            return str(
                ((data.get("__DEFAULT_SCOPE__") or {}).get("webapp.video-detail") or {})
                .get("itemInfo", {})
                .get("itemStruct", {})
                .get("desc", "")
                or ""
            )
        except Exception:
            pass
    return ""


# The page description wraps the caption: TikTok video from NAME (@handle): "CAPTION". original sound.
_META_WRAP_RE = re.compile(r'^\s*TikTok video from .*?\(@[\w.]+\):\s*["\u201c](.*)["\u201d]\s*\.', re.S | re.I)


def _same_caption(shown: str, wanted: str) -> bool:
    """`captions.shows`, or equal once all white space is dropped: the text on screen runs lines together."""
    tight = "".join((wanted or "").split())
    return captions.shows(shown, wanted) or bool(tight and "".join((shown or "").split()) == tight)


def _video_page_shows(page: Any, caption: str, *, tries: int = 6) -> bool:
    """Whether the open video page carries `caption` in any one of its three places: the page's own data, the text on
    screen, the page description. They can differ, so a mismatch in one never settles it alone. The page fills in late,
    so it is read again for a few seconds."""
    for attempt in range(tries):
        shown: list[str] = []
        try:
            shown.append(_extract_caption_from_video_html(page.content() or ""))
        except Exception:
            pass
        for cand in ELEMENTS["video_caption"]:
            try:
                loc = _candidate_locator(page, cand)
                if not loc.count():
                    continue
                first = loc.first
                if _tag_name(first) == "meta":
                    text = first.get_attribute("content") or ""
                    wrapped = _META_WRAP_RE.match(text)
                    shown.append(wrapped.group(1) if wrapped else text)
                else:
                    shown.append(_read_text(first))
            except Exception:
                pass
        if any(_same_caption(text, caption) for text in shown):
            return True
        if attempt < tries - 1:
            try:
                page.wait_for_timeout(700)
            except Exception:
                return False
    return False


def _read_profile_video_candidates(page: Any, handle: str, known: set[str]) -> list[tuple[str, str, str]]:
    """Return [(video_id, href, inline_caption)] for videos on the profile not in `known`."""
    seen: set[str] = set()
    out: list[tuple[str, str, str]] = []
    for cand in ELEMENTS["profile_video_links"]:
        try:
            loc = _candidate_locator(page, cand)
            n = loc.count()
        except Exception:
            continue
        for idx in range(min(n, 30)):
            item = loc.nth(idx)
            try:
                href = item.get_attribute("href") or ""
            except Exception:
                continue
            m = _VIDEO_HREF_RE.search(href)
            if not m:
                continue
            href_handle, vid = m.group(1), m.group(2)
            if href_handle and normalize_handle(href_handle) != handle:
                continue
            if vid in known or vid in seen:
                continue
            seen.add(vid)
            inline_parts: list[str] = []
            for attr in ("data-caption", "aria-label", "title"):
                try:
                    v = item.get_attribute(attr) or ""
                    if v:
                        inline_parts.append(v)
                except Exception:
                    pass
            try:
                t = item.inner_text(timeout=1000) or ""
                if t:
                    inline_parts.append(t)
            except Exception:
                pass
            out.append((vid, href, " ".join(inline_parts).strip()))
    return out


def find_recent_post(
    ctx: Any,
    page: Any,
    *,
    caption: str,
    expected_handle: str,
    evidence_dir: Path | str | None = None,
    known: set[str] | tuple[str, ...] = (),
    base_url: str | None = None,
) -> str | None:
    """Confirm a published TikTok post by finding it on https://www.tiktok.com/@<handle>.

    Returns the numeric video_id when uniquely matched, else None.
    """
    handle = normalize_handle(expected_handle)
    if not handle:
        raise WrongTikTokHandleError("wrong tiktok handle: no handle configured for this account")
    if not (caption or "").strip():
        B.save_evidence(page, evidence_dir, "profile-empty-caption")
        return None
    known_set = {str(x) for x in known}
    prof_url = profile_url(handle, base_url=base_url)
    page.goto(prof_url, wait_until="domcontentloaded", timeout=120_000)
    try:
        page.wait_for_timeout(1500)
    except Exception:
        pass
    B.ensure_clear(page, "tiktok", evidence_dir, "profile-confirm")

    signed_in = read_signed_in_handle(page)
    if signed_in and signed_in != handle:
        B.save_evidence(page, evidence_dir, "profile-wrong-handle")
        raise WrongTikTokHandleError(f"wrong tiktok handle: signed in as @{signed_in}, expected @{handle}")

    candidates = _read_profile_video_candidates(page, handle, known_set)
    if not candidates:
        B.save_evidence(page, evidence_dir, "profile-no-new-videos")
        return None

    matched: list[str] = []
    unchecked: list[tuple[str, str]] = []
    for vid, href, inline_text in candidates:
        if caption and inline_text and captions.shows(inline_text, caption):
            matched.append(vid)
        else:
            unchecked.append((vid, href))

    if not matched and unchecked:
        for vid, _href in unchecked[:5]:
            vurl = video_url(handle, vid, base_url=base_url)
            try:
                page.goto(vurl, wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(800)
            except Exception:
                continue
            B.ensure_clear(page, "tiktok", evidence_dir, f"video-confirm-{vid}")
            if _video_page_shows(page, caption):
                matched.append(vid)

    if len(matched) == 1:
        return matched[0]
    B.save_evidence(page, evidence_dir, "profile-several" if matched else "profile-no-match")
    return None


# ---------------------------------------------------------------------------------------------------
# main upload flow
# ---------------------------------------------------------------------------------------------------


def upload_video(
    ctx: Any,
    page: Any,
    *,
    video_path: str | Path,
    caption: str,
    expected_handle: str,
    is_paid: bool = False,
    disclosure: str = DISCLOSURE_BRANDED_CONTENT,
    evidence_dir: Path | str | None = None,
    mark_unknown: Callable[[], None] | None = None,
    known: set[str] | tuple[str, ...] = (),
    base_url: str | None = None,
    upload_timeout_s: float = 120.0,
    require_copyright_check: bool = False,
    copyright_fallback_ok: bool = False,
    copyright_fallback_reason: str = "",
    copyright_timeout_s: float = 90.0,
) -> Outcome:
    """Upload one video on TikTok's web upload page, confirm it on the profile, and return its link."""
    video = Path(video_path)
    if not video.is_file():
        raise StepError(f"video file not found: {video}")
    want_handle = normalize_handle(expected_handle)
    if not want_handle:
        raise WrongTikTokHandleError("wrong tiktok handle: no handle configured for this account")
    check_caption_length(caption)
    disclosure_mode = normalize_disclosure(disclosure) if is_paid else ""

    up_url, _, _ = _urls(base_url)
    response = page.goto(up_url, wait_until="domcontentloaded", timeout=120_000)
    try:
        page.wait_for_timeout(1500)
    except Exception:
        pass
    if require_copyright_check:
        B.ensure_warmup_page(page, "tiktok", evidence_dir, "open", response)
    else:
        B.ensure_clear(page, "tiktok", evidence_dir, "open")
        B.ensure_not_empty(page, "tiktok", evidence_dir, "open")

    handle = ensure_handle(page, want_handle, evidence_dir)

    fi_found = _wait_for_element(
        page, "file_input", timeout_s=20.0, evidence_dir=evidence_dir, label="file-input", require_visible=False
    )
    if fi_found is None:
        B.save_evidence(page, evidence_dir, "no-file-input")
        raise StepError("TikTok video file input not found on upload page")
    _, file_input = fi_found
    file_input.set_input_files(str(video))

    ready = _wait_for_upload(page, timeout_s=upload_timeout_s, evidence_dir=evidence_dir)
    if ready is None:
        B.save_evidence(page, evidence_dir, "upload-not-ready")
        raise StepError("TikTok upload form did not become ready after selecting the video")
    B.ensure_clear(page, "tiktok", evidence_dir, "after-upload")

    B.pause(1.5, 2.5)  # the cards appear a moment after the form
    close_first_time_popups(page)
    _set_caption(page, caption, evidence_dir)
    _ensure_public_visibility(page, evidence_dir)
    _configure_paid_disclosure(page, is_paid=is_paid, disclosure=disclosure_mode, evidence_dir=evidence_dir)
    B.ensure_clear(page, "tiktok", evidence_dir, "before-post")
    _verify_pre_post_state(page, is_paid=is_paid, disclosure=disclosure_mode, evidence_dir=evidence_dir)

    post_found = _wait_for_element(
        page, "post_button", timeout_s=15.0, evidence_dir=evidence_dir, label="find-post", require_visible=True
    )
    if post_found is None:
        B.save_evidence(page, evidence_dir, "no-post-button")
        raise StepError("TikTok Post button not found")
    _, post_btn = post_found

    deadline = time.monotonic() + min(upload_timeout_s, 60.0)
    while True:
        B.ensure_clear(page, "tiktok", evidence_dir, "wait-post-enabled")
        close_first_time_popups(page)  # a card can still arrive while the video is processed
        try:
            if post_btn.is_enabled():
                break
        except Exception:
            break
        if time.monotonic() >= deadline:
            B.save_evidence(page, evidence_dir, "post-button-disabled")
            raise StepError("TikTok Post button remained disabled")
        page.wait_for_timeout(300)

    notes: list[str] = []
    if require_copyright_check:
        notes.append(
            _run_copyright_check(
                page,
                fallback_ok=copyright_fallback_ok,
                fallback_reason=copyright_fallback_reason,
                timeout_s=copyright_timeout_s,
                evidence_dir=evidence_dir,
            )
        )
    close_first_time_popups(page)
    _verify_pre_post_state(page, is_paid=is_paid, disclosure=disclosure_mode, evidence_dir=evidence_dir)
    # Point of no return: from this click on, any failure must stay 'unknown' so we never double-post.
    if mark_unknown is not None:
        mark_unknown()
    if is_paid:
        notes.append(f"paid_disclosure:{disclosure_mode}")
    try:
        post_btn.click(timeout=15_000)
        try:
            page.wait_for_timeout(1500)
        except Exception:
            pass
        B.ensure_clear(page, "tiktok", evidence_dir, "after-post")
        _wait_for_element(
            page, "post_success", timeout_s=15.0, evidence_dir=evidence_dir, label="post-success", require_visible=True
        )
        vid = find_recent_post(
            ctx,
            page,
            caption=caption,
            expected_handle=handle,
            evidence_dir=evidence_dir,
            known=known,
            base_url=base_url,
        )
        if not vid:
            raise StepError("could not confirm newly posted TikTok video on profile")
        return Outcome(post_url=video_url(handle, vid, base_url=base_url), post_id=vid, notes=notes)
    except BlockedError as e:
        raise ShareUnknown(f"blocked after Post click: {e.kind}: {e.detail}", cause=e) from e
    except ShareUnknown:
        raise
    except Exception as e:
        B.save_evidence(page, evidence_dir, "after-post-error")
        raise ShareUnknown(f"after Post click: {type(e).__name__}: {e}", cause=e) from e


def open_signin_window(cfg: Any, account_id: str, *, base_url: str | None = None) -> str:
    """Open the account's dedicated Chrome profile at TikTok's login page for manual user sign-in.

    Automation never types credentials or solves checks; this simply opens the profile window
    so the user can sign in by hand and close the browser when finished.
    """
    account = cfg.account(account_id)
    if account is None:
        raise StepError(f"unknown account {account_id!r}")
    if (account.platform or "").lower() != "tiktok":
        raise StepError(f"account {account_id!r} is a {account.platform!r} account, not 'tiktok'")
    target = f"{base_url.rstrip('/')}/login" if base_url else LOGIN_URL
    with B.browser_locks(cfg.home, account.id):
        with B.open_profile(account.profile_dir, proxy=account.proxy, headless=False, cfg=cfg) as (ctx, page):
            page.goto(target, wait_until="domcontentloaded", timeout=120_000)
            try:
                page.wait_for_event("close", timeout=0)
            except Exception:
                pass
    return target
