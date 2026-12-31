"""Content Rewards submission through the owner's logged-in marketplace browser profile.

Known from public sources (research/campaigns.md, https://contentrewards.com/faqs, terms 7.11 and 7.12):
  * after joining a campaign you submit the post link in the app
  * the link must be submitted within 30 MINUTES of publishing, older posts cannot be submitted
  * one post goes to one campaign only; a rejected post cannot be resubmitted

The submission form itself is behind login and was NEVER seen by us. Every selector below is
SELECTOR-UNVERIFIED and written as role/label/placeholder locators so it has the best chance to survive.
First live run on Windows: open the campaign page in the marketplace profile and fix the locators here.

Profile: cfg.settings["marketplace_profile_dir"] if set in accounts.yaml settings, else
$AUTOCLIP_HOME/profiles/marketplace_contentrewards. The owner logs in by hand in that profile once.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from autoclip import campaignstatus, joinpolicy
from autoclip.post import browser as B
from autoclip.post.browser import BlockedError, ShareUnknown, StepError
from autoclip.types import Submission

from . import window

ACCOUNT_KEY = "marketplace:contentrewards"

# SELECTOR-UNVERIFIED everything below
LOGGED_OUT_LINK = 'a[href^="/login"]'
OPEN_FORM_BUTTON = re.compile(r"submit|add (a )?(clip|post|link)|new (clip|post|submission)", re.I)
URL_INPUT = (
    'input[type="url"], input[placeholder*="link" i], input[placeholder*="url" i], '
    'input[name*="url" i], input[name*="link" i], input[aria-label*="link" i], input[aria-label*="url" i]'
)
CONFIRM_BUTTON = re.compile(r"^(submit|send|add|confirm|submit (clip|post|link))$", re.I)
SUCCESS_TEXT = re.compile(r"submitted|pending review|under review|awaiting review|sent for review|thanks", re.I)
ERROR_TEXT = re.compile(r"already submitted|too old|older than|not eligible|invalid (link|url)|not connected|connect your|something went wrong|failed", re.I)
CHECKBOX = 'input[type="checkbox"], [role="checkbox"]'
ACCEPT_LABEL = re.compile(r"read the requirements|accept|agree|terms|rules", re.I)
CONFIRM_ENABLED_WAIT_S = 20.0
CONFIRM_WAIT_S = 45.0
FORM_BOUNDARY = '[role="dialog"], [aria-modal="true"], form'


# A music campaign refuses a clip that was not made with one of its approved sounds (live evidence 2026-12-06). The bot
# cannot attach a sound, so this refusal is final for the post and remembered for the campaign (kv requires_sound:<id>).
SOUND_REFUSAL = re.compile(r"requires? one of its approved sounds|repost using a required sound", re.I)
SOUND_REASON = "submit form still open after submit: required sound missing"
SOUND_DETAIL = "required sound missing: the campaign only accepts its approved sounds"


SOUND_PAGE_REASON = "required sound missing (campaign page)"
_MUST_USE_PROVIDED = re.compile(r'\\*"mustUseProvided\\*"\s*:\s*true')  # plain or escaped inside a script string
_RULE_GROUP = re.compile(r'\\*"(sound|source)\\*"\s*:\s*\{')  # the rules object holds one mustUseProvided for each
_MUST_USE_TEXT = re.compile(r"you must use one of these sounds", re.I)


def page_requires_sound(page: Any) -> bool:
    """True when the campaign page itself says clips must use one of its approved sounds: the embedded JSON has
    "mustUseProvided":true in its sound rules (the same key in its source rules is about the footage), or the visible
    text says "You must use one of these sounds". Never raises."""
    try:
        content = str(page.content() or "")
        for m in _MUST_USE_PROVIDED.finditer(content):
            groups = _RULE_GROUP.findall(content, max(0, m.start() - 4000), m.start())
            if not groups or groups[-1] == "sound":  # "source" only says: use the provided footage
                return True
    except Exception:
        pass
    try:
        return bool(_MUST_USE_TEXT.search(_body_text(page)))
    except Exception:
        return False


class SubmitNotAccepted(StepError):
    """The submit form was still open after the press: the site did not take the link. Definite and retryable
    (a StepError, never ShareUnknown); submit_post drops the provisional 'unknown' row so the retry schedule applies."""


class CampaignPaused(StepError):
    """A disabled or absent submit control and visible evidence that the campaign has stopped taking clips."""

    text: str = ""


# The site refuses a clip from an account that was not connected by signing in with the platform (live evidence
# 2026-12-13): the form stays open, shows a red sentence and its primary control turns into an "Open Settings" link.
# The refusal is final for the post and flags the account (kv cr_connect_needed:<account_id>). The bot never clicks
# that link and never opens the settings page.
CONNECT_REFUSAL = re.compile(r"requires your (instagram|tiktok|youtube) account to be connected", re.I)
CONNECT_REF = "account not connected on Content Rewards"
CONNECT_LINK_FALLBACK = "the submit button became an Open Settings link (connect the account in Settings)"
_CONNECT_LINK_JS = """root => Array.from(root.querySelectorAll('a[href]')).some(a => {
  const h = a.getAttribute('href') || '';
  return h.startsWith('/c/settings') && h.includes('connect=1');
})"""


class AccountNotConnected(SubmitNotAccepted):
    """Content Rewards refused the clip because the account is not connected. `platform` is the one the site names
    (else the post's own), `site_message` the site's sentence."""

    platform: str = ""


# ---- "Before you submit" rules gate (live evidence 2026-12-04, owner approved 2026-12-05) -------------------------
RULES_HEADING = re.compile(r"before you submit", re.I)
HOLD_BUTTON = re.compile(r"hold to confirm", re.I)
RULES_MODAL_WAIT_MS = 5_000
HOLD_FIRST_S = 8.0
HOLD_SECOND_S = 12.0
HOLD_POLL_MS = 250
RULES_MIN_CHARS = 40


class RulesGateStop(Exception):
    """The rules gate ended the submit without pressing anything it should not have. `retry` False means the rules
    check refused (never retried automatically); True means the hold did not confirm (the normal schedule retries)."""

    def __init__(self, reason: str, *, retry: bool) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry = retry


@dataclass
class RulesCtx:
    """What the gate needs from the caller and hands back to it. All optional so _drive still works without them."""

    cfg: Any = None
    post_id: Any = None
    campaign: Any = None
    clip: Any = None
    rules_text: str = ""
    intake_opened: Callable[[], None] | None = None


def _g(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _norm_tag(raw: Any, prefix: str) -> str:
    return str(raw or "").strip().lstrip(prefix).lower()


def rules_allow(rules_text: str, clip: Any, campaign: Any) -> tuple[bool, str]:
    """Does this clip pass the campaign rules shown in the "Before you submit" modal? (allowed, reason).

    Reuses the project's brief checks (scout.scoring: the gambling and adult, UGC, geo or language and forbidden edit
    gates, with their negation handling, and clip.parse_brief_limits for lengths) on the modal text, then checks the
    clip against the campaign (banned hashtags, required tags and mentions). Text under 40 characters is refused.
    Anything this cannot read from the text (rules it has no pattern for) is NOT detected; see the report.
    """
    from autoclip.clip import parse_brief_limits
    from autoclip.compliance import holds_disclosure
    from autoclip.config import BANNED_HASHTAGS, DISCLOSURE_TAGS
    from autoclip.scout import scoring as S

    text = (rules_text or "").strip()
    if len(text) < RULES_MIN_CHARS:
        return False, "rules text unreadable"

    bad = S._matches(S.GAMBLING_ADULT_PATTERNS, text, skip_negated=True)
    if bad:
        return False, f"rules mention gambling or adult content ({bad[0].lower()})"
    ugc = S._matches(S.UGC_PATTERNS, text, skip_negated=True)
    if ugc:
        return False, f"rules ask for UGC, not clipping ({ugc[0].lower()})"
    geo = S.geo_language_hits("", text)
    if geo:
        return False, f"rules target another country or language ({geo[0]})"
    edits = S.forbidden_edit_hits(text, S.FORBIDDEN_EDIT_PATTERNS)
    if edits:
        return False, f"rules forbid the edits our clips need ({edits[0].lower()})"

    if clip is not None:
        lo, hi = parse_brief_limits(text)
        try:
            dur = float(_g(clip, "duration_s", 0.0) or 0.0)
        except (TypeError, ValueError):
            dur = 0.0
        if dur > 0:
            if hi is not None and dur > hi + 0.5:
                return False, f"clip is {dur:.0f}s, rules allow at most {hi:.0f}s"
            if lo is not None and dur < lo - 0.5:
                return False, f"clip is {dur:.0f}s, rules ask for at least {lo:.0f}s"
        tags = {_norm_tag(t, "#") for t in (_g(clip, "hashtags", []) or [])}
        banned = sorted(t for t in tags if f"#{t}" in BANNED_HASHTAGS)
        if banned:
            return False, f"clip uses banned hashtag #{banned[0]}"
        caption = str(_g(clip, "caption_text", "") or "").lower()
        disclosed = holds_disclosure(campaign, " ".join([caption, *(f"#{t}" for t in tags)]))  # one of those listed is enough
        for raw in (_g(campaign, "required_tags", []) or []):
            t = _norm_tag(raw, "#")
            if disclosed and f"#{t}" in DISCLOSURE_TAGS:
                continue
            if t and t not in tags and f"#{t}" not in caption:
                return False, f"clip lacks required tag #{t}"
        for raw in (_g(campaign, "required_mentions", []) or []):
            m = _norm_tag(raw, "@")
            if m and f"@{m}" not in caption and m not in {_norm_tag(x, "@") for x in (_g(clip, "mentions", []) or [])}:
                return False, f"clip lacks required mention @{m}"
    return True, "ok"


def _heading_shows(loc: Any) -> bool:
    """The element really reads "Before you submit" (guards against a locator that matches without the text)."""
    try:
        return bool(RULES_HEADING.search(str(loc.inner_text(timeout=1500) or "")))
    except Exception:
        return False


def _rules_modal(page: Any) -> Any:
    """The visible "Before you submit" heading locator, or None when the modal does not show within 5 seconds."""
    try:
        heading = page.get_by_text(RULES_HEADING).first
        heading.wait_for(state="visible", timeout=RULES_MODAL_WAIT_MS)
    except Exception:
        return None
    return heading


def _modal_present(page: Any) -> bool:
    try:
        h = page.get_by_text(RULES_HEADING)
        return h.count() > 0 and h.first.is_visible() and _heading_shows(h.first)
    except Exception:
        return False


def _modal_root(page: Any, heading: Any) -> Any:
    """The dialog around the heading when there is one, else the nearest ancestor that holds a button."""
    try:
        dlg = page.locator('[role="dialog"], [aria-modal="true"]').filter(has_text=RULES_HEADING)
        if dlg.count() > 0:
            return dlg.first
    except Exception:
        pass
    try:
        anc = heading.locator("xpath=ancestor::*[.//button][1]")
        if anc.count() > 0:
            return anc.first
    except Exception:
        pass
    return heading


def _read_modal_text(root: Any) -> str:
    try:
        return str(root.inner_text(timeout=3000) or "")
    except Exception:
        return ""


def _hold_button(page: Any, button: Any, seconds: float) -> bool:
    """Pointer down on the button, keep it down until the modal is gone or `seconds` pass (checked every 250 ms),
    pointer up. True when the modal is gone afterwards. Never a click."""
    box = None
    try:
        button.scroll_into_view_if_needed(timeout=5_000)
        box = button.bounding_box()
    except Exception:
        box = None
    if not box or box.get("width", 0) <= 2 or box.get("height", 0) <= 2:
        raise StepError("hold button has no position")
    x = box["x"] + box["width"] / 2
    y = box["y"] + box["height"] / 2
    try:
        B.mouse_to(page, x, y)
    except Exception:
        pass
    page.mouse.move(x, y)
    page.wait_for_timeout(150)
    deadline = time.monotonic() + seconds
    try:
        page.mouse.down()
        try:  # keep the release attached to the button even when the page hides the modal mid-press
            button.evaluate("(el, id) => { try { el.setPointerCapture(id); } catch (e) {} }", 1)
        except Exception:
            pass
        while time.monotonic() < deadline:
            page.wait_for_timeout(HOLD_POLL_MS)
            if not _modal_present(page):
                break
    finally:
        page.mouse.up()
    page.wait_for_timeout(500)
    return not _modal_present(page)


def _rules_gate(page: Any, evidence: Path, ctx: RulesCtx) -> None:
    """Look for the "Before you submit" modal. Absent: do nothing. Present: read it, save it, run rules_allow, and only
    on a pass press and hold "Hold to confirm". Raises RulesGateStop when the submit must end here."""
    heading = _rules_modal(page)
    if heading is None:
        return
    root = _modal_root(page, heading)
    text = _read_modal_text(root)
    if not _heading_shows(heading) and not RULES_HEADING.search(text):
        return  # the locator matched something that does not say "Before you submit": there is no modal
    ctx.rules_text = text
    try:
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / "rules-modal.txt").write_text(text, encoding="utf-8")
    except OSError:
        pass
    B.save_evidence(page, evidence, "rules-modal")

    try:
        allowed, reason = rules_allow(text, ctx.clip, ctx.campaign)
    except Exception as e:  # noqa: BLE001  (a checker that crashes is a refusal, never a pass)
        allowed, reason = False, f"rule check failed: {type(e).__name__}"
    if not allowed:
        raise RulesGateStop(reason, retry=False)

    button = root.get_by_role("button", name=HOLD_BUTTON)
    if button.count() == 0:
        button = page.get_by_role("button", name=HOLD_BUTTON)
    if button.count() == 0:
        raise RulesGateStop("hold button not found", retry=True)
    target = button.first
    if _hold_button(page, target, HOLD_FIRST_S) or _hold_button(page, target, HOLD_SECOND_S):
        _log_gate_confirmed(ctx, text)
        return
    B.save_evidence(page, evidence, "rules-hold-failed")
    raise RulesGateStop("hold did not confirm", retry=True)


def _log_gate_confirmed(ctx: RulesCtx, text: str) -> None:
    if ctx.cfg is None:
        return
    try:
        from autoclip.config import log_event

        log_event(ctx.cfg, "submit", "info", "rules gate confirmed", post_id=ctx.post_id,
                  campaign_id=_g(ctx.campaign, "id"), rules_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest())
    except Exception:
        pass


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _profile_dir(cfg: Any) -> Path:
    p = (cfg.settings or {}).get("marketplace_profile_dir")
    return Path(str(p)).expanduser() if p else cfg.profiles_dir / "marketplace_contentrewards"


def _record_block(conn: Any, cfg: Any, e: BlockedError) -> None:
    from autoclip import db

    db.record_event(conn, ACCOUNT_KEY, e.kind, e.detail[:500])
    try:
        from autoclip.config import log_event

        log_event(cfg, "submit", "warn", f"account event {e.kind}", account_id=ACCOUNT_KEY, detail=e.detail[:200],
                  notify_owner=True)
    except Exception:
        pass


def _sound_refused(conn: Any, cfg: Any, post: Any, campaign: Any, site_message: str, seen: bool = False) -> Submission:
    """End this post's submission in the final `expired` state (never retried, no browser later). With `seen` the
    site just refused it: stamp the per campaign flag, warn once per post and tell the owner once per campaign."""
    from autoclip import db
    from autoclip.config import iso, log_event

    post_id, campaign_id = post["id"], campaign.id
    if seen:
        log_event(cfg, "submit", "warn", "campaign requires an approved sound, post not submitted", post_id=post_id,
                  campaign_id=campaign_id, message=site_message or SOUND_REASON)
        db.flag_requires_sound(conn, cfg, campaign_id, getattr(campaign, "title", ""), post_id=post_id)
    existing = conn.execute("SELECT id FROM submissions WHERE post_id=?", (post_id,)).fetchone()
    sid = str(existing["id"]) if existing is not None else db.new_id()
    if existing is None:
        conn.execute("INSERT INTO submissions(id,post_id,campaign_id,status,marketplace_ref,submitted_at) "
                     "VALUES(?,?,?,?,?,?)", (sid, post_id, campaign_id, "expired", SOUND_DETAIL, iso()))
        conn.commit()
    return Submission(sid, str(post_id), campaign_id, "expired", SOUND_DETAIL)


def _post_field(conn: Any, post: Any, name: str) -> str:
    try:
        return str(post[name] or "")
    except (KeyError, IndexError, TypeError):
        pass
    try:
        row = conn.execute(f"SELECT {name} FROM posts WHERE id=?", (post["id"],)).fetchone()
        return str(row[name] or "") if row is not None else ""
    except Exception:
        return ""


def _connect_refused(conn: Any, cfg: Any, post: Any, campaign: Any, e: AccountNotConnected) -> Submission:
    """End this post's submission in the final `expired` state (one try, never retried, no browser later) and flag the
    account (kv cr_connect_needed:<account_id>): the planner then leaves it off Content Rewards for 12 hours."""
    from autoclip import db
    from autoclip.config import iso

    post_id, campaign_id = post["id"], campaign.id
    platform = e.platform or _post_field(conn, post, "platform").lower()
    text = e.site_message or CONNECT_LINK_FALLBACK
    ref = f"{CONNECT_REF} ({platform}): {text}"[:500]
    existing = conn.execute("SELECT id FROM submissions WHERE post_id=?", (post_id,)).fetchone()
    sid = str(existing["id"]) if existing is not None else db.new_id()
    if existing is None:
        conn.execute("INSERT INTO submissions(id,post_id,campaign_id,status,marketplace_ref,submitted_at) "
                     "VALUES(?,?,?,?,?,?)", (sid, post_id, campaign_id, "expired", ref, iso()))
        conn.commit()
    account_id = _post_field(conn, post, "account_id")
    if account_id:
        db.set_connect_flag(conn, account_id, platform, text)
    return Submission(sid, str(post_id), campaign_id, "expired", ref)


def _campaign_paused(conn: Any, cfg: Any, post: Any, campaign: Any, e: CampaignPaused) -> Submission:
    """Remember the marketplace's reason and let the loop recheck within the original window."""
    from autoclip import db

    post_id, campaign_id = post["id"], campaign.id
    text = (e.text or "").strip()[:200] or "campaign paused"
    now = _utcnow()
    ref = f"{campaignstatus.PAUSED_REF}{text}"
    requires_draft = text == campaignstatus.DRAFT_REASON
    if requires_draft:
        sid = db.new_id()
        conn.execute("INSERT OR IGNORE INTO submissions(id,post_id,campaign_id,status,marketplace_ref,submitted_at) "
                     "VALUES(?,?,?,?,?,?)", (sid, post_id, campaign_id, "expired", ref, now.isoformat(timespec="seconds")))
        conn.commit()
    else:
        window.note_intake_hold(conn, post, text, now)
    campaignstatus.record(conn, campaign_id, campaignstatus.Reading(False, text, now), cfg=cfg, stage="submit")
    if requires_draft:
        row = conn.execute("SELECT * FROM submissions WHERE post_id=?", (post_id,)).fetchone()
        return Submission(str(row["id"]), str(post_id), row["campaign_id"], row["status"], row["marketplace_ref"])
    expired = window.expire_if_stale(conn, post, campaign_id, now, source="contentrewards", cfg=cfg)
    return expired or Submission("", str(post_id), campaign_id, window.INTAKE_WAIT, ref)


