"""Content Rewards announcement popup is dismissed safely (spec only).

Spec: promo-spec.md. Live on 2026-12-06 every submit attempt ended with "no submit button found" because a
"Support is here" announcement modal (heading, two text lines, "Not now", "Open Support" and an "x" close control)
covered the campaign page. After a campaign page has loaded and BEFORE the submit opener is looked for, the bot
dismisses such a popup: a dialog-like overlay that has a button named (case-insensitive, trimmed) "Not now",
"Maybe later", "No thanks", "Dismiss", "Skip", "Got it" or "Close" gets that button pressed; with none of those but
a close control (aria-label "Close" or text "x") the close control is pressed. It never presses "Open Support",
"Accept", "Agree", "Continue", "Join", "Confirm" or "Submit", never touches an overlay that holds the submit form's
link input, the "Before you submit" rules, or a "Hold to confirm" button, and leaves a support chat widget alone.
At most 3 dismissals per page load, up to 5 s waiting for each to disappear, evidence "popup" (html and png) before
the first press, one info log "announcement popup dismissed" (stage "submit") with the heading and the button
name. It never raises. A popup that will not close leaves the existing StepError "no submit button found ..."
whose reason gains the popup heading. No popup: no extra delay beyond 1 s. New public helper
`autoclip.submit.contentrewards.dismiss_popups(page, evidence=None) -> list[str]`.

Harness. Same approach as test_contentrewards_submit_form.py: the REAL patchright and Chrome (headless) through
tests/realbrowser.py, the fake contentrewards.com `Site` of that module extended by `PopupSite`, the public
`autoclip.submit.submit` entry point, and the pass-through `_drive` spy. The popup is real HTML and JS: a
full-screen fixed overlay; while it is shown the page behind carries `inert` and `aria-hidden`, so the "Submit clip"
opener is not reachable by role until the popup is closed. Nothing in the page object is mocked.

What the spec leaves open and these tests do not pin: the file names of the evidence pair beyond containing "popup",
the log field names beyond msg and level, and how a real `evidence` object is built (direct `dismiss_popups` tests
pass none; the evidence file is checked through the public submit flow).
"""
from __future__ import annotations

import contextlib
import json
import tempfile
import time
from urllib.parse import urlparse

import pytest

from test_contentrewards_submit_form import (  # noqa: F401  (fixtures re-exported on purpose)
    CAMPAIGN_URL,
    HOST,
    Site,
    assert_returned_reference,
    env,
    evidence_files,
    guards,
    last,
    log_records,
    make_post,
    run_submit,
    statuses,
)

HEADING = "Support is here"
LINE1 = "Message the brands you clip for without leaving Content Rewards"
LINE2 = "Think a rejection was wrong? Escalate it from the campaign page."
TIMES_X = "×"


# ------------------------------------------------------------------------------------------------ popup definitions
def popup(pid="live", heading=HEADING, lines=(LINE1, LINE2), role=True, buttons=(("Not now", "close"), ("Open Support", "support")),
          x=("×", None, "close")):
    """One announcement popup. buttons: (label, act) with act close|support|noop. x: (text, aria-label, act) or None."""
    return dict(id=pid, heading=heading, lines=list(lines), role=role,
                buttons=[dict(label=b[0], act=b[1]) for b in buttons],
                x=None if x is None else dict(text=x[0], aria=x[1], act=x[2]))


