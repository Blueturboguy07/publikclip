"""Content Rewards "Before you submit" rules gate (spec only).

Spec: hold-spec.md. After "Submit clip" on a campaign page a modal titled "Before you submit" may cover the
page. It shows the campaign rules and one control, "Hold to confirm", that needs a real press and hold. The
link input appears only after it. The bot may confirm the modal only when the clip passes the rule check.

Harness. conftest.py swaps patchright for a recording fake, which cannot show a page. This module loads the REAL
patchright (the one in the project venv), drives the REAL Chrome headless (channel "chrome") and serves a fake
contentrewards.com campaign page from request interception (no network), the same approach as
test_instagram_create_entry.py. The public entry point `autoclip.submit.submit(conn, cfg, post_id,
campaign_id) -> Submission` and the real `browser.open_profile` run unchanged; only the library import is
redirected to a shim that forces headless and installs the fake site on the new context. Human pauses
(`browser.pause`, `browser.presence`) are zeroed. Real waits (the hold itself) are NOT faked: a hold needing
9000 ms really takes 9 s of pointer-down time.

The fake page implements a true press-and-hold. The modal closes and the link input appears only if pointerdown
is held on "Hold to confirm" for at least `hold_ms` (a page parameter). A plain click or a short press does
nothing (releasing early, leaving the button or a pointer cancel resets the hold). The page reports, with
timestamps from the browser clock: pointerdown, pointerup, click (on the hold button), confirmed (the modal
closed), modal_shown, link_filled (the input received the post url), submit_click and load.

What this module cannot pin, and does not fake:
  * The real brief/rules checker that decides "violation" is the project's existing brief checker. Its public
    shape is not in the spec, so rule violations here are expressed through the one brief checker that is public
    and pure: the length limits a brief asks for ("15 to 30 seconds", see autoclip.clip.parse_brief_limits)
    against the clip's duration_s. A banned hashtag or a missing required element is not tested because the spec
    does not say where such rules would be read from.
  * The selectors of the existing (no modal) flow are whatever the current code already accepts; this page offers
    the plain elements a Content Rewards page has (a "Submit clip" button, a link input, a "Confirm" button, a
    status region that reads "Submitted"). An accepted submit closes the submit form (the link input is no longer
    visible) and shows the status text outside it (submit spec section 3: a form still open means a refusal).
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from conftest import make_campaign

HOST = "contentrewards.com"
CAMPAIGN_ID = "0d9a53a2-6b0f-4a39-8a7e-3a1f0c1e7c11"
CAMPAIGN_URL = f"https://{HOST}/c/campaigns/{CAMPAIGN_ID}"
POST_URL = "https://www.instagram.com/reel/GATE123xyz/"

RULES = (
    "Campaign rules\n"
    "1. Clips must be 15 to 30 seconds long.\n"
    "2. Credit the podcast in the caption.\n"
    "3. No re-uploads of other creators' clips."
)

def _real_patchright():
    from realbrowser import real_patchright

    return real_patchright()


# ------------------------------------------------------------------------------------------------ the fake page
PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Campaign</title>
<style>
body{margin:0;font:14px sans-serif;padding:24px}
[hidden]{display:none !important}
#modal{position:fixed;left:200px;top:80px;width:520px;background:#fff;border:1px solid #444;padding:20px;z-index:9999}
#hold{padding:14px 28px;font-size:16px;user-select:none;touch-action:none}
#link{width:420px;padding:6px}
</style></head><body>
<h1>Clip the Daily Podcast</h1>
<p>Submit your clip for this campaign.</p>
<button id="open">Submit clip</button>
<div id="modal" role="dialog" aria-modal="true" aria-label="Before you submit" hidden>
  <h2>Before you submit</h2>
  __BODY__
  <button id="hold" type="button">Hold to confirm</button>
</div>
<div id="form" role="dialog" aria-label="Submit clip" hidden>
  <label for="link">Link to your post</label>
  <input id="link" type="url" name="link" placeholder="Paste the link to your post">
  <button id="send" type="button">Confirm</button>
</div>
<div id="status" role="status" aria-live="polite"></div>
<script>
const HOLD_MS = __HOLD_MS__, MODAL = __MODAL__, DELAY = __DELAY__;
const beacon = (name, d) => fetch('/__t/' + name + '?d=' + encodeURIComponent(d || '') + '&t=' + Date.now(), {keepalive: true}).catch(() => {});
beacon('load');
const $ = (id) => document.getElementById(id);
let down = null, timer = null, closed = false;
function showForm() { $('form').hidden = false; }
function closeModal() {
  closed = true; $('modal').hidden = true; beacon('confirmed', String(Date.now() - down)); showForm();
}
function cancelHold(why) {
  if (down === null) return;
  clearTimeout(timer); timer = null;
  beacon('hold_cancelled', why + ':' + (Date.now() - down)); down = null;
}
$('open').addEventListener('click', () => {
  beacon('open_click');
  if (!MODAL) { showForm(); return; }
  setTimeout(() => { $('modal').hidden = false; beacon('modal_shown'); }, DELAY);
});
const hold = $('hold');
hold.addEventListener('pointerdown', (e) => {
  beacon('pointerdown', e.pointerType);
  down = Date.now();
  timer = setTimeout(() => { if (down !== null && !closed) { closeModal(); } }, HOLD_MS);
});
hold.addEventListener('pointerup', () => { beacon('pointerup', String(down === null ? -1 : Date.now() - down)); cancelHold('released'); });
hold.addEventListener('pointercancel', () => cancelHold('cancel'));
hold.addEventListener('pointerleave', () => cancelHold('left'));
hold.addEventListener('click', () => beacon('click'));  // a click alone never confirms
$('link').addEventListener('input', () => beacon('link_filled', $('link').value));
$('send').addEventListener('click', () => {
  beacon('submit_click', $('link').value);
  $('form').hidden = true;  // an accepting site closes the submit form (the link input is gone) ...
  $('status').textContent = 'Submitted';  // ... and shows its success text outside the form
});
</script></body></html>"""