class SubmitWindowElapsed(StepError):
    """The 30 minute deadline passed before the final confirm click."""

    def __init__(self, result: Submission) -> None:
        self.result = result


def submit_post(conn: Any, cfg: Any, *, post: Any, campaign: Any) -> Submission:
    from autoclip import db, disclosure, exactcaption

    post_id, campaign_id = post["id"], campaign.id
    existing = conn.execute("SELECT * FROM submissions WHERE post_id=?", (post_id,)).fetchone()
    if existing is not None:
        if existing["campaign_id"] != campaign_id:
            return Submission("", str(post_id), campaign_id, "duplicate",
                              f"post already submitted to campaign {existing['campaign_id']}, never two campaigns")
        return Submission(str(existing["id"]), str(post_id), existing["campaign_id"], existing["status"],
                          existing["marketplace_ref"])
    now = _utcnow()
    expired = window.expire_if_stale(conn, post, campaign_id, now, source="contentrewards", cfg=cfg)
    if expired is not None:
        return expired
    hold = window.intake_hold(conn, post_id)
    if hold is not None and now < hold[0]:
        return Submission("", str(post_id), campaign_id, window.INTAKE_WAIT, f"{campaignstatus.PAUSED_REF}{hold[1]}")

    from autoclip.post import pacing, read_handed_text

    if db.sound_flag_live(conn, campaign_id):  # the site refuses this campaign's clips without its sound: no browser
        return _sound_refused(conn, cfg, post, campaign, "")

    until, _half = pacing.block_state(conn, cfg, ACCOUNT_KEY)
    if until is not None and until > pacing.now_naive(cfg):
        return Submission("", str(post_id), campaign_id, "failed_safe", f"marketplace session stopped until {until:%Y-%m-%d %H:%M}")

    refused = db.kv_get(conn, f"rulesgate:refused:{post_id}")
    if refused:  # the rules check said no for this post: never retried automatically, no browser
        return Submission("", str(post_id), campaign_id, "failed_safe", f"rules gate: {refused}"[:300])

    evidence = cfg.home / "evidence" / "submit" / f"post{post_id}-{datetime.now():%Y%m%d-%H%M%S}"
    evidence.mkdir(parents=True, exist_ok=True)
    sid = db.new_id()
    created: list[Any] = []
    clip = None
    try:
        from dataclasses import replace

        clip = db.get_clip(conn, post["clip_id"])
        handed = read_handed_text(conn, post["idempotency_key"]) if "idempotency_key" in post.keys() else None
        if clip is not None and handed is not None:
            tags = [m[0] for m in disclosure.HASHTAG.finditer(handed[0])]
            clip = replace(clip, caption_text=handed[0], hashtags=tags, title=handed[1])
        else:
            clip = exactcaption.as_posted(conn, clip)
    except Exception:  # noqa: BLE001  (no clip row: clip based checks are skipped, text checks still run)
        clip = None
    rules = RulesCtx(cfg=cfg, post_id=post_id, campaign=campaign, clip=clip)
    if hold is not None:
        rules.intake_opened = lambda: window.clear_intake_hold(conn, post_id)

    def mark_unknown() -> None:
        now = _utcnow()
        expired = window.expire_if_stale(conn, post, campaign_id, now, source="contentrewards", cfg=cfg)
        if expired is not None:
            raise SubmitWindowElapsed(expired)
        conn.execute(
            "INSERT INTO submissions(id,post_id,campaign_id,status,marketplace_ref,submitted_at) VALUES(?,?,?,?,?,?)",
            (sid, post_id, campaign_id, "unknown", None, now.isoformat(timespec="seconds")),
        )
        conn.commit()
        created.append(sid)

    try:
        with B.browser_locks(cfg.home, ACCOUNT_KEY):
            with B.open_profile(_profile_dir(cfg), cfg=cfg) as (ctx, page):
                ref = _drive(page, campaign.url, post["post_url"], evidence, mark_unknown, rules=rules)
    except RulesGateStop as e:
        if not e.retry:
            db.kv_set(conn, f"rulesgate:refused:{post_id}", e.reason[:200])
            if db.kv_get(conn, f"notified:rulesgate:{post_id}") is None:  # one owner notice per post
                db.kv_set(conn, f"notified:rulesgate:{post_id}", "1")
                try:
                    from autoclip.config import log_event

                    log_event(cfg, "submit", "warn", f"rules gate refused post {post_id}, not submitted",
                              post_id=post_id, campaign_id=campaign_id, detail=e.reason[:160], notify_owner=True)
                except Exception:
                    pass
        return Submission("", str(post_id), campaign_id, "failed_safe", f"rules gate: {e.reason}"[:300],
                          rules_text=rules.rules_text)
    except B.ProfileBusy as e:  # try later, inside the window; not a failure
        return Submission("", str(post_id), campaign_id, "paused", f"profile busy: {e}"[:300])
    except BlockedError as e:
        _record_block(conn, cfg, e)
        return Submission("", str(post_id), campaign_id, "failed_safe", f"blocked: {e.kind}")
    except ShareUnknown as e:
        if isinstance(e.cause, BlockedError):
            _record_block(conn, cfg, e.cause)
        return Submission(sid, str(post_id), campaign_id, "unknown", str(e)[:300])
    except CampaignPaused as e:
        return _campaign_paused(conn, cfg, post, campaign, e)
    except SubmitWindowElapsed as e:
        return e.result
    except StepError as e:
        if isinstance(e, SubmitNotAccepted):  # mark_unknown ran, but the site refused: no row, same as a step failure
            for row_id in created:
                conn.execute("DELETE FROM submissions WHERE id=? AND status='unknown'", (row_id,))
            conn.commit()
            if isinstance(e, AccountNotConnected):  # final: the account must be connected by hand first
                return _connect_refused(conn, cfg, post, campaign, e)
            if str(e) in (SOUND_REASON, SOUND_PAGE_REASON):  # final: retrying cannot help, the bot cannot attach a campaign sound
                return _sound_refused(conn, cfg, post, campaign, getattr(e, "site_message", ""), seen=True)
        return Submission("", str(post_id), campaign_id, "failed_safe", f"step failed: {e}"[:300])
    except Exception as e:  # noqa: BLE001
        if created:
            return Submission(sid, str(post_id), campaign_id, "unknown", f"error after submit click: {type(e).__name__}: {e}"[:300])
        return Submission("", str(post_id), campaign_id, "failed_safe", f"{type(e).__name__}: {e}"[:300])

    conn.execute("UPDATE submissions SET status='submitted', marketplace_ref=? WHERE id=?", (ref, sid))
    conn.commit()
    account_id = _post_field(conn, post, "account_id")
    if account_id:  # the site took a clip from this account: it is connected after all
        db.clear_connect_flag(conn, account_id)
    return Submission(sid, str(post_id), campaign_id, "submitted", ref, rules_text=rules.rules_text)