INJECT = """<style>
.ov{position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:5000;display:flex;align-items:center;justify-content:center}
.ovbox{background:#fff;padding:28px;width:480px;position:relative;border:1px solid #333}
.ovx{position:absolute;right:8px;top:8px;border:0;background:none;font-size:20px}
#rules{z-index:6000}
</style>
<div id="popups"></div>
__EXTRA__
<script>
(function () {
  const PP = __PP__, DELAY = __DELAY__;
  const beacon = (name, d) => fetch('/__t/' + name + '?d=' + encodeURIComponent(d || '') + '&t=' + Date.now(), {keepalive: true}).catch(() => {});
  function setInert(on) {
    for (const el of Array.from(document.body.children)) {
      if (el.id === 'popups' || el.tagName === 'SCRIPT' || el.tagName === 'STYLE') continue;
      if (on) { el.setAttribute('inert', ''); el.setAttribute('aria-hidden', 'true'); }
      else { el.removeAttribute('inert'); el.removeAttribute('aria-hidden'); }
    }
  }
  function finish(i, how) {
    const ov = document.getElementById('ov' + i);
    if (ov) ov.remove();
    beacon('popup_closed', PP[i].id + ':' + how);
    if (i + 1 < PP.length) show(i + 1); else setInert(false);
  }
  function act(i, how, kind, label) {
    beacon('popup_btn', label);
    if (kind === 'close') finish(i, how);
    else if (kind === 'support') { beacon('open_support'); window.location.href = '/support'; }
  }
  function show(i) {
    const p = PP[i];
    const ov = document.createElement('div'); ov.className = 'ov'; ov.id = 'ov' + i;
    const box = document.createElement('div'); box.className = 'ovbox';
    if (p.role) { box.setAttribute('role', 'dialog'); box.setAttribute('aria-modal', 'true'); box.setAttribute('aria-labelledby', 'ovh' + i); }
    const h = document.createElement('h2'); h.id = 'ovh' + i; h.textContent = p.heading; box.appendChild(h);
    p.lines.forEach((t) => { const q = document.createElement('p'); q.textContent = t; box.appendChild(q); });
    p.buttons.forEach((b) => {
      const el = document.createElement('button'); el.type = 'button'; el.textContent = b.label;
      el.addEventListener('click', () => act(i, b.label, b.act, b.label)); box.appendChild(el);
    });
    if (p.x) {
      const el = document.createElement('button'); el.type = 'button'; el.className = 'ovx'; el.textContent = p.x.text;
      if (p.x.aria) el.setAttribute('aria-label', p.x.aria);
      el.addEventListener('click', () => act(i, 'x', p.x.act, p.x.aria || p.x.text)); box.appendChild(el);
    }
    ov.appendChild(box); document.getElementById('popups').appendChild(ov);
    setInert(true);
    beacon('popup_shown', p.id);
  }
  document.querySelectorAll('[data-track]').forEach((b) => b.addEventListener('click', () => beacon('extra_btn', b.dataset.track)));
  if (PP.length) { if (DELAY > 0) setTimeout(() => show(0), DELAY); else show(0); }
})();
</script>"""

RULES_MODAL = ('<div class="ov" id="rules"><div class="ovbox" role="dialog" aria-modal="true" aria-label="Before you submit">'
               '<h2>Before you submit</h2><p>Clips must be 15 to 30 seconds long. Credit the podcast.</p>'
               '<button type="button" data-track="Close">Close</button>'
               '<button type="button" data-track="Hold to confirm">Hold to confirm</button></div></div>')


class PopupSite(Site):
    """The fake campaign page with announcement popups.

    popups       list of `popup(...)` dicts, shown one after the other (the next appears the moment one closes)
    delay_ms     the first popup appears this long after the page script ran
    form_close   an unrelated "Close" button inside the submit form (the form is the one opened by "Submit clip")
    rules_modal  the "Before you submit" rules modal (heading, Close, Hold to confirm) covers the page from the start
    Events: popup_shown (id), popup_btn (label of every press inside a popup), popup_closed ("id:button label" or
    "id:x"), open_support, support_page (the /support page was requested), extra_btn (form_close / rules modal presses).
    """

    def __init__(self, *, popups=(), delay_ms: int = 0, form_close: bool = False, rules_modal: bool = False, **kw):
        super().__init__(**kw)
        self.popups, self.delay_ms, self.form_close, self.rules_modal = list(popups), delay_ms, form_close, rules_modal

    def html(self) -> str:
        html = super().html()
        if self.form_close:
            html = html.replace('<button id="send" type="button">Submit clip</button>',
                                '<button type="button" data-track="Close">Close</button>'
                                '<button id="send" type="button">Submit clip</button>')
        inject = (INJECT.replace("__PP__", json.dumps(self.popups)).replace("__DELAY__", str(self.delay_ms))
                  .replace("__EXTRA__", RULES_MODAL if self.rules_modal else ""))
        head, sep, tail = html.rpartition("</body>")
        return head + inject + sep + tail

    def _route(self, route) -> None:
        u = urlparse(route.request.url)
        if u.hostname in (HOST, "www." + HOST) and u.path.startswith("/support"):
            self.events.append(("support_page", "", time.time()))
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body><h1>Support</h1></body></html>")
            return
        super()._route(route)

    def pressed(self) -> list[str]:
        """Labels of every button pressed inside an announcement popup, in order."""
        return [e[1] for e in self.all("popup_btn")]

    def closed(self) -> list[str]:
        return [e[1] for e in self.all("popup_closed")]


