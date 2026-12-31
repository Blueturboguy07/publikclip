"""Instagram Reels upload through the instagram.com desktop web UI.

Ported from the pinned vendor copy (vendor/social_auto_upload, uploader/meta_uploader/insgraph_uploader), with
our own identity layer (persistent profile) and pacing. Labels:

  VENDOR-VERIFIED   selector or behaviour taken from the pinned sau code, which upstream observed on the live site
                    (2026-10 to 2026-11). Instagram changes class hashes often, so still check on the first run.
  SELECTOR-UNVERIFIED  written by us from public knowledge only. First live run on Windows must check it.

Flow: open home on the persistent profile, detect login or checkpoint (never log in), check identity, dwell,
Create -> file -> Next -> Next -> type caption -> mark_unknown() -> Share, then read the final
POST /api/v1/media/configure response for the media code and build /reel/<code>/.
"""

from __future__ import annotations

import json
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Collection, Iterator
from urllib.parse import urlparse

from . import browser as B
from . import captions
from .browser import BlockedError, Outcome, ShareUnknown, StepError

HOME_URL = "https://www.instagram.com/"

# VENDOR-VERIFIED: file input in the create dialog (excludes the cover input shown at the edit step)
MEDIA_INPUT = 'input[type="file"][accept*="video/mp4"]'
# VENDOR-VERIFIED: wizard header component (_ac76); the primary action has no svg, the back button has one
PRIMARY_ACTION = '._ac76 [role="button"]:not(:has(svg))'
HEADING = '._ac76 [role="heading"]'
# VENDOR-VERIFIED: logged-in navigation markers (inbox link + primary nav icons), logged-out login form fields
LOGGED_IN_PROBE = 'a[href^="/direct/inbox/"], a[href^="/direct/t/"], svg[aria-label="New post"], svg[aria-label="Home"]'
# The newer logged-out home (live 2026-12-13) has no username field and no /accounts/login/ link: a form#login_form with
# name="email" and name="pass" inputs. Only a visible password field inside that form counts, so a password field
# anywhere else on a logged-in page never reads as logged out.
LOGIN_FORM_PROBE = 'form#login_form input[type="password"]:visible'
# Live 2026-12-19 (PolarisCAAIGLoginHomepageRoute on persistent profiles whose sessionid expired): no <form> and zero
# <input>s; div[role="main"] renders a saved-profile chooser ("Continue <handle>", "Use another profile",
# "Remove profiles from this browser", "Create new account").
SAVED_PROFILE_PROBE = (
    'div[role="main"] [role="button"][aria-label="Use another profile"]:visible, '
    'div[role="main"] [role="button"][aria-label="Remove profiles from this browser"]:visible'
)
LOGGED_OUT_PROBE = f'input[name="username"], a[href^="/accounts/login/"], {LOGIN_FORM_PROBE}, {SAVED_PROFILE_PROBE}'
# VENDOR-VERIFIED: the real caption editor, not the comment box
CAPTION_EDITOR = '[contenteditable="true"][role="textbox"][data-lexical-editor="true"]'
# VENDOR-VERIFIED: the four nav popup entries are notifications, create, settings, meta; Create is the second
NAV_POPUPS = 'a._a6hd[href="#"]'
# VENDOR-VERIFIED: notification opt-in dialog icon and its action area (second button = "Not now")
NOTIFY_ICON = 'img[src^="/images/instagram/xig/ico/xxhdpi_launcher.png"]'
# VENDOR-VERIFIED: Reels intro dialog icon and its OK button
REELS_INTRO_ICON = 'img[src^="/images/instagram/clips/reels_nux_icon.png"]'
# VENDOR-VERIFIED: separate cover file input and the poster background layer next to the main video
COVER_INPUT = 'input[type="file"][accept="image/jpeg,image/png"]'
COVER_POSTER = 'video + div[style*="background-image"]'
# SELECTOR-UNVERIFIED: fallback Create entry by accessible name, used when the nav popup count is not 4
CREATE_FALLBACK_NAMES = re.compile(r"^(new post|create)$", re.I)
# SELECTOR-UNVERIFIED: profile grid anchors (profile pages list both /p/ and /reel/ links)
PROFILE_GRID_LINKS = 'a[href*="/reel/"], a[href*="/p/"]'