def _body_text(page: Any) -> str:
    try:
        return page.locator("body").inner_text(timeout=3000)
    except Exception:
        return ""


FORM_MARK = "data-autoclip-form"

_REGIONS_JS = """(arg) => {
  const form = document.querySelector('[data-autoclip-form]');
  const shown = el => el.getClientRects().length > 0;
  const inForm = el => {
    if (!arg.open) return false;
    if (form && (form === el || form.contains(el) || el.contains(form))) return true;
    const f = el.closest(arg.boundary);
    return !!(f && f.querySelector(arg.urlSel));
  };
  const out = [];
  for (const sel of arg.sels) {
    for (const el of Array.from(document.querySelectorAll(sel)).slice(0, 8)) {
      if (shown(el) && !inForm(el)) out.push(el.innerText || '');
    }
  }
  return out.join('\\n');
}"""


def _regions_text(page: Any, form_open: bool = True) -> str:
    """Text of the visible toasts, alerts, status regions and dialogs. While the submit form is open (`form_open`),
    never the form itself: the container marked by _form_root, or a dialog or form holding the link input, nor anything
    that contains it. A foreign dialog (a support chat widget) is read like any other region.
    SELECTOR-UNVERIFIED region choice."""
    sels = ['[role="status"]', '[role="alert"]', '[role="dialog"]', "[data-sonner-toast]", ".Toastify"]
    arg = {"sels": sels, "urlSel": URL_INPUT, "boundary": FORM_BOUNDARY, "open": bool(form_open)}
    try:
        return str(page.evaluate(_REGIONS_JS, arg) or "")
    except Exception:
        return ""