MODAL_BODY = "<p>__RULES__</p><p>Hold the button to confirm you've read this. Clips that ignore it may be rejected.</p>"


class Site:
    """The fake contentrewards.com.

    modal      show the "Before you submit" modal after "Submit clip" (False: the link input opens at once)
    hold_ms    pointer-down time the page needs before it confirms (a never-confirming page uses a huge number)
    rules      the rules text inside the modal
    body       full modal body override (an unreadable modal that carries no rules text at all)
    delay_ms   how long after the click the modal appears
    """

    def __init__(self, *, modal: bool = True, hold_ms: int = 1500, rules: str = RULES, body: str | None = None,
                 delay_ms: int = 0):
        self.modal, self.hold_ms, self.rules, self.body, self.delay_ms = modal, hold_ms, rules, body, delay_ms
        self.events: list[tuple[str, str, float]] = []
        self.launch_kwargs: list[dict] = []

    def html(self) -> str:
        body = self.body if self.body is not None else MODAL_BODY.replace("__RULES__", self.rules.replace("\n", "<br>"))
        return (PAGE.replace("__BODY__", body).replace("__HOLD_MS__", str(self.hold_ms))
                .replace("__MODAL__", "true" if self.modal else "false").replace("__DELAY__", str(self.delay_ms)))

    # --- events
    def names(self) -> list[str]:
        return [e[0] for e in self.events]

    def all(self, name: str) -> list[tuple[str, str, float]]:
        return [e for e in self.events if e[0] == name]

    def first(self, name: str):
        return next((e for e in self.events if e[0] == name), None)

    def holds(self) -> list[tuple[float, float]]:
        """(pointerdown time, pointerup time) pairs, in order, browser clock seconds."""
        downs, ups = self.all("pointerdown"), self.all("pointerup")
        return [(d[2], u[2]) for d, u in zip(downs, ups)]

    # --- wiring
    def install(self, ctx) -> None:
        ctx.route("**/*", self._route)

    def _route(self, route) -> None:
        u = urlparse(route.request.url)
        if u.hostname not in (HOST, "www." + HOST):
            route.abort()
            return
        if u.path.startswith("/__t/"):
            q = parse_qs(u.query)
            self.events.append((u.path[len("/__t/"):], (q.get("d") or [""])[0], float((q.get("t") or ["0"])[0]) / 1000.0))
            route.fulfill(status=204, body="")
        elif u.path.startswith("/c/campaigns/"):
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self.html())
        else:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body></body></html>")


@pytest.fixture(autouse=True)
def guards():
    """Override of conftest's guard: this module needs a real browser (subprocess and sockets for the driver)."""
    return None