SHARE_WAIT_SECONDS = 180


def _expect():
    from patchright.sync_api import expect

    return expect


ONETAP_NOT_NOW = 'main button:has-text("Not now"), main [role="button"]:has-text("Not now")'


def _dismiss_onetap(page: Any, btn: Any) -> None:
    """Dismiss a signed-in /accounts/onetap/ ('Save your login info?') prompt via 'Not now'."""
    try:
        if urlparse(page.url).path.startswith("/accounts/onetap") and btn.count() > 0 and btn.first.is_visible():
            btn.first.click(timeout=3_000)
    except Exception:
        pass


def _logged_in(page: Any, evidence_dir: Path | str | None) -> None:
    """Wait for an unambiguous logged-in or logged-out marker, dismissing harmless signed-in interstitials. Never log in."""
    expect = _expect()
    outcomes = page.locator(f"{LOGGED_IN_PROBE}, {LOGGED_OUT_PROBE}")
    notifications = page.get_by_role("dialog").filter(has=page.locator(NOTIFY_ICON))
    notify_buttons = notifications.locator("._a9-z > button")
    onetap_btn = page.locator(ONETAP_NOT_NOW)
    _dismiss_onetap(page, onetap_btn)
    page.add_locator_handler(notifications, lambda: _dismiss_optional(notifications, notify_buttons.nth(1)))
    try:
        try:
            expect(outcomes.first).to_be_visible(timeout=60_000)
        except Exception:
            _dismiss_onetap(page, onetap_btn)
            try:
                page.wait_for_load_state("networkidle", timeout=5_000)
            except Exception:
                pass
            if not _first_visible(outcomes):
                B.ensure_clear(page, "instagram", evidence_dir, "home")
                B.ensure_not_empty(page, "instagram", evidence_dir, "home")
                B.save_evidence(page, evidence_dir, "home-unknown")
                raise StepError("instagram home did not show a known logged-in or logged-out marker")
    finally:
        try:
            page.remove_locator_handler(notifications)
        except Exception:
            pass
    if page.locator(LOGGED_IN_PROBE).count() == 0 and (
        page.locator(LOGIN_FORM_PROBE).count() > 0 or page.locator(SAVED_PROFILE_PROBE).count() > 0
    ):
        B.save_evidence(page, evidence_dir, "logged-out")  # newer login / saved-profile chooser: nothing typed or clicked
        raise BlockedError("login_required", "instagram shows logged-out state")
    B.ensure_clear(page, "instagram", evidence_dir, "home")
    if page.locator(LOGGED_IN_PROBE).count() == 0:
        B.save_evidence(page, evidence_dir, "logged-out")
        raise BlockedError("login_required", "instagram shows logged-out state")


IDENTITY_REFUSED = "Instagram identity: "
# Why a warm-up was held back before the Share click: verdicts on the clip, not poster faults (WU3).
REFUSED_COPYRIGHT = "not published, copyright:"
REFUSED_CHECKS = "not published, Instagram's checks are not clean:"
CHECKS_SLOW = "not published, Instagram's checks did not finish:"
REFUSED_NO_CHECK = "not published, Instagram offered no copyright check and the clip is not cleared:"

_IG_COPYRIGHT_HINT = re.compile(
    r"(?:copyright|rights (?:manager|notice|review)|(?:music|audio) rights|"
    r"audio (?:is unavailable|muted|will be muted|may be muted)|"
    r"partially blocked|no (?:copyright )?issues? found)",
    re.I,
)


def copyright_result(status_text: str) -> str:
    """Classify any pre-publish copyright or audio-rights notice on Instagram's upload dialog (WU3)."""
    from . import tiktok

    return tiktok.copyright_result(status_text)


def stored_verdict(text: str | None) -> str:
    """'claim' or 'strike' when a stored Instagram post error or note reports a copyright issue, else ''."""
    s = (text or "").strip().removeprefix("step failed: ")
    if not s or not s.startswith(REFUSED_COPYRIGHT):
        return ""
    body = s.removeprefix(REFUSED_COPYRIGHT).strip()
    res = copyright_result(body)
    return "strike" if res == "strike" else "claim"