def _read_regions(regions: str) -> tuple[str, bool]:
    """(first error phrase or "", whether a line confirms). Line by line: a line that matches ERROR_TEXT is an error
    line and never a success line, so "This post was already submitted" cannot supply the word "submitted"."""
    error, success = "", False
    for line in regions.splitlines():
        m = ERROR_TEXT.search(line)
        if m:
            error = error or m.group(0)
        elif SUCCESS_TEXT.search(line):
            success = True
    return error, success


def _new_lines(text: str, baseline: str) -> str:
    """The lines of `text` that were not already in `baseline` (what appeared since the baseline was read)."""
    seen = {ln.strip() for ln in baseline.splitlines()}
    return "\n".join(ln for ln in text.splitlines() if ln.strip() and ln.strip() not in seen)


_MARK_JS = """(el, arg) => {
  document.querySelectorAll('[data-autoclip-form]').forEach(n => n.removeAttribute('data-autoclip-form'));
  const re = new RegExp(arg.pattern, arg.flags);
  const label = b => (b.innerText || b.value || b.getAttribute('aria-label') || '').trim();
  for (let a = el.parentElement; a && a !== document.body && a !== document.documentElement; a = a.parentElement) {
    const hit = Array.from(a.querySelectorAll('button, [role="button"], input[type="submit"]')).some(b => re.test(label(b)));
    if (hit) { a.setAttribute('data-autoclip-form', '1'); return true; }
  }
  return false;
}"""


def _mark_form(box: Any) -> bool:
    """Mark the nearest ancestor of the link input that also holds a confirm button (the form need not be a dialog or a
    <form>). Never raises."""
    try:
        return bool(box.evaluate(_MARK_JS, {"pattern": CONFIRM_BUTTON.pattern, "flags": "i"}))
    except Exception:
        return False


def _form_root(page: Any, box: Any) -> Any:
    """The container of the submit form: the nearest ancestor of the link input that holds a confirm button, else a
    dialog or form that holds the link input, else None (callers then use the whole page). The first role=dialog on
    the page may be a support widget, so dialogs are never taken without the link input inside."""
    if _mark_form(box):
        return page.locator(f"[{FORM_MARK}]").first
    for sel in ('[role="dialog"], [aria-modal="true"]', "form"):
        try:
            loc = page.locator(sel).filter(has=page.locator(URL_INPUT))
            if loc.count() > 0:
                return loc.last
        except Exception:
            continue
    return None


def _form_text(page: Any, root: Any) -> str:
    try:
        return str((root if root is not None else page.locator("body")).inner_text(timeout=3000) or "")
    except Exception:
        return ""


# ---- announcement popups (live evidence 2026-12-06: a "Support is here" modal covered every campaign page) -------------
POPUP_DISMISS = re.compile(r"^(not now|maybe later|no thanks|dismiss|skip|got it|close)$", re.I)
POPUP_CLOSE_GLYPH = re.compile(r"^(×|✕|✖)$")
POPUP_SEND = re.compile(r"^send( message)?$", re.I)
POPUP_MAX_DISMISSALS = 3
POPUP_GONE_WAIT_S = 5.0
POPUP_MARK = "data-autoclip-popup-btn"

_POPUP_JS = """(arg) => {
  const dismissRe = new RegExp(arg.dismiss, 'i');
  const closeRe = new RegExp(arg.close);
  const rulesRe = new RegExp(arg.rules, 'i');
  const holdRe = new RegExp(arg.hold, 'i');
  const sendRe = new RegExp(arg.send, 'i');
  document.querySelectorAll('[' + arg.mark + ']').forEach(n => n.removeAttribute(arg.mark));
  const shown = el => {
    if (!el.getClientRects().length) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none';
  };
  const label = b => (b.getAttribute('aria-label') || b.innerText || b.value || b.getAttribute('title') || '')
    .replace(/\\s+/g, ' ').trim();
  const HEADINGS = 'h1,h2,h3,h4,h5,h6,[role="heading"]';
  const overlayOf = el => {
    const d = el.closest('[role="dialog"],[aria-modal="true"]');
    if (d) return d;
    for (let a = el.parentElement; a && a !== document.body && a !== document.documentElement; a = a.parentElement) {
      if (getComputedStyle(a).position === 'fixed' && a.querySelector(HEADINGS)) return a;
    }
    return null;
  };
  const buttonsIn = ov => Array.from(ov.querySelectorAll('button, [role="button"], input[type="button"]'));
  const isChat = ov => !!ov.querySelector('textarea, [contenteditable="true"], input[type="text"], input:not([type])')
    || buttonsIn(ov).some(b => sendRe.test(label(b)));
  const isProtected = ov => !!ov.querySelector(arg.urlSel) || rulesRe.test(ov.innerText || '')
    || buttonsIn(ov).some(b => holdRe.test(label(b)));
  const headingOf = ov => {
    const h = ov.querySelector(HEADINGS);
    const t = (h && h.innerText) || ov.getAttribute('aria-label') || '';
    return t.replace(/\\s+/g, ' ').trim();
  };
  if (arg.mode === 'heading') {
    for (const h of Array.from(document.querySelectorAll(HEADINGS))) {
      if (!shown(h)) continue;
      const ov = overlayOf(h);
      if (!ov || !shown(ov) || isChat(ov)) continue;
      const t = (h.innerText || '').replace(/\\s+/g, ' ').trim();
      if (t) return {found: true, heading: t.slice(0, 120)};
    }
    return {found: false};
  }
  const verdict = new Map();
  const okOverlay = ov => {
    if (!verdict.has(ov)) verdict.set(ov, shown(ov) && !isChat(ov) && !isProtected(ov));
    return verdict.get(ov);
  };
  let best = null;
  for (const el of buttonsIn(document)) {
    if (el.disabled || !shown(el)) continue;
    const lab = label(el);
    const isClose = closeRe.test(lab) || /^close$/i.test(lab);
    if (!isClose && !dismissRe.test(lab)) continue;
    const ov = overlayOf(el);
    if (!ov || !okOverlay(ov)) continue;
    const rank = isClose ? 1 : 0;
    if (!best || rank < best.rank) best = {el, ov, lab, rank};
  }
  if (!best) return {found: false};
  best.el.setAttribute(arg.mark, '1');
  const heading = headingOf(best.ov) || (best.ov.innerText || '').split('\\n').map(x => x.trim()).find(x => x) || '';
  return {found: true, name: best.lab, heading: heading.slice(0, 120)};
}"""

_POPUP_STILL_JS = """(mark) => { const e = document.querySelector('[' + mark + ']'); return !!e && e.isConnected && e.getClientRects().length > 0; }"""


def _popup_arg(mode: str) -> dict[str, Any]:
    return {"mode": mode, "mark": POPUP_MARK, "dismiss": POPUP_DISMISS.pattern, "close": POPUP_CLOSE_GLYPH.pattern,
            "rules": RULES_HEADING.pattern, "hold": HOLD_BUTTON.pattern, "send": POPUP_SEND.pattern, "urlSel": URL_INPUT}


def _popup_heading(page: Any) -> str:
    """Heading of a visible dialog-like overlay (never a support chat widget), or "". Never raises."""
    try:
        info = page.evaluate(_POPUP_JS, _popup_arg("heading"))
        if isinstance(info, dict) and info.get("found") is True:
            return " ".join(str(info.get("heading") or "").split())[:120]
    except Exception:
        pass
    return ""


def _log_popup(rules: RulesCtx | None, cfg: Any, heading: str, name: str) -> None:
    try:
        from autoclip.config import log_event

        use = rules.cfg if (rules is not None and rules.cfg is not None) else cfg
        if use is None:
            return
        extra = {}
        if rules is not None:
            extra = {"post_id": rules.post_id, "campaign_id": _g(rules.campaign, "id")}
        log_event(use, "submit", "info", "announcement popup dismissed", heading=heading[:120], button=name, **extra)
    except Exception:
        pass


def dismiss_popups(page: Any, evidence: Path | None = None, *, rules: RulesCtx | None = None, cfg: Any = None) -> list[str]:
    """Press the dismiss button of an announcement popup covering the page; returns the names of the buttons pressed.

    A popup is a visible overlay (role=dialog, aria-modal=true, or a fixed element with a heading) with a button named
    exactly Not now, Maybe later, No thanks, Dismiss, Skip, Got it or Close (case-insensitive), else a close glyph
    (x). Never touched: an overlay holding the submit link input, the "Before you submit" heading or a "Hold to confirm"
    button, and a support chat widget (a message box or a Send button). At most 3 presses per call, each followed by a
    wait of up to 5 s for the popup to go. No popup costs one page.evaluate. Never raises."""
    pressed: list[str] = []
    try:
        for _ in range(POPUP_MAX_DISMISSALS):
            info = page.evaluate(_POPUP_JS, _popup_arg("dismiss"))
            if not (isinstance(info, dict) and info.get("found") is True and isinstance(info.get("name"), str)):
                break
            name = info["name"]
            heading = str(info.get("heading") or "")
            if not pressed:
                B.save_evidence(page, evidence, "popup")
            try:
                B.human_click(page, page.locator(f"[{POPUP_MARK}]").first, timeout=5_000)
            except Exception:
                break
            pressed.append(name)
            _log_popup(rules, cfg, heading, name)
            end = time.monotonic() + POPUP_GONE_WAIT_S
            while time.monotonic() < end:
                page.wait_for_timeout(250)
                if page.evaluate(_POPUP_STILL_JS, POPUP_MARK) is not True:
                    break
            page.wait_for_timeout(500)  # a second announcement may follow the first one a moment later
    except Exception:
        pass
    try:
        page.evaluate("(m) => document.querySelectorAll('[' + m + ']').forEach(n => n.removeAttribute(m))", POPUP_MARK)
    except Exception:
        pass
    return pressed


