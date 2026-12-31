"""YouTube Shorts upload through YouTube Studio (web).

Ported from the pinned vendor copy (vendor/social_auto_upload/uploader/youtube_uploader/main.py). Labels:

  VENDOR-VERIFIED      taken from the pinned sau code (upstream observed it against the live Studio).
  SELECTOR-UNVERIFIED  our own addition from public knowledge. First live run on Windows must check it.

There is no "Short" switch in Studio: a vertical or square video up to 3 minutes is classified automatically
(research/posting.md section 4). We confirm after the fact with check_short(): /shorts/<id> must not
redirect to /watch.

Title and description are written with fill(), not typed: a typed '#' opens a hashtag autocomplete overlay
that covers the Next and Publish buttons (VENDOR-VERIFIED trap, see _fill_editable in the vendor code).
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Callable, Collection
from urllib.parse import urlparse

from autoclip import disclosure

from . import browser as B
from . import captions
from .browser import BlockedError, Outcome, ShareUnknown, StepError

UPLOAD_URL = "https://www.youtube.com/upload"  # VENDOR-VERIFIED entry point
STUDIO_URL = "https://studio.youtube.com"  # VENDOR-VERIFIED

TITLE_BOX = "#title-textarea #textbox"  # VENDOR-VERIFIED
DESC_BOX = "#description-textarea #textbox"  # VENDOR-VERIFIED
NOT_FOR_KIDS = "tp-yt-paper-radio-button[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']"  # VENDOR-VERIFIED
NEXT_BTN = "#next-button"  # VENDOR-VERIFIED
PUBLIC_RADIO = "tp-yt-paper-radio-button[name='PUBLIC']"  # VENDOR-VERIFIED
DONE_BTN = "#done-button"  # VENDOR-VERIFIED
CLOSE_BTN = "ytcp-button:has-text('Close'), #close-button"  # VENDOR-VERIFIED (English variant)
PROGRESS_LABELS = (".progress-label", "span.progress-label", "ytcp-video-upload-progress")  # VENDOR-VERIFIED
PROGRESS_DONE_WORDS = ("Processing", "complete", "Checks", "Finished", "Upload complete")  # VENDOR-VERIFIED (English subset)
# SELECTOR-UNVERIFIED: the "video link" shown in the details dialog while uploading (class from older Studio uploaders)
DIALOG_LINK = "ytcp-video-info a, .video-url-fadeable a"
OLDER_VIDEO_LINK = "ytcp-app a[href*='/video/']"  # seen live 2026-12-22: rows of the content page behind the dialog
# VENDOR-VERIFIED (brittle, sau scrapes this after publish): share link inside the published dialog
PUBLISHED_LINK = "a[href*='youtu.be'], a[href*='watch?v='], a[href*='/shorts/']"
# SELECTOR-UNVERIFIED: altered / synthetic content disclosure radio, "No"
ALTERED_NO = "tp-yt-paper-radio-button[name='VIDEO_HAS_ALTERED_CONTENT_NO']"
# SELECTOR-UNVERIFIED: Studio paid promotion controls, labeled in YouTube Help (answer 154235).
MORE_DETAILS = "#toggle-button:visible"
MORE_DETAILS_LABEL = re.compile(r"^show more$", re.I)
PAID_PROMOTION_LABEL = re.compile(
    r"^(?:yes,? )?(?:my )?video (?:includes|contains) (?:paid promotion|branded content)\b", re.I)
PAID_PROMOTION_BOX = "#paid-promotion-container [role='checkbox']:visible, #paid-promotion-checkbox:visible"
PAID_PROMOTION_RADIO = (
    "#paid-product-placement-container tp-yt-paper-radio-button:visible, "
    "#paid-product-placement-container [role='radio']:visible"
)
EDIT_SAVE = "#save-button:visible, #save:visible"
# SELECTOR-UNVERIFIED: Studio content list rows, used for the profile re-check and the id fallback
LIST_ROW = "ytcp-video-row"
LIST_TITLE = "#video-title"
LIST_LINK = "a#thumbnail-anchor, a[href*='/video/']"
# VENDOR-VERIFIED from 20 saved Studio upload pages (not from a live upload): the thumbnail control is
# ytcp-thumbnail-uploader inside ytcp-video-custom-still-editor, and its file input is
# <input id="file-loader" hidden type="file" accept="image/jpeg,image/png">. The control is present while the
# video is still uploading. ("#file-loader input" can never match: #file-loader is the input itself.)
THUMB_INPUT = "ytcp-thumbnail-uploader input[type='file'], input#file-loader[type='file']"
# SELECTOR-UNVERIFIED: what the uploader shows once the picture was taken (an img or a background-image)
THUMB_PREVIEW = "ytcp-thumbnail-uploader img, ytcp-thumbnail-uploader [style*='background-image']"
THUMB_PREVIEW_WAIT_MS = 15_000

VIDEO_ID_RE = r"[A-Za-z0-9_-]{11}"
UPLOAD_WAIT_POLLS = 360  # x 5 s = 30 min, same as vendor
PUBLISH_WAIT_SECONDS = 90
PROCESSING_WAIT_SECONDS = 600  # wait this long for Studio to finish processing before Publish, then publish anyway
# Warm-ups wait for the copyright result: 12 of 43 saved pages still said "Checking 0% ... 10 minutes left" at Publish.
CHECKS_WAIT_SECONDS = 1500
PROCESSING_POLL_SECONDS = 5
# The status line read by _upload_progress (PROGRESS_LABELS, VENDOR-VERIFIED) is the same element that says
# "Processing will begin shortly", "Processing up to 90% ...", "Finished processing. Checks complete".


def _id_from_text(text: str) -> str | None:
    """Pull a video id out of a url or a blob of text."""
    for pat in (rf"youtu\.be/({VIDEO_ID_RE})", rf"/shorts/({VIDEO_ID_RE})", rf"watch\?v=({VIDEO_ID_RE})", rf"/video/({VIDEO_ID_RE})"):
        m = re.search(pat, text or "")
        if m:
            return m.group(1)
    return None


# ---- channel guard ----------------------------------------------------------------------------------------------
# One Google login can hold a personal channel and several Brand Channels, and Studio opens whichever is selected.
# Seen live 2026-12-22: after "Switch account" the tab stayed on the personal channel's url with the title "Oops" and
# "Oops, you don't have permission to view this page"; a fresh navigation to Studio landed on the Brand Channel.
CHANNEL_ID_RE = r"UC[A-Za-z0-9_-]+"
PERMISSION_DENIED_RE = re.compile(r"\bdon\W?t have permission to (?:view|access) this page", re.I)
CHANNEL_POLLS = 10  # x 1.5 s: Studio reaches /channel/<id> through client-side redirects
CHANNEL_POLL_MS = 1500


class WrongYouTubeChannelError(StepError):
    """Studio is on another channel, or refuses this one, so nothing was uploaded.

    A StepError: post() reports failed_safe. The text always starts with "wrong YouTube channel" (self-heal treats that
    as a verdict of a safety gate, not as a code fault).
    """

    def __init__(self, expected: str | None, actual: str | None, url: str, permission_denied: bool) -> None:
        self.expected_channel_id = expected
        self.actual_channel_id = actual
        self.url = url
        self.permission_denied = permission_denied
        super().__init__(
            f"wrong YouTube channel: expected {expected or '(no channel_id configured)'}, "
            f"Studio is on {actual or '(no channel)'}, permission denied: {'yes' if permission_denied else 'no'}, "
            f"url={url[:200]}")


def _page_url(page: Any) -> str:
    try:
        url = page.url
    except Exception:
        return ""
    return url if isinstance(url, str) else ""


def studio_channel_id(url: str) -> str | None:
    """The channel id in a Studio url (/channel/UC...), else None. Only the path of a studio.youtube.com url counts,
    never a query string (a sign-in url carries the Studio url in `next=`)."""
    p = urlparse(url or "")
    if (p.hostname or "").lower() != "studio.youtube.com":
        return None
    m = re.match(rf"/channel/({CHANNEL_ID_RE})(?:/|$)", p.path)
    return m.group(1) if m else None


def studio_permission_denied(page: Any) -> bool:
    """True when Studio shows its "Oops, you don't have permission to view this page" screen."""
    if (urlparse(_page_url(page)).hostname or "").lower() != "studio.youtube.com":
        return False
    try:
        title = page.title()
        if isinstance(title, str) and re.match(r"\s*oops\b", title, re.I):
            return True
    except Exception:
        pass
    try:
        body = page.locator("body").inner_text(timeout=3000)
    except Exception:
        return False
    return isinstance(body, str) and bool(PERMISSION_DENIED_RE.search(body))


def _channel_state(page: Any, expected: str | None) -> tuple[bool, str | None, bool]:
    """(ok, active channel id, permission denied) of the page as it is now. Without an expected id every page that is
    not the permission screen is ok."""
    actual = studio_channel_id(_page_url(page))
    denied = studio_permission_denied(page)
    return (not denied and (expected is None or actual == expected)), actual, denied


def _settled_channel_state(page: Any, expected: str | None) -> tuple[bool, str | None, bool]:
    """_channel_state once Studio stopped redirecting: polls until the page is decided or CHANNEL_POLLS is used up."""
    state = _channel_state(page, expected)
    for _ in range(CHANNEL_POLLS):
        ok, actual, denied = state
        if denied or (ok and actual):
            break
        page.wait_for_timeout(CHANNEL_POLL_MS)
        state = _channel_state(page, expected)
    return state


def _goto_studio(page: Any, url: str) -> Any:
    response = None
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=120_000)
    except Exception as e:  # Studio's own redirect can supersede the navigation (seen live); the url check decides
        if "ERR_ABORTED" not in str(e):
            raise
    page.wait_for_timeout(3000)
    return response


def settle_signin_prompt(page: Any, url: str) -> bool:
    """YouTube sometimes sends a signed-in session through its own /signin_prompt page while it renews the cookies and
    leaves it there. When that page itself says the session is signed in, open `url` once more; True when that was done.
    Nothing is typed or clicked, and a session that is signed out is left alone, so ensure_clear still stops on it."""
    if not re.search(r"^https://(www\.)?youtube\.com/signin_prompt\b", _page_url(page), re.I):
        return False
    try:
        signed_in = re.search(r'"LOGGED_IN"\s*:\s*true\b', page.content()) is not None
    except Exception:
        signed_in = False
    if not signed_in:
        return False
    page.wait_for_timeout(5000)
    _goto_studio(page, url)
    return True


def ensure_channel(
    page: Any, expected: str | None, evidence_dir: Path | str | None, *, warmup: bool = False,
) -> None:
    """Channel guard: return only when Studio is on `expected` and not on its permission screen, else raise
    WrongYouTubeChannelError. Runs before anything is uploaded.

    A wrong page gets exactly one recovery: open the expected channel (Studio home when none is configured), check it,
    then open the upload page again and check that too. The general upload page always opens the login's default
    channel, so when it falls back the expected channel's own upload page is opened and checked as the last step.
    With expected=None only the permission screen is an error.
    """
    ok, _actual, _denied = _settled_channel_state(page, expected)
    if ok:
        return
    B.save_evidence(page, evidence_dir, "wrong-channel")
    for url in (f"{STUDIO_URL}/channel/{expected}" if expected else f"{STUDIO_URL}/", UPLOAD_URL):
        response = _goto_studio(page, url)
        if warmup:
            B.ensure_warmup_page(page, "youtube", evidence_dir, "channel-recovery", response)
        else:
            B.ensure_clear(page, "youtube", evidence_dir, "channel-recovery")
        ok, actual, denied = _settled_channel_state(page, expected)
        if not ok and expected and not denied and url == UPLOAD_URL:
            try:
                response = _goto_studio(page, f"{STUDIO_URL}/channel/{expected}/videos/upload?d=ud")
            except Exception:  # noqa: BLE001  # the page did not open: the wrong channel above stays the verdict
                pass
            else:
                if warmup:
                    B.ensure_warmup_page(page, "youtube", evidence_dir, "channel-upload-page", response)
                else:
                    B.ensure_clear(page, "youtube", evidence_dir, "channel-upload-page")
                ok, actual, denied = _settled_channel_state(page, expected)
        if not ok:
            B.save_evidence(page, evidence_dir, "wrong-channel-final")
            raise WrongYouTubeChannelError(expected, actual, _page_url(page), denied)


def _fill_editable(page: Any, selector: str, text: str) -> None:
    """VENDOR-VERIFIED approach: click, select all, delete, fill() in one go, then close any autocomplete overlay."""
    box = page.locator(selector).first
    box.wait_for(state="visible", timeout=30_000)
    B.human_click(page, box)
    B.pause(0.3, 0.9)
    page.keyboard.press("ControlOrMeta+A")
    page.keyboard.press("Delete")
    box.fill(text)
    page.wait_for_timeout(400)
    try:  # blur, then Escape only if an overlay is actually showing (VENDOR-VERIFIED guard)
        page.evaluate("() => { const a = document.activeElement; if (a && a.blur) a.blur(); }")
        if page.locator("tp-yt-iron-dropdown:visible").count() > 0:
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)
    except Exception:
        pass


def _click_if_present(page: Any, selector: str, timeout: int = 4000) -> bool:
    try:
        el = page.locator(selector).first
        el.wait_for(state="visible", timeout=timeout)
        B.human_click(page, el, timeout=timeout)
        return True
    except Exception:
        return False


def _promotion_box(page: Any) -> Any:
    box = page.get_by_role("checkbox", name=PAID_PROMOTION_LABEL).filter(visible=True)
    if box.count() == 0:
        box = page.locator(PAID_PROMOTION_BOX)
    if box.count() == 0:
        box = page.get_by_role("radio", name=PAID_PROMOTION_LABEL).filter(visible=True)
    if box.count() == 0:
        box = page.locator(PAID_PROMOTION_RADIO).filter(has_text=PAID_PROMOTION_LABEL)
    return box


def _paid_promotion_control(page: Any) -> Any:
    box = _promotion_box(page)
    if box.count() == 0:
        more = page.get_by_role("button", name=MORE_DETAILS_LABEL).filter(visible=True)
        if more.count() == 0:
            more = page.locator(MORE_DETAILS).filter(has_text=MORE_DETAILS_LABEL)
        if more.count() == 1:
            B.human_click(page, more, timeout=4000)
            page.wait_for_timeout(600)
        box = _promotion_box(page)
    if box.count() != 1:
        raise StepError("paid promotion checkbox is missing or ambiguous")
    return box


def _checked(box: Any) -> bool:
    aria = box.get_attribute("aria-checked", timeout=3000)
    if aria in ("true", "false"):
        return aria == "true"
    return box.is_checked(timeout=3000)


def set_paid_promotion(page: Any) -> bool:
    """Select the checkbox when needed and read its resulting state."""
    box = _paid_promotion_control(page)
    if not _checked(box):
        B.human_click(page, box, timeout=4000)
        page.wait_for_timeout(600)
    return _checked(box)


def _edit_page(page: Any, url: str, evidence_dir: Path | str | None) -> None:
    _goto_studio(page, url)
    B.ensure_clear(page, "youtube", evidence_dir, "adlabel-edit")
    actual, expected = urlparse(_page_url(page)), urlparse(url)
    if (actual.hostname, actual.path.rstrip("/")) != (expected.hostname, expected.path.rstrip("/")) or studio_permission_denied(page):
        raise StepError("Studio did not open the requested video's edit page")


# Chrome keeps each typed line in its own block and an empty line as a block holding only <br>. innerText counts
# such a line twice, so the lines are read from the elements themselves.
_EDITOR_LINES = r"""root => {
  const lines = [''];
  let state = 'fresh';  // fresh: an empty line is open; content: the line is in use; closed: a block just ended
  const block = el => !['inline', 'inline-block', 'contents', 'none'].includes(getComputedStyle(el).display);
  const walk = node => {
    for (const child of node.childNodes) {
      if (child.nodeType === Node.TEXT_NODE) {
        const kept = getComputedStyle(node).whiteSpace.startsWith('pre') || getComputedStyle(node).whiteSpace === 'break-spaces';
        const text = kept ? child.data : child.data.replace(/[ \t\r\n]+/g, ' ');
        if (!text || (!kept && text === ' ' && state !== 'content')) continue;
        if (state === 'closed') lines.push('');
        lines[lines.length - 1] += text;
        state = 'content';
      } else if (child.nodeName === 'BR') {
        if (state === 'closed') lines.push('');
        if (child === node.lastChild) { state = 'content'; } else { lines.push(''); state = 'fresh'; }
      } else if (child.nodeType === Node.ELEMENT_NODE) {
        if (!block(child)) { walk(child); continue; }
        if (state !== 'fresh') lines.push('');
        state = 'fresh';
        walk(child);
        state = 'closed';
      }
    }
  };
  walk(root);
  return lines.join('\n');
}"""


def _edit_text(page: Any, selector: str) -> str:
    return page.locator(selector).evaluate(_EDITOR_LINES, timeout=8000)


def _editor_text(text: str) -> str:
    """Normalize line endings and the trailing spaces a Studio editor may add."""
    return "\n".join(line.rstrip(" \t") for line in text.replace("\r\n", "\n").split("\n"))


def backfill_paid_promotion(
    page: Any, *, video_id: str, expected_channel_id: str, expected: tuple[str, str],
    add_tag: bool, previous_edit: str | None, before_save: Callable[[str], None],
    evidence_dir: Path | str | None = None,
) -> str | None:
    """Edit one owned video's description and promotion flag. None means the stored text did not match."""
    if not re.fullmatch(VIDEO_ID_RE, video_id) or not re.fullmatch(CHANNEL_ID_RE, expected_channel_id):
        raise StepError("backfill needs a valid video id and channel id")
    _goto_studio(page, STUDIO_URL)
    B.ensure_clear(page, "youtube", evidence_dir, "adlabel-home")
    ok, actual, denied = _settled_channel_state(page, expected_channel_id)
    B.ensure_clear(page, "youtube", evidence_dir, "adlabel-channel")
    switched = False
    initial_actual = actual
    if not ok:
        if denied:
            raise WrongYouTubeChannelError(expected_channel_id, actual, _page_url(page), denied)
        # STUDIO_URL opens the login's default channel; Brand Account profiles need one direct switch.
        _goto_studio(page, f"{STUDIO_URL}/channel/{expected_channel_id}")
        B.ensure_clear(page, "youtube", evidence_dir, "adlabel-channel-recovery")
        ok, actual, denied = _settled_channel_state(page, expected_channel_id)
        if not ok:
            raise WrongYouTubeChannelError(expected_channel_id, actual, _page_url(page), denied)
        switched = True

    url = f"{STUDIO_URL}/video/{video_id}/edit"
    try:
        _edit_page(page, url, evidence_dir)
    except StepError:
        if switched and studio_permission_denied(page):
            raise WrongYouTubeChannelError(expected_channel_id, initial_actual, _page_url(page), True)
        raise
    description, title = _edit_text(page, DESC_BOX), _edit_text(page, TITLE_BOX)
    expected_desc, expected_title = map(_editor_text, expected)
    shown = _editor_text(description)
    if _editor_text(title) != expected_title or (shown != expected_desc and
                                                (previous_edit is None or shown != _editor_text(previous_edit))):
        return None

    desired = description
    if add_tag and not disclosure.holds_tag(description):
        desired = "#ad" + (f" {description}" if description and not description.startswith("\n") else description)
    desired_normal = _editor_text(desired)

    box = _paid_promotion_control(page)
    checked = _checked(box)
    if checked and desired == description:
        return description  # on the server already, including a save completed before an earlier process stopped
    if not checked and not set_paid_promotion(page):
        raise StepError("could not verify the paid promotion checkbox")
    B.ensure_clear(page, "youtube", evidence_dir, "adlabel-promotion")
    if desired != description:
        _fill_editable(page, DESC_BOX, desired)
    if _editor_text(_edit_text(page, DESC_BOX)) != desired_normal or _editor_text(_edit_text(page, TITLE_BOX)) != expected_title:
        raise StepError("description or title did not read back as expected before Save")
    save = page.locator(EDIT_SAVE).first
    save.wait_for(state="visible", timeout=5000)
    B.pause(2.0, 4.0)
    B.ensure_clear(page, "youtube", evidence_dir, "adlabel-save")
    before_save(desired)
    B.human_click(page, save, timeout=5000)
    B.pause(2.0, 4.0)
    B.ensure_clear(page, "youtube", evidence_dir, "adlabel-after-save")
    save.wait_for(state="visible", timeout=5000)
    if save.is_enabled(timeout=5000):
        # Allow the save to settle before reloading. Reload must read the saved server values.
        page.wait_for_timeout(2500)
    _edit_page(page, url, evidence_dir)
    if (_editor_text(_edit_text(page, DESC_BOX)) != desired_normal
            or _editor_text(_edit_text(page, TITLE_BOX)) != expected_title or not _checked(_paid_promotion_control(page))):
        raise StepError("saved description, title or paid promotion flag did not verify")
    return desired