@contextlib.contextmanager
def open_page(site, settle_ms: int = 300):
    """A real headless Chrome page on the fake campaign page, loaded (the harness' own browser helper)."""
    from realbrowser import real_patchright

    real = real_patchright()["sync_api"]
    with real.sync_playwright() as pw, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        ctx = pw.chromium.launch_persistent_context(user_data_dir=profile, channel="chrome", headless=True)
        try:
            site.install(ctx)
            page = ctx.new_page()
            page.goto(CAMPAIGN_URL, wait_until="load")
            page.wait_for_timeout(settle_ms)
            yield page
        finally:
            ctx.close()


def opener_count(page) -> int:
    return page.get_by_role("button", name="Submit clip").count()


def dismiss(page, *args):
    from autoclip.submit.contentrewards import dismiss_popups

    return dismiss_popups(page, *args)


@pytest.fixture(autouse=True)
def _home(env):
    """Every test runs inside a temp AUTOCLIP_HOME so nothing logs or saves outside it."""
    return env


# ------------------------------------------------------------------------------------------------ harness self check
def test_the_fake_popup_blocks_the_page_behind_it_until_a_close_control_is_pressed():
    """Guards the harness, no bot code: the popup is a real modal and its controls do what the page says."""
    site = PopupSite(popups=[popup()])
    with open_page(site) as page:
        assert page.get_by_role("dialog", name=HEADING).is_visible()
        assert page.get_by_role("heading", name=HEADING).is_visible()
        assert page.get_by_text(LINE1).is_visible() and page.get_by_text(LINE2).is_visible()
        for name in ("Not now", "Open Support", TIMES_X):
            assert page.get_by_role("button", name=name).is_visible(), name
        assert opener_count(page) == 0, "the page behind the popup must not be reachable by role"
        assert page.evaluate("document.getElementById('open').closest('[inert]') !== null")
        page.get_by_role("button", name="Not now").click()
        page.wait_for_timeout(200)
        assert page.get_by_role("dialog", name=HEADING).count() == 0
        assert opener_count(page) == 1
        assert site.closed() == ["live:Not now"] and site.all("open_support") == []

    site = PopupSite(popups=[popup()])
    with open_page(site) as page:
        page.get_by_role("button", name=TIMES_X).click()
        page.wait_for_timeout(200)
        assert page.get_by_role("dialog").count() == 0 and opener_count(page) == 1
        assert site.closed() == ["live:x"]