def _read_dialog_copyright_status(page: Any) -> str:
    """Read any visible copyright or audio-rights banner inside Instagram's upload dialog, excluding caption input."""
    parts: list[str] = []
    seen: set[str] = set()
    try:
        dialog = page.get_by_role("dialog")
        if dialog.count() <= 0:
            return ""
    except Exception:
        return ""
    for sel in ('[role="alert"]', '[role="status"]', '[aria-live]', 'div', 'span', 'p'):
        try:
            loc = dialog.locator(sel)
            n = min(loc.count(), 20 if sel in ('div', 'span', 'p') else 6)
        except Exception:
            continue
        for idx in range(n):
            item = loc.nth(idx)
            try:
                if not item.is_visible():
                    continue
                if item.get_attribute("contenteditable") == "true" or item.get_attribute("role") == "textbox":
                    continue
                txt = " ".join((item.inner_text(timeout=1000) or "").split())
            except Exception:
                continue
            if not txt or len(txt) > 300 or not _IG_COPYRIGHT_HINT.search(txt):
                continue
            if txt not in seen:
                seen.add(txt)
                parts.append(txt)
        if parts:
            break
    return " | ".join(parts)


def _check_upload_copyright(
    page: Any,
    *,
    fallback_ok: bool,
    fallback_reason: str,
    evidence_dir: Path | str | None,
) -> str:
    """Check Instagram's upload dialog for a copyright result; apply strict fallback when none is offered (WU3)."""
    B.ensure_clear(page, "instagram", evidence_dir, "copyright-check")
    raw = _read_dialog_copyright_status(page)
    verdict = copyright_result(raw)
    if verdict == "clean":
        return "copyright check: clean"
    if verdict in ("claim", "strike"):
        B.save_evidence(page, evidence_dir, "copyright-issue")
        raise StepError(f"{REFUSED_COPYRIGHT} {raw[:200]}")
    if verdict == "checking":
        B.save_evidence(page, evidence_dir, "copyright-slow")
        raise StepError(f"{CHECKS_SLOW} {raw[:200]}")
    if verdict == "unknown":
        B.save_evidence(page, evidence_dir, "copyright-unknown")
        raise StepError(f"{REFUSED_CHECKS} {raw[:200]}")
    if fallback_ok:
        return "copyright check: not offered by page; cleared by source permission and no-commercial-music check"
    B.save_evidence(page, evidence_dir, "copyright-no-fallback")
    why = (fallback_reason or "clip is not cleared for publishing without a platform copyright check").strip()
    raise StepError(f"{REFUSED_NO_CHECK} {why[:200]}")



_account_identity: ContextVar[tuple[str | None, Callable[[str], None] | None]] = ContextVar(
    "instagram_account_identity", default=(None, None),
)


@contextmanager
def account_identity(user_id: str | None, remember: Callable[[str], None]) -> Iterator[None]:
    """Bind stored identity to one upload while keeping the uploader arguments stable."""
    token = _account_identity.set((user_id, remember))
    try:
        yield
    finally:
        _account_identity.reset(token)

def cookie_user_id(ctx: Any, url: str = HOME_URL) -> str | None:
    try:
        ids = {str(c["value"]) for c in ctx.cookies(url) if c["name"] == "ds_user_id" and c["value"]}
    except Exception:
        return None
    return next(iter(ids)) if len(ids) == 1 else None


def _identity(ctx: Any, page: Any, expected_handle: str) -> tuple[str | None, str | None]:
    """Read the cookie and the own-profile link, refusing an explicit handle mismatch."""
    owner_id = cookie_user_id(ctx)
    username: str | None = None
    try:
        # VENDOR-VERIFIED: own profile link is the nav anchor whose avatar sits in an aria-selected icon
        own = page.locator("a[href]").filter(has=page.locator("[aria-selected] img"))
        if own.count() == 1:
            href = own.get_attribute("href") or ""
            name = urlparse(href).path.strip("/")
            if name and "/" not in name:
                username = name
    except Exception:
        username = None
    want = (expected_handle or "").lstrip("@").lower()
    if want and username and username.lower() != want:
        raise StepError(f"{IDENTITY_REFUSED}The signed-in handle does not match this account.")
    return owner_id, username