def _upload_progress(page: Any) -> str:
    for sel in PROGRESS_LABELS:
        loc = page.locator(sel).first
        try:
            if loc.count():
                txt = (loc.inner_text() or "").strip()
                if txt:
                    return txt
        except Exception:
            continue
    return ""


def processing_state(status_text: str) -> str:
    """Classify Studio's upload status line: done | processing | uploading | unknown. Total over any string.

    Ordered rules on the lower-cased, whitespace-collapsed text, first match wins (from 40 saved real pages):
    "will begin" is processing (also "Checks will begin when SD processing completes"); "checks complete" and
    "checking" are done (checks start only after processing finished); "processing" with the whole word
    "complete" or "completed" and no time-left phrase is done ("Processing up to HD ... Complete", but not
    "completes"; "upload complete" is ignored here); "finished
    processing" is done; any other "processing" is processing; "uploading" or "upload complete" is uploading.
    """
    t = " ".join(status_text.lower().split()) if isinstance(status_text, str) else ""
    if "will begin" in t:
        return "processing"
    if "checks complete" in t or "checking" in t:
        return "done"
    # "upload complete" is the upload finishing, not processing: ignore it. A time-left phrase means still going.
    rest = t.replace("upload complete", "")
    if ("processing" in rest and re.search(r"\bcomplete(d)?\b", rest)
            and not re.search(r"\b(second|seconds|minute|minutes|hour|hours) left\b", rest)):
        return "done"
    if "finished processing" in t:
        return "done"
    if "processing" in t:
        return "processing"
    if "uploading" in t or "upload complete" in t:
        return "uploading"
    return "unknown"