def _status(resp: Any) -> int:
    try:
        return int(resp.status)
    except Exception:
        return 0


def _form_open(box: Any, post_url: str) -> bool:
    """The link input is still on screen holding the post url."""
    try:
        if not box.is_visible():
            return False
    except Exception:
        return False
    try:
        return post_url.strip() in str(box.input_value(timeout=1000) or "")
    except Exception:
        return True


def _log(rules: RulesCtx | None, level: str, msg: str, **kw: Any) -> None:
    if rules is None or rules.cfg is None:
        return
    try:
        from autoclip.config import log_event

        log_event(rules.cfg, "submit", level, msg, post_id=rules.post_id, campaign_id=_g(rules.campaign, "id"), **kw)
    except Exception:
        pass


def _is_checked(cb: Any) -> bool:
    try:
        if cb.is_checked(timeout=1000) is True:
            return True
    except Exception:
        pass
    try:
        return str(cb.get_attribute("aria-checked", timeout=1000) or "").lower() == "true"
    except Exception:
        return False


_LABEL_JS = """el => { const l = (el.labels && el.labels[0]) || el.closest('label') || el.parentElement;
  return ((l && l.innerText) || el.getAttribute('aria-label') || '').trim(); }"""


def _tick(page: Any, root: Any, cb: Any) -> bool:
    """Make one checkbox read as checked: click the input, then its label, then a forced check."""
    def attempts() -> Any:
        yield lambda: B.human_click(page, cb, timeout=3_000)
        yield lambda: B.human_click(page, cb.locator("xpath=ancestor::label[1]"), timeout=3_000)
        try:
            cid = cb.get_attribute("id", timeout=1000)
        except Exception:
            cid = None
        if cid:
            yield lambda: B.human_click(page, root.locator(f'label[for="{cid}"]').first, timeout=3_000)
        yield lambda: cb.check(force=True, timeout=3_000)

    for attempt in attempts():
        try:
            attempt()
        except Exception:
            pass
        page.wait_for_timeout(300)
        if _is_checked(cb):
            return True
    return False


def _tick_requirements_box(page: Any, root: Any, evidence: Path, rules: RulesCtx | None) -> None:
    """Tick the accept box in the submit form (spec: only boxes whose label reads as accepting the rules when there
    are several). Raises StepError when a box that should be ticked cannot be made checked."""
    scope = root if root is not None else page
    boxes = scope.locator(CHECKBOX)
    try:
        n = boxes.count()
    except Exception:
        return
    todo: list[tuple[Any, str]] = []
    for i in range(n):
        cb = boxes.nth(i)
        if _is_checked(cb):
            continue
        try:
            label = str(cb.evaluate(_LABEL_JS) or "")
        except Exception:
            label = ""
        todo.append((cb, label))
    if len(todo) > 1:
        todo = [(cb, label) for cb, label in todo if ACCEPT_LABEL.search(label)]
    for cb, label in todo:
        if not _tick(page, scope, cb):
            B.save_evidence(page, evidence, "box-not-ticked")
            raise StepError("requirements box could not be ticked")
        _log(rules, "info", "requirements box ticked", label=label[:200])
        try:
            (evidence / "submit-form.txt").write_text(_form_text(page, root), encoding="utf-8")
        except OSError:
            pass
        B.save_evidence(page, evidence, "box-ticked")


def _wait_confirm_enabled(page: Any, target: Any, evidence: Path) -> None:
    end = time.monotonic() + CONFIRM_ENABLED_WAIT_S
    while True:
        try:
            enabled = target.is_enabled() and str(target.get_attribute("aria-disabled") or "").lower() != "true"
        except Exception:
            enabled = True
        if enabled:
            return
        _raise_if_intake_closed(page, evidence)
        if time.monotonic() >= end:
            B.save_evidence(page, evidence, "confirm-disabled")
            raise StepError("submit button stayed disabled")
        page.wait_for_timeout(500)


_CHECKLIST_JS = """root => {
  const green = c => { const m = /rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)/.exec(c || ''); return !!m && +m[2] > +m[1] && +m[2] > +m[3]; };
  return Array.from(root.querySelectorAll('li, [role="listitem"]')).slice(0, 12).map(li => {
    const icon = li.querySelector('svg, [class*="icon" i], i');
    const cs = icon ? getComputedStyle(icon) : null;
    return [(li.innerText || '').trim(), !!cs && (green(cs.color) || green(cs.stroke) || green(cs.fill))];
  });
}"""
_VALIDATION_JS = """root => {
  const el = Array.from(root.querySelectorAll('[role="alert"], [aria-live], [class*="error" i], [class*="invalid" i], [id*="error" i]'))
    .find(e => (e.innerText || '').trim());
  const bad = Array.from(root.querySelectorAll('input[type="checkbox"], [role="checkbox"]'))
    .some(c => !(c.checked || c.getAttribute('aria-checked') === 'true') || c.getAttribute('aria-invalid') === 'true');
  return [bad, el ? el.innerText.trim() : ''];
}"""


def _log_checklist(root: Any, rules: RulesCtx | None) -> None:
    """Best effort, never raises: warn with the checklist lines of the form and whether each reads as passed."""
    try:
        rows = root.evaluate(_CHECKLIST_JS)
        lines = [f"{'pass' if ok else 'not passed'}: {' '.join(str(t).split())}" for t, ok in rows if str(t).strip()]
        if lines:
            _log(rules, "warn", "submit form checklist", detail="; ".join(lines)[:500])
    except Exception:
        pass


_SOUND_ROW_JS = """root => {
  const ROW = 'li, [role="listitem"], tr';
  const redColor = c => { const m = /rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)/.exec(c || ''); return !!m && +m[1] > +m[2] + 40 && +m[1] > +m[3] + 40; };
  const badClass = /#f35|(^|[^a-z])red([^a-z]|$)|danger|error|destructive/i;
  const failed = el => {
    const state = (el.getAttribute('data-state') || '').toLowerCase();
    if (el.getAttribute('aria-invalid') === 'true' || ['failed', 'error', 'invalid'].includes(state)) return true;
    if (badClass.test(el.getAttribute('class') || '')) return true;
    const cs = getComputedStyle(el);
    return redColor(cs.color) || redColor(cs.stroke) || redColor(cs.fill);
  };
  const named = Array.from(root.querySelectorAll('*')).filter(e => /required sound/i.test(e.textContent || ''));
  const deepest = named.filter(e => !Array.from(e.children).some(c => /required sound/i.test(c.textContent || '')));
  for (const el of deepest) {
    let row = el;
    for (let i = 0; i < 3 && row.parentElement && !row.matches(ROW); i++) {
      const up = row.parentElement;
      if ((up.textContent || '').trim().length >= 120) break;
      if (up.querySelectorAll(ROW).length > Math.max(1, row.querySelectorAll(ROW).length)) break;
      if (Array.from(up.children).filter(c => (c.textContent || '').trim()).length > 1) break;  // a neighbour row lives there
      row = up;
    }
    if ([row, ...row.querySelectorAll('*')].some(failed)) return true;
  }
  return false;
}"""


def _sound_message(root: Any) -> str:
    """The site's own words when the form says it needs an approved sound (the matching line), else "". A red
    "Uses the campaign's required sound" checklist row counts too (the message is then empty)."""
    try:
        text = str(root.inner_text(timeout=3000) or "")
        for line in text.splitlines():
            if SOUND_REFUSAL.search(line):
                return " ".join(line.split())[:200]
        if SOUND_REFUSAL.search(text):
            return " ".join(text.split())[:200]
    except Exception:
        pass
    try:
        if root.evaluate(_SOUND_ROW_JS) is True:
            return "checklist row 'Uses the campaign's required sound' failed"
    except Exception:
        pass
    return ""


def _connect_refusal(root: Any) -> tuple[str, str] | None:
    """(platform the site names or "", the site's sentence) when the still-open form says the account is not
    connected, or its primary control became a link to /c/settings?...connect=1; else None. Reads only."""
    text = ""
    try:
        text = str(root.inner_text(timeout=3000) or "")
    except Exception:
        pass
    m = CONNECT_REFUSAL.search(text)
    if m:
        line = next((ln for ln in text.splitlines() if CONNECT_REFUSAL.search(ln)), m.group(0))
        return m.group(1).lower(), " ".join(line.split())[:300]
    try:
        if root.evaluate(_CONNECT_LINK_JS) is True:
            return "", CONNECT_LINK_FALLBACK
    except Exception:
        pass
    return None


