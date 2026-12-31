"""Content Rewards submit form: accept box, enabled confirm button, real confirmation (spec only).

Spec: submitfix-spec.md. The "Submit clip" modal holds the link input, the line "2 accounts can't be used here",
a four line checklist (spinners for about 2 s after the link is typed, then ticks), ONE checkbox "I've read the
requirements and accept that non-compliant clips may be auto-rejected." and a "Submit clip" button. Pressing it with
the box unticked keeps the modal open and marks the box invalid. The bot used to read the word "submitted" in the
checklist line "Not already submitted to a campaign" as a success and recorded a submission the site never took.

Harness. Same approach as test_contentrewards_rules_gate.py: the REAL patchright and Chrome (headless) through the
shared tests/realbrowser.py, a fake contentrewards.com served from request interception (no network), the public
`autoclip.submit.submit` entry point and the real `browser.open_profile`. The page is real HTML and JS; only its
behaviour is configured per test (see `Site`). `autoclip.submit.contentrewards._drive` is wrapped by a pass-through
spy that records what it was handed (a counting `mark_unknown`) and what it returned or raised, then calls the
real function unchanged. Nothing in the page object is mocked.

What the spec leaves open and these tests do not pin: the exact status string a definite retryable failure gets
(only "neither submitted nor unknown, and the same as a failure before the press"), the file names of the
screenshot/html pairs beyond containing the evidence name, and what a "validation message" looks like.
"""
from __future__ import annotations

import dataclasses
import json
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from conftest import make_campaign

HOST = "contentrewards.com"
CAMPAIGN_ID = "0d9a53a2-6b0f-4a39-8a7e-3a1f0c1e7c11"
CAMPAIGN_URL = f"https://{HOST}/c/campaigns/{CAMPAIGN_ID}"
POST_URL = "https://www.instagram.com/reel/FORM123xyz/"

LABEL = "I've read the requirements and accept that non-compliant clips may be auto-rejected."
NEWS_LABEL = "Email me about new campaigns"
CHECKS = [
    "Posted from one of your linked accounts",
    "Not already submitted to a campaign",
    "Posted within the last 30 minutes",
    "Uses the campaign's required sound",
]