# Why a warm-up was held back before the Publish click: verdicts on the clip, not faults (warmup.after_failed reads them).
REFUSED_COPYRIGHT = "not published, copyright:"
REFUSED_CHECKS = "not published, Studio's checks are not clean:"
CHECKS_SLOW = "not published, Studio's checks did not finish:"

_BUSY = re.compile(r"\bchecking\b|\bwill begin\b|\bin progress\b|\b(second|minute|hour)s? left\b|\d%")
_FAULT = r"(?:issue|claim|strike|problem|match|restriction)(?:s|es)?\b"
# "no issues found", "no claims, strikes or matches were detected": the whole phrase, so that what is left can be judged
# (", copyright strike" starts something new: "no issues, copyright strike or claim received" is not clean)
_CLEAR = re.compile(rf"\bno (?:(?!{_FAULT})\w+ ){{0,2}}{_FAULT}(?:(?:, (?!copyright (?:strike|claim|match)\b)(?:\w+ )?{_FAULT})*,? (?:or|nor) (?:\w+ )?{_FAULT})?"
                    r"(?: (?:(?:was|were|have been|has been) )?(?:found|detected|received|identified|issued)\b)?")
_NOT_CLEAN = re.compile(rf"\b{_FAULT}|\bblock|\bclaimed\b|\b(?:found|detected|received|identified|removed|muted|violat\w*|copyrighted)\b")
_OTHER = re.compile(r"\bad suitability\b|\bmoneti[sz]|\bcommunity guidelines\b")
_ADS = re.compile(r"\bads?\b|\badvertis")
# words that are no ad suitability result, whatever heading they stand under
_ALARM = re.compile(r"\b(?:strike|violat|remov|block|warning|claim|match|mute|copyrighted)\w*|\bcommunity guidelines\b.*(?:" + _NOT_CLEAN.pattern + ")")
_PLAIN = re.compile(r"(copyright )?checks? complete|copyright:?")
_DOUBT = re.compile(r"\b(no|not|without|if|may|might|could|cannot|can't|couldn't|unable|learn|avoid)\b")
_IF = re.compile(r"\b(?:if|may|might|could(?! not\b)|learn|avoid)\b")  # a condition binds the rest of its sentence
_ASIDE = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")  # a closed bracket: a condition in it binds nothing outside it
_NO = re.compile(r"\b(?:no|not|without|cannot|can['\u2019]t|couldn['\u2019]t|unable|never)\b")  # a denial only its own clause
# (what, what happened to it) pairs that state a claim, in either order
_SAID = (
    (re.compile(r"\b(?:claim|strike|issue|problem|match|content|block)(?:s|es|ed)?\b"),
     re.compile(r"\b(?:found|detected|received|identified)\b")),
    (re.compile(r"\b(?:claim|strike|block|match)(?:s|es)?\b"), re.compile(r"\b(?:issued|applied|added|given)\b")),
    (re.compile(r"\bblocked\b"), re.compile(r"\bblocked\b")),
)
_HEADING = re.compile(r"^\s*(a )?copyright (claim|strike|block|match)(s|es)?\s*$")
_VERB = re.compile(r"\b(?:found|detected|received|identified|issued|applied|added|given)\b")
# a comma, a colon, a bracket, a dash, or an "and" after which a new subject starts ("no ads will run and a strike was")
_CLAUSE_BREAK = re.compile(r"[,:()\[\]]|\s-+\s|[\u2013\u2014]|\band(?= (?:an?|the|this|that|your?|we|it|one)\b)")
# "no penalties, strikes or restrictions were applied": one denial for the whole list (PSR11). A list holds nothing but
# plural things, or nothing but singular ones, that Studio speaks of (by name: "exists" and "helps" end in s too);
# may hold several pairs ("claims or blocks, penalties or strikes");
# joined by "and" or commas alone it needs "were" or "have been" after it. Anything else is no list, so it counts: "no action needed, copyright strike received".
_ADJ = (r"(?:(?!(?:an?|the|this|that|your?|we|it|one|but|if|and|or|nor|was|were|is|are|has|have|had|been|be|will|can|may"
        r"|found|detected|received|identified|issued|applied|added|given)\b)[\w-]+ )?")