@pytest.fixture
def env(make_env):
    e = make_env()
    e.seed.campaign(make_campaign(id="cr-1", url=CAMPAIGN_URL, required_tags=[], required_mentions=[],
                                  brief_text="Clip the best moments of the podcast episode."))
    return e


def clip_json(duration_s: float) -> str:
    from autoclip.types import ClipRecord

    rec = ClipRecord(id="clip-gate", campaign_id="cr-1", source_sha256="sha-gate", path="/tmp/clip-gate.mp4",
                     duration_s=duration_s, caption_text="Clip from @acmepod", hashtags=["#acme"])
    return json.dumps(dataclasses.asdict(rec))


@pytest.fixture
def make_post(env, public):
    """make_post(duration_s) -> id of a fresh, public, published post whose clip is `duration_s` long."""
    from loopkit import utcnow

    public.result = True
    counter = [0]

    def _make(duration_s: float = 22.0) -> int:
        counter[0] += 1
        pid = env.seed.post("ig1", utcnow() - timedelta(minutes=5), key=f"k-gate-{counter[0]}", post_url=POST_URL,
                            post_id="GATE123xyz", verified_public=1, short_confirmed=1)
        env.conn.execute("UPDATE clips SET json=? WHERE id=(SELECT clip_id FROM posts WHERE id=?)",
                         (clip_json(duration_s), pid))
        env.conn.commit()
        return pid

    return _make


@pytest.fixture
def run_submit(env, monkeypatch):
    """run_submit(site, post_id) -> Submission, running the public submit() against the fake site in real Chrome."""
    from autoclip.post import browser as B

    monkeypatch.setattr(B, "pause", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)

    def run(site: Site, post_id: int):
        import autoclip.submit as submod

        from realbrowser import patched_browser

        with patched_browser(monkeypatch, site):
            return submod.submit(env.conn, env.cfg, post_id, "cr-1")

    return run


# ------------------------------------------------------------------------------------------------ observers
def sub_rows(env, post_id):
    return env.rows("SELECT status, marketplace_ref FROM submissions WHERE post_id=?", (post_id,))


def needs_you_lines(env) -> list[str]:
    p = env.cfg.logs_dir / "needs-you.md"
    return [l for l in p.read_text(encoding="utf-8").splitlines() if l.startswith("- ")] if p.exists() else []


def gate_lines(env) -> list[str]:
    return [l for l in needs_you_lines(env) if "rules gate" in l.lower()]


def log_records(env) -> list[dict]:
    out: list[dict] = []
    if env.cfg.logs_dir.exists():
        for p in sorted(env.cfg.logs_dir.glob("*.jsonl")):
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


def modal_files(env) -> list[Path]:
    return sorted(env.home.rglob("rules-modal.txt"))


def gate_confirmed_events(env) -> list[dict]:
    return [r for r in log_records(env) if str(r.get("msg", "")).strip().lower() == "rules gate confirmed"]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha_candidates(text: str) -> set[str]:
    """The saved text may differ from the page text by surrounding whitespace only."""
    return {sha(text), sha(text.strip()), sha(text.rstrip("\n")), sha(text.strip() + "\n")}


def why(result) -> str:
    return str(getattr(result, "marketplace_ref", "") or "")


def assert_gate_refused(env, site, result, pid):
    assert result.status == "failed_safe", f"status={result.status!r} why={why(result)!r}"
    assert why(result).startswith("rules gate:"), f"why={why(result)!r}"
    assert site.all("pointerdown") == [], f"the hold button was pressed without a passed rule check: {site.events}"
    assert site.all("click") == [], "the hold button was clicked"
    assert "confirmed" not in site.names()
    assert "link_filled" not in site.names() and "submit_click" not in site.names()
    assert sub_rows(env, pid) == [], "a refused gate must not leave a submission row"


# ------------------------------------------------------------------------------------------------ harness self check
def test_the_fake_page_only_confirms_on_a_real_hold_not_on_a_click_or_a_short_press():
    """Guards the harness itself: a plain click and a short press leave the modal open, a long press closes it."""
    real = _real_patchright()["sync_api"]
    site = Site(hold_ms=1200)
    with real.sync_playwright() as pw, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        ctx = pw.chromium.launch_persistent_context(user_data_dir=profile, channel="chrome", headless=True)
        try:
            site.install(ctx)
            page = ctx.new_page()
            page.goto(CAMPAIGN_URL)
            page.click("#open")
            page.wait_for_selector("#modal", state="visible")
            page.click("#hold")  # a plain click
            page.wait_for_timeout(1600)
            assert page.is_visible("#modal") and not page.is_visible("#link")
            box = page.locator("#hold").bounding_box()
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            page.mouse.down()
            page.wait_for_timeout(600)
            page.mouse.up()  # a short press
            page.wait_for_timeout(1200)
            assert page.is_visible("#modal") and not page.is_visible("#link")
            page.mouse.down()
            page.wait_for_timeout(1700)  # a real hold
            assert not page.is_visible("#modal") and page.is_visible("#link")
            page.mouse.up()
        finally:
            ctx.close()