def test_the_fake_open_support_button_leaves_the_page_and_the_variants_look_as_described():
    site = PopupSite(popups=[popup()])
    with open_page(site) as page:
        page.get_by_role("button", name="Open Support").click()
        page.wait_for_url("**/support")
        assert site.all("open_support") and site.all("support_page")

    site = PopupSite(popups=[popup(buttons=(), x=("×", "Close", "close"))])
    with open_page(site) as page:
        assert page.get_by_role("button", name="Close").is_visible() and page.get_by_role("button").count() == 1
        assert page.get_by_role("button", name="Not now").count() == 0

    site = PopupSite(popups=[popup(role=False, x=None)])
    with open_page(site) as page:
        assert page.get_by_role("dialog").count() == 0
        assert page.get_by_text(HEADING).is_visible() and page.get_by_role("button", name="Not now").is_visible()
        assert page.evaluate("getComputedStyle(document.getElementById('ov0')).position") == "fixed"
        assert opener_count(page) == 0

    second = popup("second", heading="Rate your experience", lines=("Tell us how it went.",), buttons=(("Maybe later", "close"),), x=None)
    site = PopupSite(popups=[popup(x=None), second])
    with open_page(site) as page:
        page.get_by_role("button", name="Not now").click()
        page.wait_for_timeout(200)
        assert page.get_by_role("heading", name="Rate your experience").is_visible() and opener_count(page) == 0
        page.get_by_role("button", name="Maybe later").click()
        page.wait_for_timeout(200)
        assert opener_count(page) == 1

    stuck = popup(buttons=(("Not now", "noop"), ("Open Support", "support")), x=(TIMES_X, None, "noop"))
    site = PopupSite(popups=[stuck])
    with open_page(site) as page:
        page.get_by_role("button", name="Not now").click()
        page.get_by_role("button", name=TIMES_X).click()
        page.wait_for_timeout(200)
        assert page.get_by_role("dialog", name=HEADING).is_visible() and opener_count(page) == 0

    site = PopupSite(popups=[popup()], delay_ms=1500)
    with open_page(site, settle_ms=100) as page:
        assert page.get_by_role("dialog").count() == 0 and opener_count(page) == 1
        page.wait_for_selector("#ov0", timeout=4000)
        assert opener_count(page) == 0


# ------------------------------------------------------------------------------------------------ 1. the live case
def test_the_live_support_popup_is_dismissed_with_not_now_and_the_clip_is_submitted(env, make_post, run_submit):
    site = PopupSite(box="styled", popups=[popup()])
    pid = make_post()
    result, calls = run_submit(site, pid)

    assert_returned_reference(result, calls, env, pid, site)
    assert site.all("popup_shown"), "the fake popup never appeared"
    assert site.closed() == ["live:Not now"], f"closed={site.closed()} pressed={site.pressed()}"
    assert site.pressed() == ["Not now"], f"the bot pressed {site.pressed()}"
    assert site.all("open_support") == [] and site.all("support_page") == [], "Open Support was pressed"
    assert len(site.presses()) == 1 and site.presses()[0]["accept"] is True and len(site.posts) == 1

    popup_files = evidence_files(env, "popup")
    assert {p.suffix for p in popup_files} >= {".png", ".html"}, f"popup evidence: {popup_files}"

    events = [r for r in log_records(env) if str(r.get("msg", "")).strip().lower() == "announcement popup dismissed"]
    assert len(events) == 1, f"expected one 'announcement popup dismissed' event, got {events}"
    ev = events[0]
    assert ev.get("level") == "info"
    assert HEADING in json.dumps(ev), f"the heading is missing from {ev}"
    assert "not now" in json.dumps(ev).lower(), f"the button name is missing from {ev}"
    assert "submit" in json.dumps(ev).lower()


# ------------------------------------------------------------------------------------------------ 2, 3, 4. variants
def test_a_popup_with_only_a_close_control_is_dismissed_through_it_and_the_clip_is_submitted(env, make_post, run_submit):
    site = PopupSite(box="styled", popups=[popup(buttons=(), x=(TIMES_X, "Close", "close"))])
    pid = make_post()
    result, calls = run_submit(site, pid)
    assert_returned_reference(result, calls, env, pid, site)
    assert site.closed() == ["live:x"], f"closed={site.closed()}"
    assert site.all("open_support") == []