def _dismiss_optional(guide: Any, button: Any) -> bool:
    """Close a known optional dialog if it shows up within 1.5 s. Failure to close once seen is an error."""
    try:
        guide.wait_for(state="visible", timeout=1500)
    except Exception:
        return False
    _expect()(button).to_have_count(1)
    button.click()
    guide.wait_for(state="hidden")
    return True


CREATE_STEP_TIMEOUT_S = 30.0
CREATE_CLICK_TIMEOUT_MS = 5_000
POST_MENU_NAME = re.compile(r"^post$", re.I)
# Live collapsed nav (2026-12-05): <a role="link"><div aria-selected><svg aria-label="New post"/> ... <span>Create</span></a>,
# accessible name "New post Create", so the name is matched unanchored and the structure is tried first.
NEW_POST_SVG = 'svg[aria-label="New post"]'
CREATE_STRUCTURAL = ", ".join(
    f"{tag}:has({NEW_POST_SVG})" for tag in ("a", '[role="link"]', "button", '[role="button"]')
)
CREATE_NAME_LOOSE = re.compile(r"\b(new post|create)\b", re.I)
# Live nav (2026-12-22): no "New post" entry. A role=group labelled "Create new" holds three direct links, "Post",
# "Live video" and "Ad" (<a href="#" role="link">...<svg aria-label="Post">), and Post opens the upload dialog itself.
DIRECT_POST = ", ".join(
    f'[role="group"] {tag}:has(svg[aria-label="Post"])' for tag in ("a", '[role="link"]', "button", '[role="button"]')
)


def _first_visible(loc: Any) -> Any | None:
    try:
        if loc.count() > 0 and loc.first.is_visible():
            return loc.first
    except Exception:
        pass
    return None


def _create_candidates(page: Any, popups: Any) -> list[tuple[str, Any]]:
    """Create entry locators in the order to try. The structural one is the innermost clickable element that
    holds the "New post" svg (a wrapper that contains another such element is dropped)."""
    structural = page.locator(CREATE_STRUCTURAL).filter(has_not=page.locator(CREATE_STRUCTURAL))
    direct = page.locator(DIRECT_POST).filter(has_not=page.locator(DIRECT_POST))
    out: list[tuple[str, Any]] = [("structural", structural), ("direct_post", direct)]
    try:
        if popups.count() == 4:
            out.append(("popup", popups.nth(1)))
    except Exception:
        pass
    out.append(("link", page.get_by_role("link", name=CREATE_NAME_LOOSE)))
    out.append(("button", page.get_by_role("button", name=CREATE_NAME_LOOSE)))
    return out


def _click_create_entry(page: Any, popups: Any, timeout_s: float = CREATE_STEP_TIMEOUT_S) -> str:
    """Click the Create entry of the wide or the collapsed nav. Candidates are tried in order, each click with a
    short timeout so a locator that stops resolving cannot hang the step; a failed click moves on to the next
    candidate and, for the structural ones, ends with a dispatched click. Polls until one click went through or the
    step timeout passes. Returns the kind of the clicked candidate, "" if nothing worked."""
    deadline = time.monotonic() + timeout_s
    while True:
        for kind, loc in _create_candidates(page, popups):
            found = _first_visible(loc)
            if found is None:
                continue
            try:
                B.human_click(page, found, timeout=CREATE_CLICK_TIMEOUT_MS)
                return kind
            except Exception:
                pass
            if kind in ("structural", "direct_post"):
                try:
                    found.dispatch_event("click", timeout=CREATE_CLICK_TIMEOUT_MS)
                    return kind
                except Exception:
                    pass
        if time.monotonic() >= deadline:
            return ""
        page.wait_for_timeout(300)