def _not_accepted_reason(root: Any) -> str:
    reason = "submit form still open after submit"
    if _sound_message(root):
        return SOUND_REASON
    try:
        unchecked, message = root.evaluate(_VALIDATION_JS)
        if unchecked:
            return f"{reason}: accept box not ticked"
        if message:
            return f"{reason}: {' '.join(str(message).split())[:120]}"
    except Exception:
        pass
    return reason


def _drive(page: Any, campaign_url: str, post_url: str, evidence: Path, mark_unknown: Any, *,
           rules: RulesCtx | None = None) -> str:
    """Open the campaign, open the submit form, paste the link, confirm. Returns a marketplace reference."""
    page.goto(campaign_url, wait_until="domcontentloaded", timeout=120_000)
    page.wait_for_timeout(3000)
    B.ensure_clear(page, "contentrewards", evidence, "campaign")
    if page.locator(LOGGED_OUT_LINK).count() > 0 and page.get_by_role("link", name=re.compile(r"sign in", re.I)).count() > 0:
        B.save_evidence(page, evidence, "logged-out")
        raise BlockedError("login_required", "contentrewards shows sign in links")
    B.pause(1.5, 4.0)
    dismiss_popups(page, evidence, rules=rules)  # an announcement modal must not hide the submit button
    B.save_evidence(page, evidence, "campaign")
    if page_requires_sound(page):  # the campaign states the rule: do not open the form, nothing is pressed
        refusal = SubmitNotAccepted(SOUND_PAGE_REASON)
        refusal.site_message = "campaign page: you must use one of these sounds"
        raise refusal

    opener = page.get_by_role("button", name=re.compile(r"^submit clip$", re.I))
    if opener.count() == 0:
        opener = page.get_by_role("button", name=OPEN_FORM_BUTTON)
    if opener.count() == 0:
        opener = page.get_by_role("link", name=OPEN_FORM_BUTTON)
    if opener.count() == 0:
        _raise_if_intake_closed(page, evidence)
        _raise_if_draft_form(page, evidence)
        B.save_evidence(page, evidence, "no-submit-entry")
        reason = "no submit button found (not joined to this campaign, or UI changed)"
        covering = _popup_heading(page)
        if covering:
            reason += f" (a popup is covering the page: {covering})"
        raise StepError(reason)

    def before_open() -> None:
        if _control_disabled(opener.first):
            _raise_if_intake_closed(page, evidence)
            raise StepError("Submit clip button is disabled")

    before_open()
    B.human_click(page, opener.first, before_click=before_open)
    if rules is not None and rules.intake_opened is not None:
        rules.intake_opened()
    B.pause(1.0, 2.5)
    B.ensure_clear(page, "contentrewards", evidence, "form")

    _rules_gate(page, evidence, rules if rules is not None else RulesCtx())  # "Before you submit" modal, if shown
    B.ensure_clear(page, "contentrewards", evidence, "form-after-rules")

    _raise_if_draft_form(page, evidence)
    box = page.locator(URL_INPUT).first
    try:
        box.wait_for(state="visible", timeout=15_000)
    except Exception:
        _raise_if_draft_form(page, evidence)
        B.save_evidence(page, evidence, "no-url-input")
        raise StepError("link input not found")
    if not B.human_type(page, box, post_url):
        raise StepError("link text in the input does not match after typing")
    B.save_evidence(page, evidence, "link-typed")

    root = _form_root(page, box)  # the container of the link input and its confirm button
    scope = root if root is not None else page
    confirm = scope.get_by_role("button", name=CONFIRM_BUTTON)
    if confirm.count() == 0:
        raise StepError("confirm button not found")
    target = confirm.last
    _tick_requirements_box(page, root, evidence, rules)
    _wait_confirm_enabled(page, target, evidence)
    B.pause(1.5, 4.0)

    api: list[Any] = []

    def on_response(resp: Any) -> None:
        try:
            if resp.request.method == "POST" and "contentrewards.com" in resp.url and "/api/" in resp.url:
                api.append(resp)
        except Exception:
            pass

    before = _body_text(page)
    regions_before = _regions_text(page)  # what the page already shows (a chat widget, old toasts) never confirms
    marked = False

    def before_click() -> None:
        nonlocal marked
        if _control_disabled(target):
            _raise_if_intake_closed(page, evidence)
            raise StepError("Submit clip button is disabled")
        mark_unknown()  # point of no return
        marked = True

    page.on("response", on_response)
    try:
        try:
            B.human_click(page, target, before_click=before_click)
        except Exception as e:  # noqa: BLE001
            if not marked:
                raise
            raise ShareUnknown(f"submit click raised {type(e).__name__}", e)
        end = time.monotonic() + CONFIRM_WAIT_S
        confirmed = False
        while time.monotonic() < end:
            page.wait_for_timeout(1000)
            form_open = _form_open(box, post_url)
            if form_open:
                _mark_form(box)  # keep the mark alive across re-renders
            # new text in toasts, alerts, other dialogs only: never the submit form itself, never what was there before
            regions = _new_lines(_regions_text(page, form_open), regions_before)
            error_phrase, success_text = _read_regions(regions)
            if error_phrase and not success_text:
                B.save_evidence(page, evidence, "submit-error-text")
                raise ShareUnknown(f"marketplace showed: {error_phrase}")
            if form_open:
                continue  # the form is still up: nothing on the page counts as a confirmation yet
            api_ok = any(200 <= _status(r) < 300 for r in api)
            if success_text or api_ok or (post_url not in before and post_url in _body_text(page)):
                confirmed = True
                break
        if not confirmed:
            if _form_open(box, post_url):  # the site did not take it: definite and retryable, not unknown
                form_root = _form_root(page, box) or page.locator("body")
                B.save_evidence(page, evidence, "submit-not-accepted")
                try:
                    (evidence / "submit-not-accepted.txt").write_text(_form_text(page, form_root), encoding="utf-8")
                except OSError:
                    pass
                _log_checklist(form_root, rules)
                connect = _connect_refusal(form_root)
                if connect is not None:  # never press "Open Settings": the post ends here, the account is flagged
                    not_connected = AccountNotConnected(CONNECT_REF)
                    not_connected.platform, not_connected.site_message = connect
                    raise not_connected
                refusal = SubmitNotAccepted(_not_accepted_reason(form_root))
                refusal.site_message = _sound_message(form_root)
                raise refusal
            B.save_evidence(page, evidence, "submit-unconfirmed")
            raise ShareUnknown("no confirmation text after submit")
        B.save_evidence(page, evidence, "submitted")
        ref = None
        for r in api:
            try:
                data = json.loads(r.text())
            except Exception:
                continue
            for k in ("id", "submissionId", "clipId"):
                if isinstance(data, dict) and data.get(k):
                    ref = str(data[k])
                    break
            if ref:
                break
        return ref or f"{campaign_url}#post={post_url}"
    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass


def refresh_unknown(conn: Any, cfg: Any) -> int:
    """Look for the post url on the campaign page for each unknown Content Rewards submission.

    SELECTOR-UNVERIFIED: whether a submitted link is shown on the campaign page, and where, was never seen.
    The check is plain text search of the page body, so it only ever upgrades unknown to submitted.
    """
    from autoclip import db
    from autoclip.post import pacing

    rows = conn.execute(
        "SELECT s.id AS sid, s.campaign_id AS cid, p.post_url AS url, p.post_id AS code, c.source AS source, c.url AS curl "
        "FROM submissions s JOIN posts p ON p.id = s.post_id JOIN campaigns c ON c.id = s.campaign_id "
        "WHERE s.status='unknown'"
    ).fetchall()
    rows = [r for r in rows if re.sub(r"[^a-z0-9]", "", (r["source"] or "").lower()) == "contentrewards" and r["url"]]
    if not rows:
        return 0
    until, _half = pacing.block_state(conn, cfg, ACCOUNT_KEY)
    if until is not None and until > pacing.now_naive(cfg):
        return 0
    evidence = cfg.home / "evidence" / "submit" / f"refresh-{datetime.now():%Y%m%d-%H%M%S}"
    changed = 0
    try:
        with B.browser_locks(cfg.home, ACCOUNT_KEY):
            with B.open_profile(_profile_dir(cfg), cfg=cfg) as (ctx, page):
                for r in rows:
                    page.goto(r["curl"], wait_until="domcontentloaded", timeout=120_000)
                    page.wait_for_timeout(3000)
                    B.ensure_clear(page, "contentrewards", evidence, "refresh")
                    dismiss_popups(page, evidence, cfg=cfg)
                    body = _body_text(page)
                    if r["url"] in body or (r["code"] and r["code"] in body):
                        conn.execute("UPDATE submissions SET status='submitted' WHERE id=?", (r["sid"],))
                        conn.commit()
                        changed += 1
                    B.pause(3.0, 8.0)
    except BlockedError as e:
        _record_block(conn, cfg, e)
    except Exception:
        pass
    return changed


# ---------------------------------------------------------------------------------------------------
# joining campaigns (SPEC Addendum B)
# ---------------------------------------------------------------------------------------------------
#
# Footage sits behind each campaign's join wall. The owner has already logged in to Content Rewards in the
# marketplace profile. Joining is a CLICK on the owner's behalf: never a password, never a CAPTCHA, never a
# terms checkbox (a disabled confirm button means the owner must join by hand). A login or CAPTCHA page stops
# the marketplace session and records an account_event for "marketplace:contentrewards".