def test_a_popup_that_is_a_fixed_div_without_a_dialog_role_is_dismissed_and_the_clip_is_submitted(env, make_post, run_submit):
    site = PopupSite(box="styled", popups=[popup(role=False)])
    pid = make_post()
    result, calls = run_submit(site, pid)
    assert_returned_reference(result, calls, env, pid, site)
    assert site.closed() == ["live:Not now"], f"closed={site.closed()}"
    assert site.all("open_support") == []


def test_two_popups_in_a_row_are_both_dismissed_and_the_clip_is_submitted(env, make_post, run_submit):
    second = popup("second", heading="Rate your experience", lines=("Tell us how it went.",), buttons=(("Maybe later", "close"),), x=None)
    site = PopupSite(box="styled", popups=[popup(), second])
    pid = make_post()
    result, calls = run_submit(site, pid)
    assert_returned_reference(result, calls, env, pid, site)
    assert site.closed() == ["live:Not now", "second:Maybe later"], f"closed={site.closed()}"
    assert site.all("open_support") == []


# ------------------------------------------------------------------------------------------------ 5. will not close
def test_a_popup_that_will_not_close_ends_in_the_no_submit_button_step_error_that_names_the_popup(env, make_post, run_submit):
    from autoclip.submit.contentrewards import StepError

    stuck = popup(buttons=(("Not now", "noop"), ("Open Support", "support")), x=(TIMES_X, None, "noop"))
    site = PopupSite(box="styled", popups=[stuck])
    pid = make_post()
    result, calls = run_submit(site, pid)

    rec = last(calls)
    assert isinstance(rec.exc, StepError), f"_drive raised {rec.exc!r}, returned {rec.returned!r}"
    assert "no submit button found" in str(rec.exc), str(rec.exc)
    assert HEADING in str(rec.exc), f"the reason does not name the popup: {rec.exc}"
    assert site.all("open_support") == [] and site.all("support_page") == [], "Open Support was pressed"
    assert rec.unknown_calls == 0 and site.all("press") == [] and site.posts == []
    assert "submitted" not in statuses(env, pid) and "unknown" not in statuses(env, pid), statuses(env, pid)
    assert result.status not in ("submitted", "unknown"), f"status={result.status!r}"


def test_the_dismiss_step_does_not_raise_on_a_popup_that_will_not_close():
    stuck = popup(buttons=(("Not now", "noop"), ("Open Support", "support")), x=(TIMES_X, None, "noop"))
    site = PopupSite(popups=[stuck])
    with open_page(site) as page:
        out = dismiss(page)
        assert isinstance(out, list)
        assert len(out) <= 3, f"more than three dismissals in one page load: {out}"
        assert site.all("open_support") == []
        assert page.get_by_role("dialog", name=HEADING).is_visible()


# ------------------------------------------------------------------------------------------------ 6. no popup
def test_a_page_without_a_popup_submits_as_before(env, make_post, run_submit):
    site = PopupSite(box="styled")
    pid = make_post()
    result, calls = run_submit(site, pid)
    assert_returned_reference(result, calls, env, pid, site)
    assert not [r for r in log_records(env) if "announcement popup" in str(r.get("msg", "")).lower()]


def test_dismiss_popups_on_a_page_without_a_popup_returns_nothing_without_a_long_wait():
    site = PopupSite()
    with open_page(site) as page:
        t0 = time.monotonic()
        out = dismiss(page)
        elapsed = time.monotonic() - t0
        assert out == []
        assert elapsed < 2.0, f"dismiss_popups took {elapsed:.2f}s on a page with no popup"
        assert opener_count(page) == 1


# ------------------------------------------------------------------------------------------------ 7. direct call
def test_dismiss_popups_returns_the_name_of_the_button_it_pressed():
    site = PopupSite(popups=[popup()])
    with open_page(site) as page:
        out = dismiss(page, None)
        assert [n.strip().lower() for n in out] == ["not now"], f"returned {out!r}, pressed {site.pressed()}"
        assert site.pressed() == ["Not now"] and site.all("open_support") == []
        assert page.get_by_role("dialog", name=HEADING).count() == 0 and opener_count(page) == 1