_MANY = _ADJ + r"(?:claims|strikes|matches|blocks|issues|problems|restrictions|penalties|warnings|violations|limits|limitations)\b"
_SOME = _ADJ + r"(?:claim|strike|match|block|issue|problem|restriction|penalty|warning)\b"
_LIST = re.compile(rf"\b(?:no|without) (?:{_MANY}(?:(?:, {_MANY})*,? (?:or|nor) {_MANY})+|{_SOME}(?:, {_SOME})*,? (?:or|nor) {_SOME}"
                   rf"|{_MANY}(?:, {_MANY})*(?:,|,? and) {_MANY}(?= (?:were|have been)\b))")
_DENIAL = re.compile(_DOUBT.pattern + r"|\b(?:never|unlike|neither|nor|none)\b|n['\u2019]t\b")


# a verb right after one of these is that one's, not a later strike's: "claim detected", "a match on your video was found"
_TAKEN = re.compile(r"\b(?:claim|issue|problem|match|restriction|block|content|audio|music|material|dispute)(?:s|es)?\b"
                    r"(?:\s+(?:on|in|of|for|to|against|from|by)\s+(?:(?:your|the|this|a|an)\s+)?[\w-]+)?"
                    r"(?:\s+(?:was|were|is|are|being|(?:has|have|had)(?: \w+ly| now| also)? been))?(?:\s+(?:\w+ly|now|also|just))?\s*$")