# SELECTOR-UNVERIFIED everything below: the logged-in campaign page was never seen by us.
JOIN_BUTTON = re.compile(r"^(join( this)?( campaign)?|join now|participate|get started|start earning)$", re.I)
JOIN_CONFIRM = re.compile(r"^(join( campaign)?|confirm|continue|yes,? join)$", re.I)
JOINED_TEXT = re.compile(r"you('| a)?(ve| have)? joined|joined (this )?campaign|you('| a)re (a )?(part|member|in)\b|leave campaign|"
                         r"submit (a )?(clip|post|link)|add (a )?(clip|post|link)|my submissions", re.I)
APPLY_ONLY_TEXT = re.compile(r"apply to join|application (pending|required|submitted)|requires? (an )?application|waitlist", re.I)

# Joining by itself is only for free campaigns without any paperwork: money, a contract, an identity check or new
# payment details are the owner's to decide. Read on the page before the first click and again in the join dialog.
JOIN_NEEDS_OWNER_TEXT = re.compile(
    r"\bsign (?:an? |the |our )?(?:contract|agreement|nda)\b|\bcontract (?:is )?required\b|non-disclosure agreement|"
    r"\bkyc\b|verify your (?:id|identity)\b|\b(?:id|identity) (?:check|verification)\b|government[- ]issued id|"
    r"\b(?:upload|provide|submit|send)\b[^.\n]{0,30}\b(?:passport|driver'?s licen[cs]e|w-?9|photo id)\b|"
    r"\b(?:entry|join(?:ing)?|application|registration|access) fee\b|\bpay (?:to join|\$ ?\d[\d.,]* to join)\b|"
    r"\b(?:deposit|payment) (?:is )?required\b|\brefundable deposit\b|"
    r"\b(?:add|enter|connect|link|update|set up)\b[^.\n]{0,20}\b(?:payment|payout|bank|billing|card) (?:method|details?|account|info(?:rmation)?)\b",
    re.I)


def join_needs_owner(text: str) -> str | None:
    """The words on a campaign page or join dialog that make joining the owner's decision, else None."""
    m = JOIN_NEEDS_OWNER_TEXT.search(text or "")
    return " ".join(m.group(0).split())[:120] if m else joinpolicy.legal_words(text)


PAUSED_CAMPAIGN_TEXT = re.compile(
    r"^(?:(?:status\s*:|joined\s*[,|:·-])\s*)?"
    r"(?:(?:(?:this\s+)?campaign\s+(?:is\s+|was\s+|has been\s+)?)?"
    r"(?:paused|out of budget|refund(?:ed)?|budget\s+(?:is\s+|was\s+|has been\s+)?refunded)\b|"
    r"(?:the\s+)?brand\s+(?:has\s+)?requested a refund\b)",
    re.I,
)


DRAFT_FORM_TEXT = re.compile(r"submit a draft", re.I)
FILE_INPUT = 'input[type="file"]'


def draft_form_present(page: Any) -> bool:
    """The brand wants a draft approved before posting: the form is headed or has a button "Submit a draft ..." (any
    case), has a file input and has no link input. Visible structure only; the wording alone never decides."""
    try:
        named = (page.get_by_role("heading", name=DRAFT_FORM_TEXT).count() > 0
                 or page.get_by_role("button", name=DRAFT_FORM_TEXT).count() > 0
                 or DRAFT_FORM_TEXT.search(_body_text(page)) is not None)
        return bool(named and page.locator(FILE_INPUT).count() > 0 and page.locator(URL_INPUT).count() == 0)
    except Exception:
        return False


def _raise_if_draft_form(page: Any, evidence: Path) -> None:
    if draft_form_present(page):
        B.save_evidence(page, evidence, "draft-form")
        stop = CampaignPaused(f"{campaignstatus.PAUSED_REF}{campaignstatus.DRAFT_REASON}")
        stop.text = campaignstatus.DRAFT_REASON
        raise stop


def _raise_if_intake_closed(page: Any, evidence: Path) -> None:
    line = paused_campaign_line(_body_text(page))
    if line is not None:
        B.save_evidence(page, evidence, "campaign-paused")
        stop = CampaignPaused(f"{campaignstatus.PAUSED_REF}{line}")
        stop.text = line
        raise stop


def paused_campaign_line(body_text: str) -> str | None:
    """Return a visible reason for a disabled intake control, if the page gives one."""
    pause: str | None = None
    for raw in (body_text or "").splitlines():
        line = " ".join(raw.split())
        if campaignstatus.shows_closed_intake(line):
            return line[:200]
        if PAUSED_CAMPAIGN_TEXT.match(line) and (pause is None or pause.lower() == "paused"):
            pause = line[:200]
    return pause


def _control_disabled(loc: Any) -> bool:
    try:
        if loc.is_disabled() is True:
            return True
    except Exception:
        pass
    try:
        if loc.is_enabled() is False:
            return True
    except Exception:
        pass
    try:
        if str(loc.get_attribute("aria-disabled") or "").lower() == "true":
            return True
    except Exception:
        pass
    try:
        if loc.get_attribute("disabled") is not None:
            return True
    except Exception:
        pass
    return False


# Hosts that hold the campaign's own footage (from the brief or the members area). Brand social pages are not footage.
_FOOTAGE_HOSTS = ("drive.google.com", "docs.google.com", "dropbox.com", "youtube.com", "youtu.be", "twitch.tv",
                  "mega.nz", "mediafire.com", "wetransfer.com", "we.tl", "vimeo.com", "onedrive.live.com", "1drv.ms",
                  "box.com", "frame.io", "streamable.com", "kick.com")
_NOTION_HOSTS = ("notion.com", "app.notion.com", "www.notion.so", "notion.so")  # plus any host ending .notion.site
_MEDIA_EXT = (".mp4", ".mov", ".mkv", ".webm", ".m4v")
_URL_IN_TEXT = re.compile(r"https?://[^\s)>\]\"'<]+", re.I)


def _is_notion_host(host: str) -> bool:
    return host in _NOTION_HOSTS or host.endswith(".notion.site")


MEMBER_TEXT_MAX = 8000


@dataclass
class MemberPage:
    """status: ok | not_joined | blocked | paused | failed_safe. text is the member text when ok, else ''."""

    status: str
    text: str = ""
    detail: str = ""


@dataclass
class JoinResult:
    """status: joined | already_joined | blocked | needs_owner | failed_safe | paused | unknown_ui.

    joined and already_joined carry footage_urls re-read from the logged-in campaign page (may be empty) and its
    member_text (whitespace collapsed, cut to MEMBER_TEXT_MAX characters)."""

    status: str
    footage_urls: list[str] = field(default_factory=list)
    detail: str = ""
    requires_sound: bool = False  # the campaign page says clips must use one of its approved sounds
    member_text: str = ""  # joined and already_joined: visible text of the campaign page as a member sees it

    @property
    def ok(self) -> bool:
        return self.status in ("joined", "already_joined")


def footage_links(hrefs: list[str], body_text: str = "") -> list[str]:
    """Pick footage links from a logged-in campaign page: anchors first, then bare URLs in the text.

    Pure function. Keeps links on known footage hosts or direct media files, drops contentrewards.com itself,
    social profile hosts and duplicates, in page order."""
    from urllib.parse import urlparse

    out: list[str] = []
    seen: set[str] = set()
    for raw in [*hrefs, *_URL_IN_TEXT.findall(body_text or "")]:
        url = (raw or "").strip().rstrip(".,;")
        if not url.lower().startswith(("http://", "https://")):
            continue
        p = urlparse(url)
        host = (p.hostname or "").lower()
        if not host or host.endswith("contentrewards.com"):
            continue
        is_media = p.path.lower().endswith(_MEDIA_EXT)
        on_host = _is_notion_host(host) or any(host == h or host.endswith("." + h) for h in _FOOTAGE_HOSTS)
        if host.endswith(("youtube.com", "youtu.be")) and p.path.rstrip("/") in ("", "/feed"):
            continue
        if not (on_host or is_media):
            continue
        key = url.split("#")[0]
        if key in seen:
            continue
        seen.add(key)
        out.append(url)
    return out


def _read_footage(page: Any) -> list[str]:
    try:
        hrefs = page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)")  # SELECTOR-UNVERIFIED
    except Exception:
        hrefs = []
    return footage_links(list(hrefs or []), _body_text(page))


def _member_text(page: Any) -> str:
    """Visible text of the open campaign page, whitespace collapsed, cut to MEMBER_TEXT_MAX characters."""
    return re.sub(r"\s+", " ", _body_text(page)).strip()[:MEMBER_TEXT_MAX]


def _open_campaign(page: Any, campaign_url: str, evidence: Path, label: str, cfg: Any = None) -> None:
    page.goto(campaign_url, wait_until="domcontentloaded", timeout=120_000)
    page.wait_for_timeout(3000)
    B.ensure_clear(page, "contentrewards", evidence, label)
    if page.locator(LOGGED_OUT_LINK).count() > 0 and page.get_by_role("link", name=re.compile(r"sign in|log in", re.I)).count() > 0:
        B.save_evidence(page, evidence, f"{label}-logged-out")
        raise BlockedError("login_required", "contentrewards shows sign in links")
    dismiss_popups(page, evidence, cfg=cfg)  # an announcement modal must not hide the join button or the footage