# ------------------------------------------------------------------------------------------------ rules_allow (unit)
def _clip(duration_s: float):
    from autoclip.types import ClipRecord

    return ClipRecord(id="c1", campaign_id="cr-1", source_sha256="s", path="/tmp/x.mp4", duration_s=duration_s,
                      caption_text="Clip from @acmepod", hashtags=["#acme"])


def _rules_allow():
    from autoclip.submit.contentrewards import rules_allow

    return rules_allow


def test_rules_allow_allows_a_clip_that_meets_the_rules():
    ok, reason = _rules_allow()(RULES, _clip(22.0), make_campaign())
    assert ok is True, f"a 22 s clip against '15 to 30 seconds' was refused: {reason!r}"
    assert isinstance(reason, str)


def test_rules_allow_refuses_a_clip_the_rules_violate_and_says_why():
    for duration in (45.0, 9.0):  # too long, too short
        ok, reason = _rules_allow()(RULES, _clip(duration), make_campaign())
        assert ok is False, f"a {duration} s clip against '15 to 30 seconds' was allowed"
        assert isinstance(reason, str) and reason.strip(), "a refusal needs a reason the owner can read"
        assert reason != "rules text unreadable", "readable rules are not 'unreadable'"


def test_rules_allow_checks_the_modal_text_not_only_the_stored_brief():
    # The campaign's own brief says nothing about length; only the modal text does.
    camp = make_campaign(brief_text="Clip the best moments of the podcast episode.")
    ok, _ = _rules_allow()("Before you submit\nClips must be at most 20 seconds long. Hold to confirm.", _clip(35.0), camp)
    assert ok is False


@pytest.mark.parametrize("text", [None, "", "   ", "\n\n\t  \n", "Before you submit\nHold to confirm", "x" * 39])
def test_rules_allow_refuses_empty_or_unreadable_rules_text(text):
    ok, reason = _rules_allow()(text, _clip(22.0), make_campaign())
    assert ok is False
    assert reason == "rules text unreadable"


def test_rules_allow_readable_text_at_the_40_character_boundary_is_not_unreadable():
    text = "Rules: keep it clean and credit the show."  # 41 characters, nothing a clip could violate
    assert len(text) >= 40
    ok, reason = _rules_allow()(text, _clip(22.0), make_campaign())
    assert reason != "rules text unreadable"
    assert ok is True, reason


def test_rules_allow_does_not_raise_on_odd_input():
    for text in ("\x00" * 100, "é" * 500, "Clips must be 15 to 30 seconds. " * 2000):
        ok, reason = _rules_allow()(text, _clip(22.0), make_campaign())
        assert isinstance(ok, bool) and isinstance(reason, str)


# ------------------------------------------------------------------------------------------------ 1. no modal
def test_no_modal_the_flow_is_unchanged_and_the_link_is_submitted(env, make_post, run_submit):
    site = Site(modal=False)
    pid = make_post(22.0)
    started = time.monotonic()
    result = run_submit(site, pid)
    assert result.status == "submitted", f"status={result.status!r} why={why(result)!r} events={site.names()}"
    assert "submit_click" in site.names(), f"the link was never sent; events={site.names()}"
    assert site.first("submit_click")[1] == POST_URL
    assert site.all("pointerdown") == [] and site.all("click") == []
    assert modal_files(env) == [], "no modal means no rules-modal.txt"
    assert gate_confirmed_events(env) == []
    assert gate_lines(env) == []
    assert len(sub_rows(env, pid)) == 1
    assert time.monotonic() - started < 90  # the look for a modal is capped at 5 s


def test_no_modal_a_clip_the_rules_would_refuse_is_not_blocked(env, make_post, run_submit):
    # With no modal there are no rules to check; the gate must not invent a refusal from nothing.
    site = Site(modal=False)
    pid = make_post(45.0)
    result = run_submit(site, pid)
    assert result.status == "submitted", f"status={result.status!r} why={why(result)!r}"