# what the strike itself is said to be: "strike has not been applied"
_OWN = re.compile(r"strikes?(?:\s+(?:\w+n['\u2019]t|has|have|had|was|were|is|are|be|been|being|will|would|can|may|yet|not|never))*"
                  r"\s+" + _VERB.pattern)


# a line that ends like this goes on in the next one
_UNFINISHED = re.compile(r"\b(?:a|an|the|your|this|that|any|no|not|nor|or|and|of|for|with|without|about|as|than|to|if|never"
                         r"|avoid|unable|cannot|can['\u2019]t|couldn['\u2019]t|may|might|could|be|is|are|was|were)[,:]?$"
                         r"|(?:\b(?:no|not|never|without|unable)\b|n['\u2019]t\b).*(?:\b(?:receive[d]?|issued|given|added"
                         r"|applied|get|got|been|considered)|[,:])$")
# a line that takes back the heading above it: "No", "None", "No strikes found", "Not applied"
_TAKES_BACK = re.compile(r"(?:no|none|never|not|n/a|0)(?: (?:one|yet|so far|was|were|has been|have been|applied|applicable"
                         r"|issued|found|detected|received|given|added|(?:copyright )?(?:strikes?|claims?|issues?)))*[.!]?"
                         r"|(?:no|none)\s*[,:(\u2013\u2014-].*")


def _without_lists(part: str) -> str:
    """The sentence with every denied list as one denied thing, so that no part of the list is read without its "no"."""
    return _LIST.sub("no items", part)


def _strike_heading(status_text: str) -> bool:
    """A line of its own that reads "Copyright strike" is that heading, whatever follows. Not when it only ends an
    unfinished sentence ("this is not a / copyright strike") or the next line takes it back ("None")."""
    lines = [line.strip() for line in re.split(r"\n|;\s", status_text.lower()) if line.strip()]
    return any(re.fullmatch(r"copyright strikes?[.!]?", line)
               and not (i and _UNFINISHED.search(lines[i - 1]))
               and not _TAKES_BACK.fullmatch(" ".join(lines[i + 1:i + 2]))
               for i, line in enumerate(lines))


def _conditional(sentence: str, end: int) -> bool:
    """A condition stands before `end`; one inside a closed bracket ("learn more") says nothing about what follows it."""
    return bool(_IF.search(_ASIDE.sub(lambda m: " " * len(m[0]), sentence[:end])))


def _states_strike(part: str) -> bool:
    """The sentence states a strike: the bare heading, or "strike" with a verb that follows it, or stands before it in
    the same clause and is not a claim's or another thing's, and no doubt or denial from the start of that clause up to
    the later of the two, nor a condition anywhere before that. A strike that is itself said not to be there is none."""
    for sentence in re.split(r"[!?]+", _without_lists(part)):
        if "strike" in sentence and _HEADING.search(sentence):
            return True
        for strike in re.finditer("strike", sentence):
            own = _OWN.match(sentence, strike.start())
            if own and _DENIAL.search(own.group()):
                continue
            start = max((b.end() for b in _CLAUSE_BREAK.finditer(sentence, 0, strike.start())), default=0)
            ends = [verb.end() for verb in [_VERB.search(sentence, strike.end())] if verb]
            if any(not _TAKEN.search(sentence, start, verb.start())
                   for verb in _VERB.finditer(sentence, start, strike.start())):
                ends.append(strike.end())
            if any(not (_conditional(sentence, end) or _DENIAL.search(sentence[start:end])) for end in ends):
                return True
    return False


def _clause(sentence: str, word: re.Match[str]) -> tuple[int, int]:
    """(start, end) of the clause the word stands in."""
    start = max((b.end() for b in _CLAUSE_BREAK.finditer(sentence, 0, word.start())), default=0)
    after = _CLAUSE_BREAK.search(sentence, word.end())
    return start, after.start() if after else len(sentence)


def _states_claim(part: str) -> bool:
    """The sentence states a claim, block or match. A condition or a running check before the end of the statement takes
    it away ("if a claim is found"), a denial only from the clause it stands in: "claim found, learn more" and "not
    published, you received a claim" are claims."""
    for sentence in re.split(r"[!?]+", _without_lists(part)):
        if _HEADING.search(sentence):
            return True
        for things, happened in _SAID:
            for thing in things.finditer(sentence):
                for verb in happened.finditer(sentence):
                    end = max(thing.end(), verb.end())
                    if _conditional(sentence, end) or _BUSY.search(sentence[:end]):
                        continue
                    if not any(_NO.search(sentence, start, min(stop, end))
                               for start, stop in (_clause(sentence, thing), _clause(sentence, verb))):
                        return True
    return False


def _copyright_parts(status_text: Any) -> list[tuple[str, str]]:
    """(topic, sentence) of a status text. The topic is copyright, other (ad suitability and the like) or "" when no
    heading was seen yet; a sentence without a topic of its own belongs to the heading before it."""
    t = " ".join(status_text.lower().split()) if isinstance(status_text, str) else ""
    out, topic = [], ""
    for part in re.split(r"[.;|]+(?:\s+|$)|(?=\bad suitability\b)", t):
        if "copyright" in part:
            topic = "copyright"
        elif _OTHER.search(part):
            topic = "other"
        if part.strip():
            out.append((topic, part))
    return out


def _by_line(status_text: str) -> str:
    """The text with a full stop where a line ends a sentence: the line is not unfinished, and the next one starts with a
    capital and does not take it back."""
    lines = [line.strip() for line in status_text.splitlines() if line.strip()]
    return " ".join(
        line + "." if after[:1].isupper() and not re.search(r"[.!?,:;]$", line) and not _UNFINISHED.search(line.lower())
        and not _TAKES_BACK.fullmatch(after.lower()) else line
        for line, after in zip(lines, [*lines[1:], ""]))


def _claim_parts(status_text: Any) -> list[tuple[str, str]]:
    """The sentences to look for a claim or strike in: of the joined text, and once more with a sentence ending where a
    line does, so a "not" or "if" of one line does not reach the next. A bare heading counts only in the first reading
    (a strike heading on a line of its own: `_strike_heading`)."""
    by_line = _by_line(status_text) if isinstance(status_text, str) else ""
    return _copyright_parts(status_text) + [(t, p) for t, p in _copyright_parts(by_line) if not _HEADING.search(p)]


def _elsewhere(part: str) -> bool:
    """A sentence under another heading is clearly about that: it names it, speaks of ads or is itself a clean result, and
    it holds no word of a claim, block or strike."""
    return not _ALARM.search(part) and bool(_OTHER.search(part) or _ADS.search(part) or "[clear]" in part or _PLAIN.fullmatch(part.strip()))