@pytest.mark.parametrize("label", ["Maybe later", "No thanks", "Dismiss", "Skip", "Got it", "Close", "GOT IT", "  not now "])
def test_every_listed_dismiss_name_is_pressed_whatever_its_case(label):
    site = PopupSite(popups=[popup(buttons=((label, "close"), ("Open Support", "support")), x=None)])
    with open_page(site) as page:
        out = dismiss(page)
        assert [n.strip().lower() for n in out] == [label.strip().lower()], f"returned {out!r}"
        assert site.all("open_support") == []
        assert opener_count(page) == 1


# ------------------------------------------------------------------------------------------------ 8. safety
def test_a_close_button_inside_the_open_submit_form_is_not_pressed():
    site = PopupSite(form_close=True)
    with open_page(site) as page:
        page.get_by_role("button", name="Submit clip").click()
        assert page.locator("#link").is_visible() and page.get_by_role("button", name="Close").is_visible()
        out = dismiss(page)
        assert out == [], f"returned {out!r}"
        assert site.all("extra_btn") == [], f"the bot pressed {[e[1] for e in site.all('extra_btn')]} inside the submit form"
        assert page.locator("#link").is_visible() and page.locator("#dlg").is_visible()


def test_the_before_you_submit_rules_modal_and_its_close_button_are_left_alone():
    site = PopupSite(rules_modal=True)
    with open_page(site) as page:
        assert page.get_by_role("heading", name="Before you submit").is_visible()
        out = dismiss(page)
        assert out == [], f"returned {out!r}"
        assert site.all("extra_btn") == [], f"the bot pressed {[e[1] for e in site.all('extra_btn')]} in the rules modal"
        assert page.get_by_role("heading", name="Before you submit").is_visible()


def test_the_support_chat_widget_is_left_alone_and_its_send_button_is_never_pressed():
    site = PopupSite(widget=True)
    with open_page(site) as page:
        assert page.get_by_role("button", name="Send").is_visible()
        out = dismiss(page)
        assert out == [], f"returned {out!r}"
        assert site.all("widget_send") == [], "the bot pressed Send in the support chat"
        assert page.get_by_role("button", name="Send").is_visible()


def test_the_support_chat_widget_does_not_stop_a_real_popup_from_being_dismissed():
    site = PopupSite(widget=True, popups=[popup()])
    with open_page(site) as page:
        out = dismiss(page)
        assert [n.strip().lower() for n in out] == ["not now"], f"returned {out!r}"
        assert site.all("widget_send") == [] and site.all("open_support") == []


# ------------------------------------------------------------------------------------------------ 9. never press these
@pytest.mark.parametrize("role", [True, False])
def test_buttons_that_are_not_dismiss_buttons_are_never_pressed(role):
    names = ("Open Support", "Accept", "Agree", "Continue", "Join", "Confirm")
    buttons = tuple((n, "noop") for n in names)
    site = PopupSite(popups=[popup("heads", heading="Heads up", lines=("Something changed on this page.",), role=role, buttons=buttons, x=None)])
    with open_page(site) as page:
        out = dismiss(page)
        assert out == [], f"returned {out!r}"
        assert site.pressed() == [], f"the bot pressed {site.pressed()}"
        assert site.all("open_support") == [] and site.all("support_page") == []
        assert page.get_by_text("Heads up").is_visible()


# ------------------------------------------------------------------------------------------------ 10. late popup
def test_a_popup_that_appears_a_second_and_a_half_after_load_is_still_dismissed_in_the_submit_flow(env, make_post, run_submit):
    site = PopupSite(box="styled", popups=[popup()], delay_ms=1500)
    pid = make_post()
    result, calls = run_submit(site, pid)
    assert_returned_reference(result, calls, env, pid, site)
    assert site.all("popup_shown"), "the late popup never appeared"
    assert site.closed() == ["live:Not now"], f"closed={site.closed()} pressed={site.pressed()}"
    assert site.all("open_support") == []