# ------------------------------------------------------------------------------------------------ the fake page
PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Campaign</title>
<style>
body{margin:0;font:14px sans-serif;padding:24px}
[hidden]{display:none !important}
#backdrop{position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:900}
#dlg{position:fixed;left:200px;top:40px;width:560px;background:#fff;border:1px solid #444;padding:20px;z-index:1000}
#link{width:440px;padding:6px}
#checks{list-style:none;padding:0}
.ico{display:inline-block;width:14px;height:14px;border-radius:7px;margin-right:6px;vertical-align:middle;background:#bbb}
.ico[data-state=loading]{background:none;border:2px solid #999;border-top-color:transparent;animation:s 1s linear infinite}
.ico[data-state=ok]{background:#2a2}
@keyframes s{to{transform:rotate(360deg)}}
.cb{display:flex;gap:8px;align-items:flex-start;cursor:pointer;margin:8px 0;position:relative}
.cb input.hid{position:absolute;opacity:0;width:1px;height:1px;pointer-events:none}
.cb .box{flex:none;width:18px;height:18px;border:2px solid #888;border-radius:4px;background:#fff}
.cb input.hid:checked + .box, .cb .box[aria-checked=true]{background:#f60;border-color:#f60}
.cb .box.invalid{border-color:#d00}
#send{background:#f60;color:#fff;border:0;padding:10px 22px;font-size:15px}
#send:disabled{background:#ccc}
#chat{position:fixed;left:8px;bottom:8px;width:260px;background:#eef;border:1px solid #99c;padding:8px;z-index:50}
.toast{position:fixed;right:20px;bottom:20px;background:#222;color:#fff;padding:12px 18px;z-index:2000}
</style></head><body>
__WIDGET__
<h1>Clip the Daily Podcast</h1>
<p>Submit your clip for this campaign.</p>
__PRE__
<button id="open">Submit clip</button>
<ul id="mine"></ul>
<div id="backdrop" hidden></div>
<div id="dlg" __DLGATTRS__ hidden>
  <h2 id="dlgh">Submit a clip</h2>
  <label for="link">Link to your post</label><br>
  <input id="link" type="url" name="link" placeholder="Paste the link to your post">
  <p id="accts">2 accounts can't be used here</p>
  <ul id="checks">
    <li><span class="ico" data-state="idle"></span><span>__C0__</span></li>
    <li><span class="ico" data-state="idle"></span><span>__C1__</span></li>
    <li><span class="ico" data-state="idle"></span><span>__C2__</span></li>
    <li><span class="ico" data-state="idle"></span><span>__C3__</span></li>
  </ul>
  __BOXES__
  <button id="send" type="button">Submit clip</button>
</div>
<div id="toasts"></div>
<div id="live" role="status" aria-live="polite"></div>
<script>
const CFG = __CFG__;
const $ = (id) => document.getElementById(id);
const beacon = (name, d) => fetch('/__t/' + name + '?d=' + encodeURIComponent(d || '') + '&t=' + Date.now(), {keepalive: true}).catch(() => {});
beacon('load');
fetch('/api/campaigns/' + CFG.cid).catch(() => {});  // a harmless background GET, never a submission
if ($('chat')) $('chat').querySelector('button').addEventListener('click', () => beacon('widget_send'));
const accept = $('accept'), news = $('news'), send = $('send'), link = $('link');
if (CFG.unticktable) {  // nothing can make this box read as checked: not a click, not a label, not a script
  Object.defineProperty(accept, 'checked', {get() { return false; }, set(v) {}, configurable: true});
}
const isRole = accept && accept.getAttribute('role') === 'checkbox';
const readChecked = (el) => !el ? null : (el.getAttribute('role') === 'checkbox' ? el.getAttribute('aria-checked') === 'true' : el.checked);
if (isRole) {
  const toggle = () => accept.setAttribute('aria-checked', accept.getAttribute('aria-checked') === 'true' ? 'false' : 'true');
  accept.addEventListener('click', (e) => { e.stopPropagation(); toggle(); });
  accept.addEventListener('keydown', (e) => { if (e.key === ' ') { e.preventDefault(); toggle(); } });
  $('acceptlbl').addEventListener('click', toggle);
}
function invalidate() {
  if (!accept) return;
  accept.setAttribute('aria-invalid', 'true');
  const box = accept.classList.contains('box') ? accept : accept.nextElementSibling;
  if (box) box.classList.add('invalid');
}
function untick() {
  if (isRole) accept.setAttribute('aria-checked', 'false'); else accept.checked = false;
}
function setLocked(on) {
  if (CFG.lock === 'attr') send.disabled = on;
  else if (CFG.lock === 'aria') { if (on) send.setAttribute('aria-disabled', 'true'); else send.removeAttribute('aria-disabled'); }
}
if (CFG.lock !== 'none') setLocked(true);
function closeDlg() { $('dlg').hidden = true; $('backdrop').hidden = true; $('open').removeAttribute('aria-hidden'); }
function toast(text, role) {
  const t = document.createElement('div'); t.className = 'toast'; t.setAttribute('role', role); t.textContent = text;
  $('toasts').appendChild(t);
}
$('open').addEventListener('click', () => {
  beacon('open_click');
  $('backdrop').hidden = false; $('dlg').hidden = false; $('open').setAttribute('aria-hidden', 'true');
});
let unlockTimer = null;
link.addEventListener('input', () => {
  beacon('link_filled', link.value);
  const icos = document.querySelectorAll('#checks .ico');
  icos.forEach((i) => i.setAttribute('data-state', 'loading'));
  setTimeout(() => icos.forEach((i, n) => i.setAttribute('data-state', CFG.checks[n] ? 'ok' : 'idle')), 2000);
  if (CFG.lock !== 'none' && CFG.unlock_ms !== null && unlockTimer === null) {
    unlockTimer = setTimeout(() => setLocked(false), CFG.unlock_ms);
  }
});
send.addEventListener('click', async () => {
  if (send.getAttribute('aria-disabled') === 'true') { beacon('press_while_disabled'); return; }
  const a = readChecked(accept), n = readChecked(news);
  beacon('press', JSON.stringify({accept: a, news: n, link: link.value}));
  if (CFG.box !== 'none' && !a) { invalidate(); beacon('press_unchecked'); return; }
  if (CFG.on_press === 'untick') { untick(); invalidate(); return; }
  if (CFG.on_press === 'stay') { return; }  // silently refuses: nothing sent, nothing shown
  if (CFG.post !== null) {
    try {
      await fetch('/api/campaigns/' + CFG.cid + '/submissions', {method: 'POST', headers: {'content-type': 'application/json'},
        body: JSON.stringify({url: link.value, accepted: a, newsletter: n})});
    } catch (e) {}
  }
  if (CFG.after === 'close_toast') { closeDlg(); toast('Clip submitted', 'status'); }
  else if (CFG.after === 'close_silent') { closeDlg(); }
  else if (CFG.after === 'close_alert') { closeDlg(); toast('This post was already submitted to a campaign.', 'alert'); }
  else if (CFG.after === 'stay_alert') { toast('This post was already submitted to a campaign.', 'alert'); }
  if (CFG.after === 'close_silent' && CFG.show_url) {
    const li = document.createElement('li'); li.textContent = link.value; $('mine').appendChild(li);
  }
});
</script></body></html>"""

WIDGET = ('<div id="chat" role="dialog" aria-label="Support chat"><p>Thanks for contacting us! Your message was submitted.</p>'
          '<input type="text" placeholder="Type a message"><button type="button">Send</button></div>')
DLG_ROLE = 'role="dialog" aria-modal="true" aria-labelledby="dlgh"'

BOX_PLAIN = f'<label class="cb"><input type="checkbox" id="accept" name="accept"><span>{LABEL}</span></label>'
BOX_STYLED = (f'<label class="cb"><input type="checkbox" id="accept" name="accept" class="hid" __DIS__>'
              f'<span class="box"></span><span>{LABEL}</span></label>')
BOX_ROLE = (f'<div class="cb"><div id="accept" class="box" role="checkbox" aria-checked="false" tabindex="0" '
            f'aria-labelledby="acceptlbl"></div><span id="acceptlbl">{LABEL}</span></div>')
BOX_NEWS = f'<label class="cb"><input type="checkbox" id="news" name="news"><span>{NEWS_LABEL}</span></label>'


class Site:
    """The fake contentrewards.com campaign page.

    box        "none" (old layout) | "plain" | "styled" (real input hidden, a styled box in the label; a click on the
               input itself does nothing) | "role" (div role=checkbox) | "disabled" (styled, cannot be ticked by any means)
    news       also show an unchecked "Email me about new campaigns" box (before or after the requirements box)
    lock       "none" | "attr" (disabled attribute) | "aria" (aria-disabled="true", clicks do nothing)
    unlock_ms  with a lock: ms after the link is typed until the button is enabled (None: never)
    on_press   "accept" (normal) | "stay" (a ticked press changes nothing: silent refusal) | "untick" (unticks the box)
    after      what the page does once a ticked press was accepted: "close_toast" | "close_silent" | "close_alert"
               (closes and shows an "already submitted" alert) | "stay_alert" (stays open, same alert)
    post       None: no POST at all; else the HTTP status the /api/ submission POST answers
    show_url   with after="close_silent": the post URL then appears in the page body
    widget     a support chat widget `<div role="dialog">` is FIRST in the DOM, holds the text "Thanks for contacting us!
               Your message was submitted." and a "Send" button; the submit modal is then a plain `<div>` (no role, no form)
    pre_url    the post URL is already in the page body before anything happens
    checks     pass state of the four checklist lines
    """

    def __init__(self, *, box: str = "styled", news: str | None = None, lock: str = "none", unlock_ms: int | None = None,
                 on_press: str = "accept", after: str = "close_toast", post: int | None = 200, show_url: bool = False,
                 pre_url: bool = False, widget: bool = False, checks=(True, True, True, True)):
        self.cfg = dict(cid=CAMPAIGN_ID, box=box, lock=lock, unlock_ms=unlock_ms, on_press=on_press, after=after,
                        post=post, show_url=show_url, checks=list(checks), unticktable=(box == "disabled"))
        self.box, self.news, self.pre_url, self.widget = box, news, pre_url, widget
        self.events: list[tuple[str, str, float]] = []
        self.posts: list[dict] = []
        self.api_gets: list[str] = []
        self.launch_kwargs: list[dict] = []

    def html(self) -> str:
        boxes = ""
        main = {"none": "", "plain": BOX_PLAIN, "styled": BOX_STYLED.replace("__DIS__", ""),
                "role": BOX_ROLE, "disabled": BOX_STYLED.replace("__DIS__", "disabled")}[self.box]
        if self.news == "before":
            boxes = BOX_NEWS + main
        elif self.news == "after":
            boxes = main + BOX_NEWS
        else:
            boxes = main
        pre = f'<p class="example">Example of a good post: {POST_URL}</p>' if self.pre_url else ""
        html = (PAGE.replace("__BOXES__", boxes).replace("__PRE__", pre).replace("__CFG__", json.dumps(self.cfg))
                .replace("__WIDGET__", WIDGET if self.widget else "")
                .replace("__DLGATTRS__", "" if self.widget else DLG_ROLE))
        for i, line in enumerate(CHECKS):
            html = html.replace(f"__C{i}__", line)
        return html

    # --- observers
    def names(self) -> list[str]:
        return [e[0] for e in self.events]

    def all(self, name: str):
        return [e for e in self.events if e[0] == name]

    def first(self, name: str):
        return next((e for e in self.events if e[0] == name), None)

    def presses(self) -> list[dict]:
        return [json.loads(e[1]) for e in self.all("press")]

    # --- wiring
    def install(self, ctx) -> None:
        ctx.route("**/*", self._route)

    def _route(self, route) -> None:
        req = route.request
        u = urlparse(req.url)
        if u.hostname not in (HOST, "www." + HOST):
            route.abort()
            return
        if u.path.startswith("/__t/"):
            q = parse_qs(u.query)
            self.events.append((u.path[len("/__t/"):], (q.get("d") or [""])[0], float((q.get("t") or ["0"])[0]) / 1000.0))
            route.fulfill(status=204, body="")
        elif u.path.startswith("/api/"):
            if req.method == "POST":
                try:
                    body = json.loads(req.post_data or "{}")
                except ValueError:
                    body = {}
                self.posts.append({"path": u.path, "body": body, "t": time.time()})
                route.fulfill(status=int(self.cfg["post"] or 500), content_type="application/json", body='{"ok": true}')
            else:
                self.api_gets.append(u.path)
                route.fulfill(status=200, content_type="application/json", body='{"campaign": "ok"}')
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

    rec = ClipRecord(id="clip-form", campaign_id="cr-1", source_sha256="sha-form", path="/tmp/clip-form.mp4",
                     duration_s=duration_s, caption_text="Clip from @acmepod", hashtags=["#acme"])
    return json.dumps(dataclasses.asdict(rec))


@pytest.fixture
def make_post(env, public):
    """make_post() -> id of a fresh, public, published post (five minutes old)."""
    from loopkit import utcnow

    public.result = True
    counter = [0]

    def _make() -> int:
        counter[0] += 1
        pid = env.seed.post("ig1", utcnow() - timedelta(minutes=5), key=f"k-form-{counter[0]}", post_url=POST_URL,
                            post_id="FORM123xyz", verified_public=1, short_confirmed=1)
        env.conn.execute("UPDATE clips SET json=? WHERE id=(SELECT clip_id FROM posts WHERE id=?)",
                         (clip_json(22.0), pid))
        env.conn.commit()
        return pid

    return _make


class DriveCall:
    """What the pass-through spy saw of one `_drive` call."""

    def __init__(self):
        self.unknown_calls = 0
        self.returned = None
        self.exc: BaseException | None = None
        self.done = False


@pytest.fixture
def run_submit(env, monkeypatch):
    """run_submit(site, post_id) -> (Submission, [DriveCall, ...]): the public submit() against the fake site in real Chrome."""
    from autoclip.post import browser as B
    import autoclip.submit.contentrewards as cr

    monkeypatch.setattr(B, "pause", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)
    real_drive = cr._drive
    calls: list[DriveCall] = []

    def spy(page, campaign_url, post_url, evidence, mark_unknown, rules=None):
        rec = DriveCall()
        calls.append(rec)

        def counted(*a, **k):
            rec.unknown_calls += 1
            return mark_unknown(*a, **k)

        try:
            rec.returned = real_drive(page, campaign_url, post_url, evidence, counted, rules=rules)
        except BaseException as exc:  # noqa: BLE001  (recorded, then re-raised unchanged)
            rec.exc = exc
            rec.done = True
            raise
        rec.done = True
        return rec.returned

    monkeypatch.setattr(cr, "_drive", spy)

    def run(site: Site, post_id: int):
        import autoclip.submit as submod

        from realbrowser import patched_browser

        with patched_browser(monkeypatch, site):
            result = submod.submit(env.conn, env.cfg, post_id, "cr-1")
        return result, calls

    return run


# ------------------------------------------------------------------------------------------------ observers
def sub_rows(env, post_id):
    return env.rows("SELECT status, marketplace_ref FROM submissions WHERE post_id=?", (post_id,))


def statuses(env, post_id) -> list[str]:
    return [str(r[0]).lower() for r in sub_rows(env, post_id)]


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


def evidence_files(env, needle: str) -> list[Path]:
    return sorted(p for p in env.home.rglob("*") if p.is_file() and needle in p.name)


def why(result) -> str:
    return str(getattr(result, "marketplace_ref", "") or "")


def last(calls) -> DriveCall:
    assert calls, "the Content Rewards driver (_drive) was never reached"
    return calls[-1]


def assert_returned_reference(result, calls, env, pid, site):
    rec = last(calls)
    assert rec.exc is None, f"_drive raised {rec.exc!r}; events={site.names()}"
    assert isinstance(rec.returned, str) and rec.returned.strip(), f"_drive returned {rec.returned!r}"
    assert result.status == "submitted", f"status={result.status!r} why={why(result)!r} events={site.names()}"
    assert statuses(env, pid) == ["submitted"]


# ------------------------------------------------------------------------------------------------ harness self check
def test_the_fake_form_refuses_an_unticked_press_and_cannot_be_ticked_by_a_click_on_the_hidden_input():
    """Guards the harness: unticked press keeps the modal open and flags the box; the styled input ignores a direct click."""
    from realbrowser import real_patchright
    import tempfile

    real = real_patchright()["sync_api"]
    site = Site(box="styled")
    with real.sync_playwright() as pw, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        ctx = pw.chromium.launch_persistent_context(user_data_dir=profile, channel="chrome", headless=True)
        try:
            site.install(ctx)
            page = ctx.new_page()
            page.goto(CAMPAIGN_URL)
            page.click("#open")
            page.fill("#link", POST_URL)
            page.click("#send")
            page.wait_for_timeout(300)
            assert page.is_visible("#dlg") and page.get_attribute("#accept", "aria-invalid") == "true"
            assert site.posts == [] and site.all("press_unchecked")
            try:
                page.click("#accept", timeout=1500)
            except Exception:
                pass
            assert not page.is_checked("#accept"), "a click on the hidden input must not tick it"
            page.click("label.cb")
            assert page.is_checked("#accept")
            page.click("#send")
            page.wait_for_timeout(600)
            assert not page.is_visible("#dlg") and len(site.posts) == 1 and site.posts[0]["body"]["accepted"] is True
        finally:
            ctx.close()


# ------------------------------------------------------------------------------------------------ 1. tick the box
@pytest.mark.parametrize("box", ["plain", "styled"])
def test_an_unticked_requirements_box_is_ticked_before_the_submit_button_is_pressed(env, make_post, run_submit, box):
    site = Site(box=box)
    pid = make_post()
    result, calls = run_submit(site, pid)

    assert_returned_reference(result, calls, env, pid, site)
    assert site.all("press_unchecked") == [], "the bot pressed Submit clip with the box still unticked"
    assert len(site.presses()) == 1 and site.presses()[0]["accept"] is True, f"presses={site.presses()}"
    assert site.presses()[0]["link"] == POST_URL
    assert len(site.posts) == 1 and site.posts[0]["body"]["accepted"] is True, f"posts={site.posts}"
    assert "/api/" in site.posts[0]["path"]
    assert last(calls).unknown_calls >= 1, "the point of no return (mark_unknown) comes at the press"


def test_a_role_checkbox_that_is_not_an_input_is_ticked_too(env, make_post, run_submit):
    site = Site(box="role")
    pid = make_post()
    result, calls = run_submit(site, pid)
    assert_returned_reference(result, calls, env, pid, site)
    assert site.all("press_unchecked") == []
    assert site.presses()[0]["accept"] is True


def test_ticking_the_box_is_logged_and_the_form_text_and_a_screenshot_are_saved_as_evidence(env, make_post, run_submit):
    site = Site(box="styled")
    pid = make_post()
    result, calls = run_submit(site, pid)
    assert_returned_reference(result, calls, env, pid, site)

    forms = sorted(env.home.rglob("submit-form.txt"))
    assert len(forms) >= 1, "submit-form.txt was not saved to the evidence folder"
    text = forms[0].read_text(encoding="utf-8")
    assert "2 accounts can't be used here" in text and "requirements" in text, f"form text: {text!r}"

    assert evidence_files(env, "box-ticked"), "no 'box-ticked' screenshot/html evidence"
    events = [r for r in log_records(env) if str(r.get("msg", "")).strip().lower() == "requirements box ticked"]
    assert len(events) == 1, f"expected one 'requirements box ticked' event, got {events}"
    ev = events[0]
    assert ev.get("level") == "info"
    assert "submit" in json.dumps(ev).lower()
    assert "read the requirements" in json.dumps(ev), f"the label text is missing from {ev}"


# ------------------------------------------------------------------------------------------------ 2. cannot be ticked
def test_a_box_that_cannot_be_ticked_stops_with_a_step_error_before_the_press_and_is_not_marked_unknown(env, make_post, run_submit):
    from autoclip.submit.contentrewards import StepError

    site = Site(box="disabled")
    pid = make_post()
    result, calls = run_submit(site, pid)

    rec = last(calls)
    assert isinstance(rec.exc, StepError), f"_drive raised {rec.exc!r}, returned {rec.returned!r}"
    assert "requirements box could not be ticked" in str(rec.exc), str(rec.exc)
    assert rec.unknown_calls == 0, "mark_unknown was called although nothing was pressed"
    assert site.all("press") == [] and site.posts == [], "Submit clip was pressed with an untickable box"
    assert "unknown" not in statuses(env, pid) and "submitted" not in statuses(env, pid), statuses(env, pid)
    assert result.status not in ("submitted", "unknown"), f"status={result.status!r}"
    assert evidence_files(env, "box-not-ticked"), "no 'box-not-ticked' evidence saved"


# ------------------------------------------------------------------------------------------------ 3, 4. word trap
def test_a_form_that_stays_open_after_the_press_is_a_definite_failure_not_a_submission_even_with_submitted_in_the_checklist(env, make_post, run_submit):
    from autoclip.submit.contentrewards import ShareUnknown, StepError

    # The site silently refuses. The checklist on screen reads "Not already submitted to a campaign".
    site = Site(box="styled", on_press="stay")
    pid = make_post()
    result, calls = run_submit(site, pid)

    rec = last(calls)
    assert rec.exc is not None, f"_drive returned normally: {rec.returned!r} (status {result.status!r}, row {statuses(env, pid)})"
    assert rec.returned is None
    assert not isinstance(rec.exc, ShareUnknown), "a form still open is a definite failure, not an unknown"
    assert "submit form still open after submit" in str(rec.exc), str(rec.exc)
    assert site.presses() and site.presses()[0]["accept"] is True, "the box was ticked before the press"
    assert site.posts == []

    rows = statuses(env, pid)
    assert "submitted" not in rows and "unknown" not in rows, f"rows={rows}"
    assert result.status not in ("submitted", "unknown"), f"status={result.status!r} why={why(result)!r}"

    # It ends the same way a StepError raised before the press ends today (retryable on the normal schedule).
    before = Site(box="disabled")
    pid2 = make_post()
    result2, calls2 = run_submit(before, pid2)
    assert isinstance(last(calls2).exc, StepError)
    assert result.status == result2.status, f"still-open failure {result.status!r} differs from before-press failure {result2.status!r}"
    assert statuses(env, pid) == statuses(env, pid2)


def test_a_form_that_stays_open_saves_evidence_and_logs_the_checklist_lines_at_warn_level(env, make_post, run_submit):
    site = Site(box="styled", on_press="stay", checks=(True, True, True, False))
    pid = make_post()
    result, calls = run_submit(site, pid)
    assert last(calls).exc is not None

    assert evidence_files(env, "submit-not-accepted"), "no 'submit-not-accepted' evidence saved"
    texts = [p.read_text(encoding="utf-8", errors="replace") for p in env.home.rglob("*.txt")]
    assert any("Not already submitted to a campaign" in t and "I've read the requirements" in t for t in texts), \
        "the form text was not saved next to the evidence"
    warns = [r for r in log_records(env) if str(r.get("level", "")).lower() in ("warn", "warning")
             and "Not already submitted to a campaign" in json.dumps(r)]
    assert warns, "no warn level log of the checklist lines"
    assert "Uses the campaign's required sound" in json.dumps(warns[0])


def test_a_site_that_unticks_the_box_on_the_press_fails_with_the_accept_box_as_the_reason(env, make_post, run_submit):
    from autoclip.submit.contentrewards import ShareUnknown

    site = Site(box="styled", on_press="untick")
    pid = make_post()
    result, calls = run_submit(site, pid)

    rec = last(calls)
    assert rec.exc is not None, f"_drive returned normally: {rec.returned!r}"
    assert not isinstance(rec.exc, ShareUnknown)
    msg = str(rec.exc)
    assert "submit form still open after submit" in msg, msg
    assert "accept box not ticked" in msg, msg
    rows = statuses(env, pid)
    assert "submitted" not in rows and "unknown" not in rows, f"rows={rows}"


# ------------------------------------------------------------------------------------------------ 5, 6. confirm button
@pytest.mark.parametrize("lock", ["attr", "aria"])
def test_a_confirm_button_that_stays_disabled_stops_with_a_step_error_and_is_never_pressed(env, make_post, run_submit, lock):
    from autoclip.submit.contentrewards import StepError

    site = Site(box="styled", lock=lock, unlock_ms=None)
    pid = make_post()
    started = time.monotonic()
    result, calls = run_submit(site, pid)

    rec = last(calls)
    assert isinstance(rec.exc, StepError), f"_drive raised {rec.exc!r}, returned {rec.returned!r}"
    assert "submit button stayed disabled" in str(rec.exc), str(rec.exc)
    assert rec.unknown_calls == 0, "mark_unknown was called although nothing was pressed"
    assert site.all("press") == [] and site.all("press_while_disabled") == [], "a disabled button was pressed"
    assert site.posts == []
    assert "unknown" not in statuses(env, pid) and "submitted" not in statuses(env, pid)
    assert evidence_files(env, "confirm-disabled"), "no 'confirm-disabled' evidence saved"
    assert time.monotonic() - started < 120


@pytest.mark.parametrize("lock", ["attr", "aria"])
def test_a_button_that_is_disabled_for_three_seconds_while_the_checks_load_is_waited_for_then_pressed(env, make_post, run_submit, lock):
    site = Site(box="styled", lock=lock, unlock_ms=3000)
    pid = make_post()
    result, calls = run_submit(site, pid)

    assert_returned_reference(result, calls, env, pid, site)
    assert site.all("press_while_disabled") == [], "the button was pressed while it was disabled"
    assert len(site.presses()) == 1 and site.presses()[0]["accept"] is True
    typed = site.first("link_filled")[2]
    pressed = site.first("press")[2]
    assert pressed - typed >= 2.9, f"pressed {pressed - typed:.2f} s after the link was typed, the button was enabled at 3 s"


# ------------------------------------------------------------------------------------------------ 7 to 10. confirmation
def test_the_modal_closing_with_a_clip_submitted_toast_returns_a_reference(env, make_post, run_submit):
    site = Site(box="styled", after="close_toast", post=200)
    pid = make_post()
    result, calls = run_submit(site, pid)
    assert_returned_reference(result, calls, env, pid, site)


def test_a_toast_alone_is_enough_when_the_post_to_the_api_failed_with_a_server_error(env, make_post, run_submit):
    site = Site(box="styled", after="close_toast", post=500)
    pid = make_post()
    result, calls = run_submit(site, pid)
    assert_returned_reference(result, calls, env, pid, site)


def test_the_modal_closing_without_a_toast_counts_when_the_api_post_answered_200(env, make_post, run_submit):
    site = Site(box="styled", after="close_silent", post=200)
    pid = make_post()
    result, calls = run_submit(site, pid)
    assert_returned_reference(result, calls, env, pid, site)
    assert len(site.posts) == 1 and "/api/" in site.posts[0]["path"]


def test_the_modal_closing_with_the_post_url_now_in_the_page_body_counts_without_a_toast(env, make_post, run_submit):
    site = Site(box="styled", after="close_silent", post=500, show_url=True)
    pid = make_post()
    result, calls = run_submit(site, pid)
    assert_returned_reference(result, calls, env, pid, site)


def test_the_modal_closing_with_no_signal_and_a_failed_api_post_is_unknown(env, make_post, run_submit):
    from autoclip.submit.contentrewards import ShareUnknown

    site = Site(box="styled", after="close_silent", post=500)
    pid = make_post()
    result, calls = run_submit(site, pid)

    rec = last(calls)
    assert isinstance(rec.exc, ShareUnknown), f"_drive raised {rec.exc!r}, returned {rec.returned!r}"
    assert statuses(env, pid) == ["unknown"], statuses(env, pid)
    assert result.status == "unknown", result.status


def test_the_modal_closing_with_no_signal_and_no_post_at_all_is_unknown_even_though_a_get_to_the_api_answered_200(env, make_post, run_submit):
    from autoclip.submit.contentrewards import ShareUnknown

    site = Site(box="styled", after="close_silent", post=None)
    pid = make_post()
    result, calls = run_submit(site, pid)

    assert site.posts == [] and site.api_gets, "the page makes a harmless GET to /api/ and no POST"
    rec = last(calls)
    assert isinstance(rec.exc, ShareUnknown), f"_drive raised {rec.exc!r}, returned {rec.returned!r}"
    assert statuses(env, pid) == ["unknown"], statuses(env, pid)


def test_a_post_url_that_was_already_on_the_page_before_does_not_count_as_a_signal(env, make_post, run_submit):
    from autoclip.submit.contentrewards import ShareUnknown

    site = Site(box="styled", after="close_silent", post=500, pre_url=True)
    pid = make_post()
    result, calls = run_submit(site, pid)

    rec = last(calls)
    assert isinstance(rec.exc, ShareUnknown), f"_drive raised {rec.exc!r}, returned {rec.returned!r}"
    assert "submitted" not in statuses(env, pid)


def test_a_form_without_any_checkbox_the_old_layout_still_submits(env, make_post, run_submit):
    site = Site(box="none", after="close_toast", post=200)
    pid = make_post()
    result, calls = run_submit(site, pid)
    assert_returned_reference(result, calls, env, pid, site)
    assert site.presses()[0]["accept"] is None
    assert not [r for r in log_records(env) if str(r.get("msg", "")).lower() == "requirements box ticked"]


# ------------------------------------------------------------------------------------------------ 11. two boxes
@pytest.mark.parametrize("order", ["before", "after"])
def test_only_the_requirements_box_is_ticked_never_the_newsletter_box(env, make_post, run_submit, order):
    site = Site(box="styled", news=order, after="close_toast", post=200)
    pid = make_post()
    result, calls = run_submit(site, pid)

    assert_returned_reference(result, calls, env, pid, site)
    press = site.presses()[0]
    assert press["accept"] is True, f"requirements box not ticked at submit time: {press}"
    assert press["news"] is False, f"the newsletter box was ticked: {press}"
    assert site.posts[0]["body"]["newsletter"] is False


# ------------------------------------------------------------------------------------------------ 12. real errors stay errors
@pytest.mark.parametrize("after", ["close_alert", "stay_alert"])
def test_an_already_submitted_alert_outside_the_form_is_an_error_never_a_success(env, make_post, run_submit, after):
    site = Site(box="styled", after=after, post=409)
    pid = make_post()
    result, calls = run_submit(site, pid)

    rec = last(calls)
    assert rec.exc is not None, f"_drive returned {rec.returned!r} although the site said it was already submitted"
    assert rec.returned is None
    assert "submitted" not in statuses(env, pid), f"rows={statuses(env, pid)}"
    assert result.status != "submitted"


# ------------------------------------------------------------------------------------------------ 1b. chat widget, plain div modal
def test_with_a_support_chat_dialog_first_in_the_page_the_plain_div_submit_modal_is_found_from_its_link_input(env, make_post, run_submit):
    site = Site(box="styled", widget=True, after="close_silent", post=200)
    pid = make_post()
    result, calls = run_submit(site, pid)

    assert_returned_reference(result, calls, env, pid, site)
    assert site.all("widget_send") == [], "the chat widget's Send button was pressed"
    assert len(site.presses()) == 1 and site.presses()[0]["accept"] is True and site.presses()[0]["link"] == POST_URL
    assert len(site.posts) == 1 and site.posts[0]["body"]["accepted"] is True


def test_a_plain_div_modal_that_silently_refuses_is_a_failed_submit_despite_the_chat_widget_saying_submitted(env, make_post, run_submit):
    from autoclip.submit.contentrewards import ShareUnknown

    site = Site(box="styled", widget=True, on_press="stay")
    pid = make_post()
    result, calls = run_submit(site, pid)

    rec = last(calls)
    assert rec.exc is not None, f"_drive returned {rec.returned!r} (status {result.status!r}, row {statuses(env, pid)})"
    assert not isinstance(rec.exc, ShareUnknown)
    assert "submit form still open after submit" in str(rec.exc), str(rec.exc)
    assert site.all("widget_send") == []
    rows = statuses(env, pid)
    assert "submitted" not in rows and "unknown" not in rows, f"rows={rows}"


def test_a_plain_div_modal_that_closes_with_no_signal_is_unknown_the_chat_widget_text_is_not_a_success_signal(env, make_post, run_submit):
    from autoclip.submit.contentrewards import ShareUnknown

    site = Site(box="styled", widget=True, after="close_silent", post=500)
    pid = make_post()
    result, calls = run_submit(site, pid)

    rec = last(calls)
    assert isinstance(rec.exc, ShareUnknown), f"_drive raised {rec.exc!r}, returned {rec.returned!r}"
    assert statuses(env, pid) == ["unknown"], statuses(env, pid)
    assert site.all("widget_send") == []
    assert site.presses() and site.presses()[0]["accept"] is True, "the modal's own Submit clip was never pressed with the box ticked"