# ------------------------------------------------------------------------------------------------ 2. modal, clip passes
def test_modal_and_a_passing_clip_is_held_until_the_modal_closes_and_the_link_is_submitted(env, make_post, run_submit):
    site = Site(hold_ms=1500)
    pid = make_post(22.0)
    result = run_submit(site, pid)

    assert result.status == "submitted", f"status={result.status!r} why={why(result)!r} events={site.names()}"
    assert "modal_shown" in site.names()
    holds = site.holds()
    assert len(holds) == 1, f"one hold expected, got {holds}"
    down, up = holds[0]
    assert up - down >= 1.5, f"pointer was down for {up - down:.2f} s, the page needs 1.5 s"
    confirmed = site.first("confirmed")
    assert confirmed is not None, "the modal never closed"
    assert 0 <= up - confirmed[2] <= 1.5, "the pointer must be released soon after the modal disappears"
    filled = site.first("link_filled")
    assert filled is not None and filled[2] >= confirmed[2], "the link input is only usable after the hold"
    assert site.first("submit_click")[1] == POST_URL
    assert len(sub_rows(env, pid)) == 1


def test_modal_text_is_saved_as_evidence_and_kept_on_the_result(env, make_post, run_submit):
    site = Site(hold_ms=1000)
    pid = make_post(22.0)
    result = run_submit(site, pid)
    assert result.status == "submitted", f"status={result.status!r} why={why(result)!r}"

    files = modal_files(env)
    assert len(files) == 1, f"expected one rules-modal.txt, found {files}"
    saved = files[0].read_text(encoding="utf-8")
    for needle in ("Before you submit", "15 to 30 seconds", "Credit the podcast", "Hold the button to confirm"):
        assert needle in saved, f"{needle!r} missing from the saved modal text: {saved!r}"
    rules_text = getattr(result, "rules_text", None)
    assert rules_text is not None, "the result must carry rules_text"
    assert rules_text.strip() == saved.strip()


def test_a_confirmed_gate_logs_one_info_event_with_post_campaign_and_the_sha256_of_the_rules_text(env, make_post, run_submit):
    site = Site(hold_ms=1000)
    pid = make_post(22.0)
    result = run_submit(site, pid)
    assert result.status == "submitted", f"status={result.status!r} why={why(result)!r}"

    events = gate_confirmed_events(env)
    assert len(events) == 1, f"expected one 'rules gate confirmed' event, got {events}"
    ev = events[0]
    assert ev.get("level") == "info"
    assert str(ev.get("post_id")) == str(pid), f"post id missing from {ev}"
    assert ev.get("campaign_id") == "cr-1", f"campaign id missing from {ev}"
    flat = json.dumps(ev)
    saved = modal_files(env)[0].read_text(encoding="utf-8")
    assert any(h in flat for h in sha_candidates(saved)), f"sha256 of the rules text not in the event: {ev}"
    assert any(h in flat for h in sha_candidates(result.rules_text)), "event hash does not match result.rules_text"


def test_the_modal_may_appear_a_couple_of_seconds_after_the_click(env, make_post, run_submit):
    site = Site(hold_ms=1000, delay_ms=2500)  # inside the 5 s look window
    pid = make_post(22.0)
    result = run_submit(site, pid)
    assert result.status == "submitted", f"status={result.status!r} why={why(result)!r} events={site.names()}"
    assert len(site.holds()) == 1 and "confirmed" in site.names()
    assert len(modal_files(env)) == 1 and len(gate_confirmed_events(env)) == 1


# ------------------------------------------------------------------------------------------------ 3. modal, clip violates
def test_rules_the_clip_violates_never_get_a_pointerdown_and_fail_safe(env, make_post, run_submit):
    site = Site(hold_ms=1500)
    pid = make_post(45.0)  # rules say 15 to 30 seconds
    result = run_submit(site, pid)
    assert_gate_refused(env, site, result, pid)
    files = modal_files(env)  # what the rules said is kept as evidence even when refused
    assert len(files) == 1 and "15 to 30 seconds" in files[0].read_text(encoding="utf-8")
    assert "15 to 30 seconds" in (getattr(result, "rules_text", "") or "")
    assert gate_confirmed_events(env) == []