def copyright_result(status_text: Any) -> str:
    """What Studio says about copyright alone: clean | claim | checking | unknown. Total over any string.

    43 saved real pages hold only "Checks complete. No issues found.", "Checking N% ... N minutes left", "Processing ...",
    "Upload complete ..." and, beside the status line, "Copyright check complete", "No issues found" and "Checking for
    copyright issues". No page with a claim was ever saved, so its wording is SELECTOR-UNVERIFIED: a text that does not
    plainly say one or the other is unknown, which is neither clean nor a claim. Clean needs every sentence that is not
    clearly about something else to be clean, wherever it stands; a check that runs anywhere means checking. A text
    that already carries its verdict (see `_refusal`) keeps it."""
    tags = _tags(status_text)
    if tags:
        return "claim" if tags - {""} else "unknown"
    if isinstance(status_text, str) and _strike_heading(status_text):
        return "claim"
    parts = [(topic, _CLEAR.sub(" [clear] ", p)) for topic, p in _copyright_parts(status_text)]
    mine = [p for topic, p in parts if topic != "other" or not _elsewhere(p)]
    if any(topic == "copyright" and _states_claim(_CLEAR.sub(" [clear] ", _without_lists(p))) for topic, p in _claim_parts(status_text)):
        return "claim"
    if any(_BUSY.search(p) for _topic, p in parts):
        return "checking"
    rest = [p for p in mine if "[clear]" not in p and not _PLAIN.fullmatch(p.strip())]
    if any(_NOT_CLEAN.search(p) or _ALARM.search(p) or re.search(r"\b(but|except|however)\b", p) for p in mine):
        return "unknown"
    if any("[clear]" in p for p in mine) and not rest and any("complete" in p or topic == "copyright" for topic, p in parts):
        return "clean"
    return "unknown"


def copyright_notice(status_text: Any) -> bool:
    """The text reports a copyright claim, strike or block."""
    return copyright_result(status_text) == "claim"


def copyright_strike(status_text: Any) -> bool:
    tags = _tags(status_text)
    if tags:
        return "strike" in tags
    return copyright_notice(status_text) and (_strike_heading(status_text) or any(
        topic == "copyright" and _states_strike(_CLEAR.sub(" ", _without_lists(p))) for topic, p in _claim_parts(status_text)))


# A verdict is made once, on Studio's whole text with its lines, and written into what is stored.
_TAG = re.compile(r"\[(?:copyright (claim|strike)|no copyright claim)\]")


def _tags(text: Any) -> set[str]:
    """The verdicts written into a stored text: "claim", "strike", "" for no claim. Empty when none is written."""
    return {m[1] or "" for m in _TAG.finditer(text)} if isinstance(text, str) else set()


def tagged(verdict: str, text: str) -> str:
    return f"[copyright {verdict}] {text}"


# The joined lines of a heading "Copyright strike" and the line after it, in text stored by the version before the tags.
_JOINED_HEADING = re.compile(r"Copyright strikes? (?!No|None|Not|Never)(?=[A-Z])")


def stored_verdict(error: str | None) -> str:
    """"", "claim" or "strike" for a post's stored error or one of its notes. A refusal saved by the version before the
    tags has lost Studio's lines and all after 200 characters: whatever it can still mean counts."""
    text = error or ""
    prefix = next((p for p in (REFUSED_COPYRIGHT, REFUSED_CHECKS, CHECKS_SLOW) if text.startswith(p)), "")
    rest = text.removeprefix(prefix).strip()
    if prefix and not _tags(rest):
        if prefix == REFUSED_COPYRIGHT:
            if len(rest) >= 200 or any(  # cut off; or the reading of that version, which stored this very text
                    topic == "copyright" and "strike" in (left := _CLEAR.sub(" ", p)) and not _DOUBT.search(left)
                    for topic, p in _copyright_parts(rest)):
                return "strike"
        elif any(not _UNFINISHED.search(rest[:m.start()].lower().rstrip()) for m in _JOINED_HEADING.finditer(rest)):
            return "strike"
    if not (prefix == REFUSED_COPYRIGHT or copyright_notice(rest)):
        return ""
    return "strike" if copyright_strike(rest) else "claim"


def _refusal(prefix: str, status_text: str) -> StepError:
    """What post() stores when a warm-up is held back: one line, cut short, so the verdict on the whole text goes first."""
    line = " ".join(status_text.split())[:200]
    if copyright_notice(status_text):
        line = tagged("strike" if copyright_strike(status_text) else "claim", line)
    elif stored_verdict(f"{prefix} {line}"):  # cut or joined it would read as a claim, which the whole text is not
        line = f"[no copyright claim] {line}"
    return StepError(f"{prefix} {line}")


def wait_processing(
    page: Any,
    evidence_dir: Path | str | None,
    *,
    limit_seconds: float = PROCESSING_WAIT_SECONDS,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    read_status: Callable[[Any], str] | None = None,
) -> list[str]:
    """Wait until the status line reads "done" or the limit passes. Returns the notes it produced.

    Notes: always "processing at publish: <state>", plus exactly one "published before processing finished
    (<state>)" when the limit passed first (a status that stays "unknown" the whole wait ends this way too).
    With "done" on the first reading there is no sleep call. clock (seconds), sleep (seconds) and
    read_status(page) -> str are injectable. A reading that raises counts as "unknown" for that poll.
    """
    clock = clock or time.monotonic
    read = read_status or _upload_progress
    if sleep is None:
        def sleep(seconds: float) -> None:  # noqa: E306
            page.wait_for_timeout(int(seconds * 1000))

    def state_now() -> str:
        try:
            return processing_state(read(page))
        except Exception:  # noqa: BLE001  a failed reading never aborts the upload
            return "unknown"

    start = clock()
    state = state_now()
    notes: list[str] = []
    while state != "done":
        if clock() - start >= limit_seconds:
            notes.append(f"published before processing finished ({state})")
            break
        B.ensure_clear(page, "youtube", evidence_dir, "processing-wait")
        sleep(PROCESSING_POLL_SECONDS)
        state = state_now()
    notes.append(f"processing at publish: {state}")
    return notes


_SAYS_CHECKED = re.compile(r"\bchecks? completed?\b")  # "Checks complete" and "Copyright check complete" alike
_RUNS = re.compile(r"\brunning\b|\bpending\b|(?:\bnot|n['\u2019]t) (?:\w+ )?(?:(?:yet|been) )*(?:finished|completed?)\b"
                   r"|\b(?:incomplete|unfinished)\b")


def _check_runs(text: str) -> bool:
    """A sentence about a check says that it is not over, in words _BUSY does not know."""
    return "still running" in text or any(
        "check" in part and _RUNS.search(part) for part in re.split(r"[.;|!?]+(?:\s+|$)", text))