def _joined_now(page: Any) -> bool:
    return bool(JOINED_TEXT.search(_body_text(page)))


def _record_marketplace_block(cfg: Any, e: BlockedError) -> None:
    from autoclip import db

    conn = db.connect(cfg)
    try:
        db.record_event(conn, ACCOUNT_KEY, e.kind, e.detail[:500])
    finally:
        conn.close()


def _marketplace_stopped(cfg: Any) -> datetime | None:
    from autoclip import db
    from autoclip.post import pacing

    conn = db.connect(cfg)
    try:
        until, _half = pacing.block_state(conn, cfg, ACCOUNT_KEY)
    finally:
        conn.close()
    return until if until is not None and until > pacing.now_naive(cfg) else None


def join_campaign(cfg: Any, campaign_url: str) -> JoinResult:
    """Join one Content Rewards campaign through the owner's logged-in marketplace profile, then re-read the
    campaign page for footage links. Click only. Call from plain synchronous code (the loop runs it in a thread).
    """
    if cfg.pause_file.exists():
        return JoinResult("paused", detail="PAUSE file present")
    stopped = _marketplace_stopped(cfg)
    if stopped is not None:
        return JoinResult("blocked", detail=f"marketplace session stopped until {stopped:%Y-%m-%d %H:%M}")

    evidence = cfg.home / "evidence" / "join" / f"{re.sub(r'[^A-Za-z0-9_-]', '_', campaign_url[-40:])}-{datetime.now():%Y%m%d-%H%M%S}"
    evidence.mkdir(parents=True, exist_ok=True)
    try:
        with B.browser_locks(cfg.home, ACCOUNT_KEY):
            with B.open_profile(_profile_dir(cfg), cfg=cfg) as (ctx, page):
                _open_campaign(page, campaign_url, evidence, "campaign", cfg)
                sound = page_requires_sound(page)
                B.pause(1.5, 4.0)
                B.save_evidence(page, evidence, "campaign")
                if _joined_now(page):
                    return JoinResult("already_joined", _read_footage(page), "campaign page already shows a joined state",
                                      requires_sound=sound, member_text=_member_text(page))
                if APPLY_ONLY_TEXT.search(_body_text(page)):
                    return JoinResult("needs_owner", detail="campaign needs an application, owner must apply by hand", requires_sound=sound)

                terms = join_needs_owner(_body_text(page))
                if terms:
                    B.save_evidence(page, evidence, "join-needs-owner")
                    return JoinResult("needs_owner", detail=f"campaign page asks for: {terms}", requires_sound=sound)

                btn = page.get_by_role("button", name=JOIN_BUTTON)
                if btn.count() == 0:
                    btn = page.get_by_role("link", name=JOIN_BUTTON)
                if btn.count() == 0:
                    B.save_evidence(page, evidence, "no-join-button")
                    return JoinResult("unknown_ui", detail="no join button found (UI changed, or the campaign is closed)", requires_sound=sound)
                if _control_disabled(btn.first):
                    paused_line = paused_campaign_line(_body_text(page))
                    if paused_line is not None:
                        B.save_evidence(page, evidence, "campaign-paused")
                        return JoinResult("paused", detail=paused_line, requires_sound=sound)
                B.human_click(page, btn.first)
                B.pause(1.5, 3.0)
                B.ensure_clear(page, "contentrewards", evidence, "after-join-click")

                dialog = page.locator('[role="dialog"]')
                if dialog.count() > 0 and not _joined_now(page):
                    terms = join_needs_owner("\n".join(dialog.all_inner_texts()))
                    if terms:
                        B.save_evidence(page, evidence, "dialog-needs-owner")
                        return JoinResult("needs_owner", detail=f"join dialog asks for: {terms}", requires_sound=sound)
                    confirm = dialog.get_by_role("button", name=JOIN_CONFIRM)
                    if confirm.count() == 0:
                        B.save_evidence(page, evidence, "dialog-no-confirm")
                        return JoinResult("needs_owner", detail="join dialog has no plain confirm button (terms or form?)", requires_sound=sound)
                    target = confirm.last
                    try:
                        disabled = target.is_disabled()
                    except Exception:
                        disabled = False
                    if disabled:
                        B.save_evidence(page, evidence, "dialog-confirm-disabled")
                        return JoinResult("needs_owner", detail="join confirm is disabled (a terms checkbox needs the owner)", requires_sound=sound)
                    B.human_click(page, target)
                    B.pause(1.5, 3.0)
                    B.ensure_clear(page, "contentrewards", evidence, "after-join-confirm")

                end = time.monotonic() + 25
                joined = False
                while time.monotonic() < end:
                    page.wait_for_timeout(1000)
                    if _joined_now(page):
                        joined = True
                        break
                if not joined:
                    B.save_evidence(page, evidence, "join-unconfirmed")
                    return JoinResult("failed_safe", detail="no joined state seen after the join click", requires_sound=sound)
                # Re-read from the logged-in session: a fresh load shows what members see behind the join wall.
                _open_campaign(page, campaign_url, evidence, "after-join", cfg)
                sound = sound or page_requires_sound(page)
                B.pause(1.0, 2.5)
                B.save_evidence(page, evidence, "joined")
                return JoinResult("joined", _read_footage(page), "joined", requires_sound=sound, member_text=_member_text(page))
    except B.ProfileBusy as e:  # try later: not a failure, not a block
        return JoinResult("paused", detail=f"profile busy: {e}"[:300])
    except BlockedError as e:
        _record_marketplace_block(cfg, e)
        return JoinResult("blocked", detail=f"{e.kind}: {e.detail}"[:300])
    except StepError as e:
        return JoinResult("failed_safe", detail=f"step failed: {e}"[:300])
    except Exception as e:  # noqa: BLE001
        return JoinResult("failed_safe", detail=f"{type(e).__name__}: {e}"[:300])


def read_campaign_footage(cfg: Any, campaign_url: str) -> JoinResult:
    """Read-only: open an already joined campaign in the logged-in profile and collect footage links."""
    if cfg.pause_file.exists():
        return JoinResult("paused", detail="PAUSE file present")
    stopped = _marketplace_stopped(cfg)
    if stopped is not None:
        return JoinResult("blocked", detail=f"marketplace session stopped until {stopped:%Y-%m-%d %H:%M}")
    evidence = cfg.home / "evidence" / "join" / f"read-{datetime.now():%Y%m%d-%H%M%S}"
    evidence.mkdir(parents=True, exist_ok=True)
    try:
        with B.browser_locks(cfg.home, ACCOUNT_KEY):
            with B.open_profile(_profile_dir(cfg), cfg=cfg) as (ctx, page):
                _open_campaign(page, campaign_url, evidence, "read", cfg)
                sound = page_requires_sound(page)
                B.pause(1.0, 2.5)
                return JoinResult("already_joined", _read_footage(page), "re-read", requires_sound=sound,
                                  member_text=_member_text(page))
    except B.ProfileBusy as e:  # try later: not a failure, not a block
        return JoinResult("paused", detail=f"profile busy: {e}"[:300])
    except BlockedError as e:
        _record_marketplace_block(cfg, e)
        return JoinResult("blocked", detail=f"{e.kind}: {e.detail}"[:300])
    except Exception as e:  # noqa: BLE001
        return JoinResult("failed_safe", detail=f"{type(e).__name__}: {e}"[:300])


def read_member_page(cfg: Any, campaign_url: str) -> MemberPage:
    """Read-only: open the campaign in the logged-in marketplace profile (same pause, stop, lock and block handling
    as the start of join_campaign), click nothing, and return its text as a member sees it. status ok when the page
    shows a joined state, not_joined (no text) when it does not."""
    if cfg.pause_file.exists():
        return MemberPage("paused", detail="PAUSE file present")
    stopped = _marketplace_stopped(cfg)
    if stopped is not None:
        return MemberPage("blocked", detail=f"marketplace session stopped until {stopped:%Y-%m-%d %H:%M}")
    evidence = cfg.home / "evidence" / "join" / f"member-{datetime.now():%Y%m%d-%H%M%S}"
    evidence.mkdir(parents=True, exist_ok=True)
    try:
        with B.browser_locks(cfg.home, ACCOUNT_KEY):
            with B.open_profile(_profile_dir(cfg), cfg=cfg) as (ctx, page):
                _open_campaign(page, campaign_url, evidence, "member", cfg)
                B.pause(1.0, 2.5)
                if not _joined_now(page):
                    return MemberPage("not_joined", detail="campaign page shows no joined state")
                return MemberPage("ok", _member_text(page))
    except B.ProfileBusy as e:  # try later: not a failure, not a block
        return MemberPage("paused", detail=f"profile busy: {e}"[:300])
    except BlockedError as e:
        _record_marketplace_block(cfg, e)
        return MemberPage("blocked", detail=f"{e.kind}: {e.detail}"[:300])
    except Exception as e:  # noqa: BLE001
        return MemberPage("failed_safe", detail=f"{type(e).__name__}: {e}"[:300])