def test_a_refused_gate_tells_the_owner_once_and_does_not_retry_by_itself(env, make_post, run_submit):
    site = Site(hold_ms=1500)
    pid = make_post(45.0)
    first = run_submit(site, pid)
    assert_gate_refused(env, site, first, pid)
    assert len(gate_lines(env)) == 1, f"owner must be told once, got {needs_you_lines(env)}"
    assert len(site.all("load")) == 1, "one page visit, no second attempt inside the same submit"

    # the schedule asks again: the post is not retried automatically and the owner is not told twice
    again = run_submit(site, pid)
    assert again.status == "failed_safe" and why(again).startswith("rules gate:"), f"{again}"
    assert len(site.all("load")) == 1, "a refused post must not open the marketplace again by itself"
    assert site.all("pointerdown") == []
    assert len(gate_lines(env)) == 1, needs_you_lines(env)


def test_a_refusal_on_one_post_does_not_block_another_post_that_passes(env, make_post, run_submit):
    bad, good = make_post(45.0), make_post(22.0)
    site = Site(hold_ms=1000)
    refused = run_submit(site, bad)
    assert_gate_refused(env, site, refused, bad)
    ok = run_submit(site, good)
    assert ok.status == "submitted", f"status={ok.status!r} why={why(ok)!r}"
    assert len(site.holds()) == 1


def test_rules_text_the_bot_cannot_read_is_refused_the_same_way(env, make_post, run_submit):
    # The modal shows its heading and the button only: fewer than 40 readable characters.
    site = Site(hold_ms=1500, body="")
    pid = make_post(22.0)
    result = run_submit(site, pid)
    assert_gate_refused(env, site, result, pid)
    assert "rules text unreadable" in why(result)
    assert len(gate_lines(env)) == 1
    assert gate_confirmed_events(env) == []


# ------------------------------------------------------------------------------------------------ 4. hard holds
def test_a_hold_needing_nine_seconds_succeeds_on_the_second_twelve_second_attempt(env, make_post, run_submit):
    site = Site(hold_ms=9000)
    pid = make_post(22.0)
    result = run_submit(site, pid)

    assert result.status == "submitted", f"status={result.status!r} why={why(result)!r} events={site.names()}"
    holds = site.holds()
    assert len(holds) == 2, f"expected a first 8 s hold and one retry, got {holds}"
    (d1, u1), (d2, u2) = holds
    assert 7.5 <= u1 - d1 <= 9.0, f"first hold lasted {u1 - d1:.2f} s, the spec says 8 s"
    assert 9.0 <= u2 - d2 <= 13.5, f"second hold lasted {u2 - d2:.2f} s, it must outlast 9 s and stay near 12 s"
    assert len(site.all("confirmed")) == 1
    assert site.first("submit_click")[1] == POST_URL
    assert len(gate_confirmed_events(env)) == 1


def test_a_hold_that_never_confirms_fails_safe_after_exactly_two_attempts(env, make_post, run_submit):
    site = Site(hold_ms=10_000_000)  # the page never lets go of the modal
    pid = make_post(22.0)
    result = run_submit(site, pid)

    assert result.status == "failed_safe", f"status={result.status!r} why={why(result)!r}"
    assert why(result) == "rules gate: hold did not confirm", why(result)
    holds = site.holds()
    assert len(holds) == 2, f"expected exactly two holds (8 s then 12 s), got {holds}"
    (d1, u1), (d2, u2) = holds
    assert 7.5 <= u1 - d1 <= 9.0, f"first hold lasted {u1 - d1:.2f} s"
    assert 11.5 <= u2 - d2 <= 13.5, f"second hold lasted {u2 - d2:.2f} s"
    assert "confirmed" not in site.names()
    assert "link_filled" not in site.names() and "submit_click" not in site.names()
    assert gate_confirmed_events(env) == [], "nothing was confirmed, so no confirmed event"
    assert sub_rows(env, pid) == []


# ------------------------------------------------------------------------------------------------ 5. never a plain click
def test_every_press_on_the_button_is_a_long_hold_never_a_tap(env, make_post, run_submit):
    site = Site(hold_ms=9000)
    pid = make_post(22.0)
    run_submit(site, pid)
    assert site.holds(), "the button was never pressed"
    for down, up in site.holds():
        assert up - down >= 5.0, f"a press of {up - down:.2f} s is a tap, not a hold"
    assert len(site.all("pointerdown")) == len(site.all("pointerup")), "every pointerdown must be released"