def wait_clean_checks(page: Any, evidence_dir: Path | str | None, *, limit_seconds: float = CHECKS_WAIT_SECONDS,
                      clock: Callable[[], float] | None = None, sleep: Callable[[float], None] | None = None) -> None:
    """For a warm-up: return only once Studio's checks are complete and the copyright result is clean. Any other end of
    the checks, or none within the limit, raises StepError before the Publish click: the video stays an unpublished draft."""
    clock = clock or time.monotonic
    start = clock()
    while True:
        status = _upload_progress(page)  # judged with its lines and at its full length
        text = " ".join(status.split()).lower()
        result = copyright_result(status)
        if result == "claim":
            B.save_evidence(page, evidence_dir, "copyright-notice")
            raise _refusal(REFUSED_COPYRIGHT, status)
        if _SAYS_CHECKED.search(text) and result != "checking" and not _check_runs(text):
            if result == "clean":
                return
            B.save_evidence(page, evidence_dir, "checks-not-clean")
            raise _refusal(REFUSED_CHECKS, status)
        if clock() - start >= limit_seconds:
            B.save_evidence(page, evidence_dir, "checks-timeout")
            raise _refusal(CHECKS_SLOW, status)
        B.ensure_clear(page, "youtube", evidence_dir, "checks-wait")
        if sleep is None:
            page.wait_for_timeout(int(PROCESSING_POLL_SECONDS * 1000))
        else:
            sleep(PROCESSING_POLL_SECONDS)


def _wait_upload_complete(page: Any, evidence_dir: Path | str | None) -> None:
    """Wait until the web upload actually finishes (VENDOR-VERIFIED: publishing early kills the upload).

    Unlike the vendor, a 30 minute timeout is an error, not a "try anyway".
    """
    for _ in range(UPLOAD_WAIT_POLLS):
        txt = _upload_progress(page)
        if txt and any(w.lower() in txt.lower() for w in PROGRESS_DONE_WORDS):
            return
        B.ensure_clear(page, "youtube", evidence_dir, "upload-wait")
        page.wait_for_timeout(5000)
    B.save_evidence(page, evidence_dir, "upload-timeout")
    raise StepError("upload did not reach processing state within 30 minutes")


def _scan_dialog_for_id(page: Any) -> str | None:
    try:
        links = page.locator(f"{DIALOG_LINK}, {PUBLISHED_LINK}")
        for i in range(min(links.count(), 8)):
            href = links.nth(i).get_attribute("href") or ""
            vid = _id_from_text(href)
            if vid:
                return vid
    except Exception:
        pass
    return None


def _older_ids(page: Any) -> set[str]:
    """Ids of the channel's older videos, listed on the Studio page behind the upload dialog."""
    out: set[str] = set()
    try:
        links = page.locator(OLDER_VIDEO_LINK)
        for i in range(min(links.count(), 60)):
            vid = _id_from_text(links.nth(i).get_attribute("href") or "")
            if vid:
                out.add(vid)
    except Exception:
        pass
    return out


def _new_video_id(page: Any, responses: list[Any]) -> str | None:
    """The id of the video being uploaded. The link in the dialog decides; Studio's responses also name older videos
    (seen live 2026-12-22: a new Short was recorded under the link of that morning's one), so they come second and never
    with an id that is listed behind the dialog."""
    vid = _scan_dialog_for_id(page)
    if vid:
        return vid
    vid = _id_from_responses(responses)
    return vid if vid and vid not in _older_ids(page) else None


def _id_from_responses(responses: list[Any]) -> str | None:
    """SELECTOR-UNVERIFIED: Studio's createvideo style JSON responses carry a videoId field."""
    for r in list(responses):
        try:
            body = r.text()
        except Exception:
            continue
        m = re.search(rf'"videoId"\s*:\s*"({VIDEO_ID_RE})"', body)
        if m:
            return m.group(1)
    return None


def _studio_list_find(page: Any, title: str, evidence_dir: Path | str | None, expected: str | None = None,
                      known: Collection[str] = ()) -> str | None:
    """SELECTOR-UNVERIFIED: open Studio, go to the content list, return the id of the one row whose whole title
    matches. Ids in `known` belong to other posts and are passed over; two matches are no answer (EC7). With an expected
    channel only that channel's list is read."""
    home = f"{STUDIO_URL}/channel/{expected}" if expected else STUDIO_URL
    page.goto(home, wait_until="domcontentloaded", timeout=120_000)
    page.wait_for_timeout(3000)
    settle_signin_prompt(page, home)
    B.ensure_clear(page, "youtube", evidence_dir, "studio-home")
    m = re.search(r"/channel/([A-Za-z0-9_-]+)", page.url)
    if not m or (expected and m.group(1) != expected):
        return None
    page.goto(f"{STUDIO_URL}/channel/{m.group(1)}/videos/upload", wait_until="domcontentloaded", timeout=120_000)
    page.wait_for_timeout(4000)
    B.ensure_clear(page, "youtube", evidence_dir, "studio-list")
    found: list[str | None] = []
    rows = page.locator(LIST_ROW)
    for i in range(min(rows.count(), 10)):
        row = rows.nth(i)
        try:
            if not captions.shows(row.locator(LIST_TITLE).first.inner_text(), title):
                continue
            vid = _id_from_text(row.locator(LIST_LINK).first.get_attribute("href") or "")
            if vid not in known and vid not in found:
                found.append(vid)
        except Exception:
            continue
    if len(found) == 1 and found[0]:
        return found[0]
    B.save_evidence(page, evidence_dir, "list-several" if found else "list-no-match")
    return None