POST_MENU_WAIT_S = 8.0
POST_AFTER_CLICK_WAIT_S = 10.0
POST_SVG = 'svg[aria-label="Post"]'
POST_CLICKABLE = ", ".join(
    f"{tag}:has({POST_SVG})" for tag in ("a", "button", '[role="menuitem"]', '[role="button"]', '[role="link"]', "div[tabindex]")
)
# unanchored "post" as a word, but never the "New post" create entry
POST_NAME_LOOSE = re.compile(r"^(?!.*\bnew post\b).*\bpost\b", re.I | re.S)
SELECT_FROM_COMPUTER = re.compile(r"select from computer|select from your computer", re.I)


def _upload_ready(page: Any) -> bool:
    """True once the upload UI is there: a dialog (not the notification one) holding the media file input or a
    "Select from computer" button, or the media file input anywhere on the page."""
    try:
        if page.locator(MEDIA_INPUT).count() > 0:
            return True
        dialogs = page.get_by_role("dialog").filter(has_not=page.locator(NOTIFY_ICON))
        if dialogs.filter(has=page.get_by_role("button", name=SELECT_FROM_COMPUTER)).count() > 0:
            return True
    except Exception:
        pass
    return False


def _click_post_item(page: Any) -> bool:
    """Click the Post item of the flyout menu that Create may open. Candidates in order, first visible wins, each
    clicked with a short timeout; a failure falls through to the next. True if a click went through."""
    structural = page.locator(POST_CLICKABLE).filter(has_not=page.locator(POST_CLICKABLE))
    cands: list[tuple[str, Any]] = [("structural", structural)]
    for role in ("menuitem", "link", "button"):
        cands.append((role, page.get_by_role(role, name=POST_NAME_LOOSE)))
    cands.append(("text", page.get_by_text("Post", exact=True)))
    for kind, loc in cands:
        found = _first_visible(loc)
        if found is None:
            continue
        try:
            B.human_click(page, found, timeout=CREATE_CLICK_TIMEOUT_MS)
            return True
        except Exception:
            pass
        if kind == "structural":
            try:
                found.dispatch_event("click", timeout=CREATE_CLICK_TIMEOUT_MS)
                return True
            except Exception:
                pass
    return False