def upload_short(
    ctx: Any,
    page: Any,
    *,
    video: Path,
    title: str,
    description: str,
    cover: Path | None,
    evidence_dir: Path | str | None,
    mark_unknown: Callable[[], None],
    altered_content: bool = False,
    clean_checks_only: bool = False,
    expected_channel_id: str | None = None,
    known: Collection[str] = (),
    processing_wait_seconds: float = PROCESSING_WAIT_SECONDS,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    paid_promotion: Callable[[bool], None] | None = None,
) -> Outcome:
    """Drive the Studio upload. mark_unknown() is called once, right before the Publish (Done) click.

    Publish waits for Studio to finish processing (up to processing_wait_seconds, injectable clock and sleep).
    Notes carry the cover result and the processing state at the Publish click. clean_checks_only (warm-ups) publishes
    only after Studio's own checks found no issue (wait_clean_checks).
    """
    notes: list[str] = []
    responses: list[Any] = []

    def on_response(resp: Any) -> None:
        try:
            u = resp.url
            if "youtube.com" in u and ("/youtubei/v1/upload" in u or "createvideo" in u.lower()) and resp.request.method == "POST":
                responses.append(resp)  # SELECTOR-UNVERIFIED endpoint names
        except Exception:
            pass

    page.on("response", on_response)
    try:
        response = page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=120_000)
        page.wait_for_timeout(3000)
        if clean_checks_only:
            B.ensure_warmup_page(page, "youtube", evidence_dir, "upload-entry", response)
            ensure_channel(page, expected_channel_id, evidence_dir, warmup=True)
        else:
            settle_signin_prompt(page, UPLOAD_URL)
            B.ensure_clear(page, "youtube", evidence_dir, "upload-entry")
            ensure_channel(page, expected_channel_id, evidence_dir)
        B.save_evidence(page, evidence_dir, "upload-entry")
        B.presence(page, 8, 25)

        file_input = page.locator('input[type="file"]').first  # VENDOR-VERIFIED
        file_input.wait_for(state="attached", timeout=60_000)
        ok, actual, denied = _channel_state(page, expected_channel_id)  # last look: the next line starts the upload
        if not ok:
            B.save_evidence(page, evidence_dir, "wrong-channel-before-upload")
            raise WrongYouTubeChannelError(expected_channel_id, actual, _page_url(page), denied)
        file_input.set_input_files(str(video.resolve()))
        page.locator("#title-textarea").wait_for(state="visible", timeout=120_000)  # VENDOR-VERIFIED
        B.ensure_clear(page, "youtube", evidence_dir, "details")

        B.pause(1.0, 3.0)
        _fill_editable(page, TITLE_BOX, title)
        if description.strip():
            B.pause(0.8, 2.0)
            _fill_editable(page, DESC_BOX, description)
        B.save_evidence(page, evidence_dir, "details-filled")

        if cover is None:
            notes.append("no cover")
        elif not cover.exists():
            notes.append("cover skipped: file missing")
        else:
            try:
                tin = page.locator(THUMB_INPUT).first
                tin.wait_for(state="attached", timeout=8000)
                tin.set_input_files(str(cover.resolve()))
                try:
                    page.locator(THUMB_PREVIEW).first.wait_for(state="attached", timeout=THUMB_PREVIEW_WAIT_MS)
                    notes.append("cover sent")
                except Exception:  # noqa: BLE001  no preview shown: the picture may not have been taken
                    notes.append("cover skipped: no preview")
            except Exception as e:  # noqa: BLE001  a cover problem never blocks the post
                notes.append(f"cover skipped: {type(e).__name__}")

        # Audience: "not made for kids" is required. VENDOR-VERIFIED name, text fallback SELECTOR-UNVERIFIED.
        if not _click_if_present(page, NOT_FOR_KIDS, 10_000):
            if not _click_if_present(page, "tp-yt-paper-radio-button:has-text('No, it'), tp-yt-paper-radio-button:has-text('not made for kids')", 6000):
                B.save_evidence(page, evidence_dir, "kids-radio-missing")
                raise StepError("could not select 'not made for kids'")
        # Altered content disclosure may be asked on newer Studio builds. Default answer is No; see accounts config.
        if page.locator(ALTERED_NO).count() > 0 and not altered_content:
            _click_if_present(page, ALTERED_NO, 3000)
        elif altered_content:
            _click_if_present(page, ALTERED_NO.replace("_NO", "_YES"), 3000)  # SELECTOR-UNVERIFIED

        if paid_promotion is not None:
            try:
                checked = set_paid_promotion(page)
            except Exception:  # noqa: BLE001  missing or changed control: keep the upload and queue the edit
                checked = False
            paid_promotion(checked)
            if not checked:
                notes.append("paid promotion not verified, queued for backfill")

        # Next x3 to the visibility step (VENDOR-VERIFIED loop, up to 5 clicks).
        for _ in range(5):
            vis = page.locator(PUBLIC_RADIO)
            if vis.count() and vis.first.is_visible():
                break
            B.ensure_clear(page, "youtube", evidence_dir, "wizard")
            if not _click_if_present(page, NEXT_BTN, 6000):
                page.wait_for_timeout(1200)
            B.pause(0.8, 2.0)
        if not (page.locator(PUBLIC_RADIO).count() and page.locator(PUBLIC_RADIO).first.is_visible()):
            B.save_evidence(page, evidence_dir, "visibility-step-missing")
            raise StepError("never reached the visibility step")
        if not _click_if_present(page, PUBLIC_RADIO, 10_000):
            raise StepError("could not select Public")

        _wait_upload_complete(page, evidence_dir)
        notes.extend(wait_processing(
            page, evidence_dir, limit_seconds=processing_wait_seconds, clock=clock, sleep=sleep))
        if clean_checks_only:
            wait_clean_checks(page, evidence_dir, clock=clock, sleep=sleep)

        video_id = _new_video_id(page, responses)
        if not video_id:
            notes.append("video id not seen before publish, will look again after")
        B.save_evidence(page, evidence_dir, "before-publish")
        if clean_checks_only:
            B.ensure_warmup_page(page, "youtube", evidence_dir, "before-publish")
        else:
            B.ensure_clear(page, "youtube", evidence_dir, "before-publish")
        B.pause(2.0, 5.0)

        done = page.locator(DONE_BTN).first
        try:
            done.wait_for(state="visible", timeout=15_000)
        except Exception:
            B.save_evidence(page, evidence_dir, "done-missing")
            raise StepError("publish button not found")

        # Point of no return.
        marked = False

        def before_click() -> None:
            nonlocal marked
            mark_unknown()
            marked = True

        try:
            B.human_click(page, done, timeout=15_000, before_click=before_click)
        except Exception as e:  # noqa: BLE001
            if not marked:
                raise StepError(str(e)) from e
            raise ShareUnknown(f"publish click raised {type(e).__name__}", e)

        try:
            end = time.monotonic() + PUBLISH_WAIT_SECONDS
            while time.monotonic() < end:
                page.wait_for_timeout(1500)
                video_id = _scan_dialog_for_id(page) or video_id or _new_video_id(page, responses)
                if video_id and page.locator(CLOSE_BTN).count():
                    break
            B.save_evidence(page, evidence_dir, "published-dialog")
            blk = B.detect_block(page, "youtube")
            if blk and not video_id:
                raise ShareUnknown(f"no id and page shows {blk.kind}", BlockedError(blk.kind, blk.detail))
            _click_if_present(page, CLOSE_BTN, 5000)
            if not video_id:
                video_id = _studio_list_find(page, title, evidence_dir, expected_channel_id, known)
        except ShareUnknown:
            raise
        except Exception as e:  # noqa: BLE001
            if not video_id:
                raise ShareUnknown(f"after publish: {type(e).__name__}: {e}", e)
        if not video_id:
            raise ShareUnknown("publish clicked but no video id found")
        return Outcome(post_url=f"https://www.youtube.com/shorts/{video_id}", post_id=video_id, notes=notes)
    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass


def find_recent_post(ctx: Any, page: Any, *, title: str, evidence_dir: Path | str | None,
                     expected_channel_id: str | None = None, known: Collection[str] = ()) -> str | None:
    """Profile re-check: return the video id of a Studio list row matching the title, else None. Never uploads."""
    return _studio_list_find(page, title, evidence_dir, expected_channel_id, known)


def check_short(video_id: str, *, client: Any | None = None) -> bool | None:
    """Logged-out check that /shorts/<id> does not redirect to /watch.

    True: stays on /shorts/ (is a Short). False: redirected to /watch (regular video).
    None: could not tell (network error, consent wall, 4xx). The redirect behaviour is UNVERIFIED for fresh
    uploads; it was checked once against a known regular video during development.
    """
    import httpx

    url = f"https://www.youtube.com/shorts/{video_id}"
    own = client is None
    c = client or httpx.Client(timeout=20, follow_redirects=False, headers={"Accept-Language": "en-US,en;q=0.9"})
    try:
        r = c.get(url)
        if r.status_code == 200:
            return True
        if r.is_redirect:
            loc = r.headers.get("location", "")
            if "/watch" in loc:
                return False
            return None
        return None
    except Exception:
        return None
    finally:
        if own:
            c.close()