def _wait_ready(page: Any, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if _upload_ready(page):
            return True
        if time.monotonic() >= deadline:
            return False
        page.wait_for_timeout(250)


def _post_menu_step(page: Any, evidence_dir: Path | str | None) -> bool:
    """After the Create click, wait up to 8 s for the upload dialog or a Post menu item, whichever comes first.
    A Post item is clicked, then up to 10 s are given to the upload dialog. True when the upload UI is up."""
    deadline = time.monotonic() + POST_MENU_WAIT_S
    while True:
        if _upload_ready(page):
            return True
        if _click_post_item(page):
            B.save_evidence(page, evidence_dir, "after-post-menu")
            return _wait_ready(page, POST_AFTER_CLICK_WAIT_S)
        if time.monotonic() >= deadline:
            return False
        page.wait_for_timeout(250)


def _after_create_click(page: Any, clicked: str, evidence_dir: Path | str | None) -> bool:
    """Wait for the upload UI. A direct Post link has no menu: the menu step would click the same link again."""
    return _wait_ready(page, POST_AFTER_CLICK_WAIT_S) if clicked == "direct_post" else _post_menu_step(page, evidence_dir)


def _open_upload_dialog(page: Any, evidence_dir: Path | str | None) -> None:
    """Click Create (and Post when a menu opens) until the upload dialog is up. Selects no file, publishes nothing."""
    notifications = page.get_by_role("dialog").filter(has=page.locator(NOTIFY_ICON))
    notify_buttons = notifications.locator("._a9-z > button")  # VENDOR-VERIFIED action area
    popups = page.locator(NAV_POPUPS).filter(has=page.locator("[aria-selected]"))
    # VENDOR-VERIFIED: the notification prompt can appear late and cover the nav; handle it during actions
    page.add_locator_handler(notifications, lambda: _dismiss_optional(notifications, notify_buttons.nth(1)))
    try:
        B.pause(1.0, 3.0)
        clicked = _click_create_entry(page, popups)
        if not clicked:
            B.save_evidence(page, evidence_dir, "create-entry-missing")
            raise StepError("create entry not found (wide and collapsed layouts tried)")
        B.save_evidence(page, evidence_dir, "after-create-click")
        ready = _after_create_click(page, clicked, evidence_dir)
        if not ready:
            # the flyout may have toggled closed: click Create once more and try the menu step again
            ready = _after_create_click(page, _click_create_entry(page, popups, 8.0), evidence_dir)
        B.save_evidence(page, evidence_dir, "after-post-menu")
        if not ready:
            B.save_evidence(page, evidence_dir, "no-upload-dialog")
            raise StepError("upload dialog did not open after create (menu step tried)")
    finally:
        page.remove_locator_handler(notifications)


def _open_create_and_select(page: Any, video: Path, evidence_dir: Path | str | None) -> None:
    expect = _expect()
    _open_upload_dialog(page, evidence_dir)
    B.pause(0.8, 2.0)
    dialog = page.get_by_role("dialog")
    # the file input may sit outside any role=dialog wrapper; then the page is the scope
    scope = dialog if dialog.locator(MEDIA_INPUT).count() > 0 else page
    file_input = scope.locator(MEDIA_INPUT)
    expect(file_input).to_have_count(1, timeout=30_000)
    file_input.set_input_files(str(video.resolve()))
    B.save_evidence(page, evidence_dir, "file-selected")
    intro = page.get_by_role("dialog").filter(has=page.locator(REELS_INTRO_ICON))
    _dismiss_optional(intro, intro.locator("._a9-z div > button"))  # VENDOR-VERIFIED
    expect(scope.locator(PRIMARY_ACTION)).to_have_count(1, timeout=120_000)


def _set_cover(page: Any, cover: Path, notes: list[str]) -> None:
    """Best effort cover. A failure is recorded in notes and never blocks the post."""
    expect = _expect()
    dialog = page.get_by_role("dialog")
    try:
        cover_in = dialog.locator(COVER_INPUT)
        poster = dialog.locator(COVER_POSTER)
        expect(cover_in).to_have_count(1, timeout=10_000)
        expect(poster).to_have_count(1, timeout=10_000)
        before = poster.get_attribute("style")
        cover_in.set_input_files(str(cover.resolve()))
        expect(poster).not_to_have_attribute("style", before or "", timeout=30_000)
        notes.append("cover sent")
    except Exception as e:  # noqa: BLE001
        notes.append(f"cover skipped: {type(e).__name__}")


def _advance_to_caption(page: Any, cover: Path | None, notes: list[str]) -> None:
    expect = _expect()
    dialog = page.get_by_role("dialog")
    heading = dialog.locator(HEADING)
    for step in range(2):  # crop -> edit -> caption
        if step == 1 and cover is None:
            notes.append("no cover")
        elif step == 1:
            _set_cover(page, cover, notes)
        expect(heading).to_have_count(1)
        previous = heading.inner_text()
        action = dialog.locator(PRIMARY_ACTION)
        expect(action).to_have_count(1)
        expect(action).to_be_enabled()
        B.pause(1.0, 3.5)
        B.human_click(page, action)
        expect(heading).not_to_have_text(previous, timeout=60_000)
    expect(dialog.locator(CAPTION_EDITOR)).to_have_count(1, timeout=30_000)


def _parse_payload(body: str) -> dict:
    """VENDOR-VERIFIED: Meta sometimes prefixes JSON with 'for (;;);'."""
    if body.startswith("for (;;);"):
        body = body[len("for (;;);"):]
    return json.loads(body)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _created_media(
    payload: dict, owner_id: str | None, caption: str, expected_handle: str = "",
) -> dict:
    """Accept only the final creation response that matches our user and caption. VENDOR-VERIFIED shape."""
    env = payload
    body = env.get("payload", env)
    if env.get("error") or body.get("status") not in (None, "ok") or ("statusCode" in body and body["statusCode"] != 200):
        raise RuntimeError(f"creation not successful: {body.get('message', body.get('statusCode', body.get('status')))}")
    media = body.get("media") or {}
    if not media.get("code") or not media.get("id"):
        raise RuntimeError("creation response has no media code")
    author = media.get("user") or {}
    if owner_id:
        author_matches = str(author.get("pk")) == owner_id
    else:
        author_matches = bool(expected_handle) and _norm(author.get("username") or "").lower() == expected_handle.lstrip("@").lower()
    if not author_matches:
        raise RuntimeError("creation response author does not match the logged-in user")
    if _norm((media.get("caption") or {}).get("text") or "") != _norm(caption):
        raise RuntimeError("creation response caption does not match")
    return media


def upload_reel(
    ctx: Any,
    page: Any,
    *,
    video: Path,
    caption: str,
    cover: Path | None,
    expected_handle: str,
    evidence_dir: Path | str | None,
    mark_unknown: Callable[[], None],
    exact: bool = False,
    require_copyright_check: bool = False,
    copyright_fallback_ok: bool = False,
    copyright_fallback_reason: str = "",
) -> Outcome:
    """Drive the whole upload. mark_unknown() is called once, right before the Share click. `exact`: the caption goes in
    without the spaces that typing adds at line ends, and its line breaks are checked too."""
    notes: list[str] = []
    expect = _expect()
    expected_user_id, remember_user_id = _account_identity.get()

    response = page.goto(HOME_URL, wait_until="domcontentloaded", timeout=120_000)
    if require_copyright_check:
        B.ensure_warmup_page(page, "instagram", evidence_dir, "home", response)
    _logged_in(page, evidence_dir)
    def verified_owner() -> str | None:
        nonlocal expected_user_id
        owner_id, username = _identity(ctx, page, expected_handle)
        handle_matches = bool(expected_handle and username)
        if owner_id and expected_user_id and owner_id != expected_user_id:
            raise StepError(f"{IDENTITY_REFUSED}The signed-in user ID does not match this account.")
        if not handle_matches and not (owner_id and owner_id == expected_user_id):
            raise StepError(f"{IDENTITY_REFUSED}Could not confirm which account is signed in.")
        if handle_matches and owner_id and not expected_user_id:
            if remember_user_id is not None:
                remember_user_id(owner_id)
            expected_user_id = owner_id
        return owner_id

    owner_id = verified_owner()
    B.save_evidence(page, evidence_dir, "home")
    B.presence(page, 20, 60)  # pre-post presence, research/posting.md 3.2

    _open_create_and_select(page, video, evidence_dir)
    B.ensure_clear(page, "instagram", evidence_dir, "after-select")
    _advance_to_caption(page, cover, notes)
    B.ensure_clear(page, "instagram", evidence_dir, "caption-step")

    dialog = page.get_by_role("dialog")
    editor = dialog.locator(CAPTION_EDITOR)
    if not (B.fill_exact if exact else B.human_type)(page, editor, caption):
        B.save_evidence(page, evidence_dir, "caption-mismatch")
        raise StepError("caption text in the editor does not match after typing and fill fallback")
    B.save_evidence(page, evidence_dir, "caption-typed")

    if require_copyright_check:
        notes.append(
            _check_upload_copyright(
                page,
                fallback_ok=copyright_fallback_ok,
                fallback_reason=copyright_fallback_reason,
                evidence_dir=evidence_dir,
            )
        )
    action = dialog.locator(PRIMARY_ACTION)
    expect(action).to_have_count(1)
    expect(action).to_be_enabled()
    B.pause(2.0, 6.0)  # short dwell before Share

    responses: list[Any] = []

    def on_response(resp: Any) -> None:
        try:
            if resp.request.method == "POST" and urlparse(resp.url).path.startswith("/api/v1/media/configure"):
                responses.append(resp)
        except Exception:
            pass

    # Point of no return: from here every failure is "unknown", never a retry by upload.
    marked = False

    def before_click() -> None:
        nonlocal marked, owner_id
        owner_id = verified_owner()
        mark_unknown()
        marked = True

    page.on("response", on_response)
    try:
        try:
            B.human_click(page, action, timeout=15_000, before_click=before_click)
        except Exception as e:  # noqa: BLE001  the click may have gone through
            if not marked:
                raise StepError(str(e)) from e
            raise ShareUnknown(f"share click raised {type(e).__name__}", e)
        deadline = time.monotonic() + SHARE_WAIT_SECONDS
        media: dict | None = None
        last_err: str | None = None
        seen = 0
        fatal = False
        while time.monotonic() < deadline and media is None and not fatal:
            page.wait_for_timeout(700)
            while seen < len(responses) and media is None and not fatal:
                resp = responses[seen]
                seen += 1
                try:
                    payload = _parse_payload(resp.text())
                except Exception as e:  # noqa: BLE001
                    last_err = f"unreadable configure response: {type(e).__name__}"
                    continue
                body = payload.get("payload", payload)
                if body.get("statusCode") == 202:  # VENDOR-VERIFIED: still processing, keep listening
                    continue
                try:
                    media = _created_media(payload, owner_id, caption, expected_handle)
                except Exception as e:  # noqa: BLE001
                    last_err = str(e)
                    fatal = True
        if media is None:
            B.save_evidence(page, evidence_dir, "share-unknown")
            blk = B.detect_block(page, "instagram")
            if blk:
                raise ShareUnknown(f"no confirmed creation response; page shows {blk.kind}", BlockedError(blk.kind, blk.detail))
            raise ShareUnknown(last_err or "no final creation response within wait time")
    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass

    code = media["code"]
    url = f"{HOME_URL}reel/{code}/"
    B.save_evidence(page, evidence_dir, "shared")
    # Stay briefly, then open the permalink as a presence and sanity step. Failures here do not change the result.
    try:
        B.pause(3.0, 8.0)
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        B.pause(2.0, 6.0)
        B.save_evidence(page, evidence_dir, "permalink")
    except Exception:
        notes.append("permalink visit failed (post is confirmed by the creation response)")
    return Outcome(post_url=url, post_id=code, notes=notes)


def _shown_caption(desc: str) -> str:
    """The caption in a post's description: '3 likes, 0 comments - handle on December 22, 2026: "CAPTION". '."""
    m = re.match(r'[^"\u201c]*?: ["\u201c](.*)$', desc.strip(), re.S)
    return re.sub(r'["\u201d]\s*\.?$', "", m.group(1)) if m else desc


def find_recent_post(ctx: Any, page: Any, *, caption: str, expected_handle: str, evidence_dir: Path | str | None,
                     known: Collection[str] = ()) -> str | None:
    """Re-check the profile for a post we may have published. Returns the media code or None.

    Matches the whole caption the post's meta description shows (VENDOR-VERIFIED trick from sau posts.py: open
    /p/<code>/ so the reel route does not open the full-screen player) and the owner id meta tag. Codes in `known`
    belong to other posts and are passed over; two matches are no answer (EC7). Never uploads.
    """
    page.goto(HOME_URL, wait_until="domcontentloaded", timeout=120_000)
    _logged_in(page, evidence_dir)
    owner_id, username = _identity(ctx, page, expected_handle)
    handle = (expected_handle or username or "").lstrip("@")
    if not handle or not owner_id:
        return None
    B.pause(1.0, 3.0)
    page.goto(f"{HOME_URL}{handle}/", wait_until="domcontentloaded", timeout=120_000)  # SELECTOR-UNVERIFIED path
    B.ensure_clear(page, "instagram", evidence_dir, "profile")
    page.wait_for_timeout(2500)
    codes: list[str] = []
    for a in page.locator(PROFILE_GRID_LINKS).all()[:12]:
        try:
            href = a.get_attribute("href") or ""
        except Exception:
            continue
        m = re.search(r"/(?:p|reel)/([A-Za-z0-9_-]+)/?", href)
        if m and m.group(1) not in codes and m.group(1) not in known:
            codes.append(m.group(1))
    if not _norm(caption):
        return None
    found: list[str] = []
    for code in codes[:6]:
        B.pause(1.5, 4.0)
        page.goto(f"{HOME_URL}p/{code}/", wait_until="domcontentloaded", timeout=60_000)
        try:
            desc = page.locator('meta[name="description"]').first.get_attribute("content") or ""
            owner = page.locator('meta[property="instapp:owner_user_id"]').first.get_attribute("content") or ""
        except Exception:
            continue
        if owner == owner_id and captions.shows(_shown_caption(desc), caption):
            found.append(code)
    if len(found) == 1:
        return found[0]
    B.save_evidence(page, evidence_dir, "recheck-several" if found else "recheck-no-match")
    return None
