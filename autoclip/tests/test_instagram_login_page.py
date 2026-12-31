"""Instagram home shows the new login form: the poster ends blocked with login_required (spec only, ROUND-SPEC Part B).

Live on 2026-12-13 the profile of one account was signed out. Instagram home served a login form the bot did not know
(no `input[name="username"]`, no link to `/accounts/login/`, no inbox link), so the post ended in the step failure
"instagram home did not show a known logged-in or logged-out marker" after the full marker wait, instead of the
existing blocked outcome with code login_required.

  B1. The new page (B0 markup, served at https://www.instagram.com/, title "Instagram") ends the poster exactly as the
      older logged-out page does: the blocked outcome with code `login_required`, evidence saved under the name
      `logged-out`, recognised well inside the 60 second marker wait (the test page must be recognised in under 15 s);
      the bot never types into the form and never clicks any of its controls.
  B1 controls. The older logged-out page (`input[name="username"]` or a link to `/accounts/login/`) and the logged-in
      page (inbox link `a[href^="/direct/inbox/"]`) behave as before; a logged-in page that also holds a password field
      still counts as logged in; a page with none of the markers still ends in the step failure.
  B1 connections. `autoclip connections --check` reports the Instagram account as not signed in for the new page, the
      same answer it gives for the older logged-out page.

Harness. Same approach as test_instagram_create_entry.py: the REAL patchright and Chrome (headless) through
tests/realbrowser.py, a fake instagram.com served from request interception (no network), the public
`autoclip.post.post(...)` and the real `browser.open_profile`. The pages are real HTML; the fake site only records, by
tiny beacon requests, whether anything in the login form was touched (click, input, key press, submit).

What the spec leaves open and these tests do not pin: how the blocked outcome is spelled in the PostResult (the tests
read the status and error of the OLD logged-out page, which behaves as today, and require the new page to give the same
status and the same error code, plus the code name `login_required` in the error text), the exact evidence file names
beyond containing `logged-out`, and the JSON shape of `autoclip connections --check` (the account is looked up by its id
anywhere in the printed JSON; see the note on that test).
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from test_instagram_create_entry import (  # noqa: F401  (fixtures re-exported on purpose)
    HOME,
    Site as LoggedInSite,
    assert_past_create_step,
    collapsed,
    env,
    evidence_pages,
    guards,
    ig,
    video,
)

NOT_KNOWN = "did not show a known logged-in or logged-out marker"
CODE = "login_required"
FAST = 15.0  # seconds: the new page must be recognised well inside the 60 second marker wait

# ------------------------------------------------------------------------------------------------ the pages
# B0, as the spec gives it (real markup). Nothing else in the page: no username input, no /accounts/login/ link,
# no inbox link.
NEW_LOGIN_FORM = """<div>
  <span>Log into Instagram</span>
  <form id="login_form" method="POST" novalidate="">
    <input aria-invalid="false" autocomplete="username webauthn" dir="ltr" id="_r_2_" name="email" type="text" value=""/>
    <label for="_r_2_">Mobile number, username or email</label>
    <input aria-invalid="false" autocomplete="current-password" dir="ltr" id="_r_5_" name="pass" type="password" value=""/>
    <label for="_r_5_">Password</label>
    <div aria-disabled="true" aria-label="Log In" role="button" tabindex="-1"><div role="none"><div role="none"><span>Log in</span></div></div></div>
    <a href="/accounts/password/reset/" role="link" tabindex="0"><span>Forgot password?</span></a>
    <div role="button" tabindex="0"><span>Log in with Facebook</span></div>
    <a aria-label="Create new account" href="/accounts/emailsignup/" role="link" tabindex="0"><span>Create new account</span></a>
    <div hidden=""><input type="submit"/></div>
  </form>
</div>"""

# the older logged-out pages the bot already knows
OLD_USERNAME_FORM = """<div><form id="loginForm" method="post">
  <input name="username" aria-label="Phone number, username, or email" type="text" value="">
  <input name="password" aria-label="Password" type="password" value="">
  <button type="submit">Log in</button>
</form></div>"""
OLD_LOGIN_LINK = """<div><p>See photos and videos from friends.</p>
  <a href="/accounts/login/" role="link"><span>Log in</span></a>
  <a href="/accounts/emailsignup/" role="link"><span>Sign up</span></a></div>"""

# Live 2026-12-19 CAA FETA saved-profile chooser (PolarisCAAIGLoginHomepageRoute when sessionid expired on a persistent profile):
# zero <input>s, no /accounts/login/ link, no form#login_form.
SAVED_PROFILE_CHOOSER = """<div role="main">
  <div aria-label="Remove profiles from this browser" role="button" tabindex="0"></div>
  <h2 dir="auto"><span>sample.clipsdaily</span></h2>
  <div aria-label="Continue sample.clipsdaily" role="button" tabindex="0"><span>Continue</span></div>
  <div aria-label="Use another profile" role="button" tabindex="0"><span>Use another profile</span></div>
  <a aria-label="Create new account" href="/accounts/emailsignup/" role="link" tabindex="0"><span>Create new account</span></a>
</div>"""

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Instagram</title></head><body>
__BODY__
<script>
const beacon = (name, d) => fetch('/__t/' + name + '?d=' + encodeURIComponent(d || '') + '&t=' + Date.now(), {keepalive: true}).catch(() => {});
beacon('load');
// Anything done to the login form (or inside it) is reported. Looking at the page is not.
const inForm = (el) => !!(el && el.closest && (el.closest('form') || el.closest('#login_form')));
for (const type of ['click', 'dblclick', 'mousedown', 'input', 'keydown', 'keypress', 'beforeinput', 'submit']) {
  document.addEventListener(type, (e) => { if (type === 'submit' || inForm(e.target)) beacon('touch', type + ':' + (e.target.tagName || '') + ':' + (e.target.name || e.target.id || '')); }, true);
}
</script></body></html>"""


class SignedOutSite:
    """The fake instagram.com of an account whose profile is signed out. `body` is the page markup at the home URL."""

    def __init__(self, body: str):
        self.body = body
        self.events: list[tuple[str, str, float]] = []
        self.launch_kwargs: list[dict] = []

    def html(self) -> str:
        return PAGE.replace("__BODY__", self.body)

    def names(self) -> list[str]:
        return [e[0] for e in self.events]

    def touched(self) -> list[str]:
        return [e[1] for e in self.events if e[0] == "touch"]

    def install(self, ctx) -> None:
        ctx.route("**/*", self._route)

    def _route(self, route) -> None:
        u = urlparse(route.request.url)
        if u.hostname != HOME:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body></body></html>")
        elif u.path.startswith("/__t/"):
            q = parse_qs(u.query)
            self.events.append((u.path[len("/__t/"):], (q.get("d") or [""])[0], float((q.get("t") or ["0"])[0]) / 1000.0))
            route.fulfill(status=204, body="")
        elif u.path == "/":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self.html())
        else:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body></body></html>")


ACCOUNT_HANDLE = "ig1_account"
OTHER_HANDLE = "other_account"


def _profile_nav(handle: str) -> str:
    clean = handle.lstrip("@")
    return (
        f'<a href="/{clean}/" role="link">'
        f'<div aria-selected="false"><img src="/images/avatar.png" alt="{clean}\'s profile picture"></div>'
        f'<span>Profile</span></a>'
    )


def _set_ig1_handle(env, handle: str = ACCOUNT_HANDLE) -> None:
    import yaml

    accounts_path = env.home / "accounts.yaml"
    doc = yaml.safe_load(accounts_path.read_text(encoding="utf-8"))
    for row in doc.get("accounts", []):
        if row.get("id") == "ig1":
            row["handle"] = handle
    accounts_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    acct = env.cfg.account("ig1")
    assert acct is not None
    acct.handle = handle


class SignedInSite(LoggedInSite):
    """Logged-in home showing the signed-in account's own-profile nav link (PS2)."""

    def __init__(self, nav: str, *, handle: str = ACCOUNT_HANDLE, **kw):
        super().__init__(nav + _profile_nav(handle), **kw)
        self.configure_calls: list[str] = []

    def _route(self, route) -> None:
        if urlparse(route.request.url).path.startswith("/api/v1/media/configure"):
            self.configure_calls.append(route.request.url)
        super()._route(route)


class LoggedInWithPassword(SignedInSite):
    """The ordinary logged-in home (inbox link, own-profile link, and create entry) that also holds a password field."""

    def __init__(self, field: str, **kw):
        super().__init__(collapsed("a"), **kw)
        self.field = field

    def html(self) -> str:
        extra = f'<div id="account-center"><input type="password" name="{self.field}" value=""></div>'
        head, sep, tail = super().html().rpartition("<script>")
        return head + extra + sep + tail


def timed(ig, site):
    t0 = time.monotonic()
    result = ig(site)
    return result, time.monotonic() - t0


def error_of(result) -> str:
    return str(getattr(result, "error", "") or "")


def evidence_names(result) -> list[str]:
    d = getattr(result, "evidence_dir", None)
    return sorted(p.name for p in Path(d).iterdir()) if d and Path(d).is_dir() else []


# ------------------------------------------------------------------------------------------------ harness self check
def test_the_new_login_page_has_the_markup_of_the_spec_and_none_of_the_old_markers():
    from realbrowser import real_patchright
    import tempfile

    real = real_patchright()["sync_api"]
    site = SignedOutSite(NEW_LOGIN_FORM)
    with real.sync_playwright() as pw, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        ctx = pw.chromium.launch_persistent_context(user_data_dir=profile, channel="chrome", headless=True)
        try:
            site.install(ctx)
            page = ctx.new_page()
            page.goto(f"https://{HOME}/")
            page.wait_for_timeout(300)
            assert page.title() == "Instagram"
            assert page.locator('input[name="username"]').count() == 0
            assert page.locator('a[href*="/accounts/login/"]').count() == 0
            assert page.locator('a[href^="/direct/inbox/"]').count() == 0
            assert page.locator('form#login_form input[name="email"]').count() == 1
            assert page.locator('form#login_form input[name="pass"][type="password"]').count() == 1
            assert "Log into Instagram" in page.inner_text("body")
        finally:
            ctx.close()
    assert site.touched() == [] and "load" in site.names()


# ------------------------------------------------------------------------------------------------ the old pages (present behaviour)
@pytest.mark.parametrize("body", [OLD_USERNAME_FORM, OLD_LOGIN_LINK], ids=["username-input", "login-link"])
def test_the_older_logged_out_pages_end_blocked_with_login_required(ig, body):
    site = SignedOutSite(body)
    result, took = timed(ig, site)

    assert result.status == "failed_safe", f"status={result.status!r} error={result.error!r}"
    assert CODE in error_of(result), f"status={result.status!r} error={result.error!r}"
    assert NOT_KNOWN not in error_of(result)
    assert evidence_names(result), "the blocked outcome saves evidence"
    assert took < FAST, f"the older logged-out page took {took:.1f} s to recognise"
    assert site.touched() == [], f"the bot touched the form: {site.touched()}"


def test_the_older_login_link_page_saves_its_evidence_under_the_name_logged_out(ig):
    """The control for the evidence name: this is how the older page is filed today (the username form page is filed
    under another label, `blocked-login_required-home`, so only the login link page is pinned to `logged-out`)."""
    result = ig(SignedOutSite(OLD_LOGIN_LINK))
    names = evidence_names(result)
    assert any("logged-out" in n for n in names), f"evidence: {names}"


# ------------------------------------------------------------------------------------------------ B1: the new page
def test_the_new_login_page_ends_blocked_with_login_required_not_the_marker_step_failure(ig):
    site = SignedOutSite(NEW_LOGIN_FORM)
    result, took = timed(ig, site)

    assert NOT_KNOWN not in error_of(result), f"the step failure of the unknown page: {result.error!r}"
    assert CODE in error_of(result), f"status={result.status!r} error={result.error!r}"
    assert "load" in site.names()
    assert took < FAST, f"the new login page took {took:.1f} s: it was not recognised inside the marker wait"


def test_the_new_login_page_gives_the_same_outcome_as_the_older_logged_out_page(env, ig):
    old, new = SignedOutSite(OLD_USERNAME_FORM), SignedOutSite(NEW_LOGIN_FORM)
    old_result = ig(old)
    # the blocked outcome stops the account for two days: lift it so the second run is judged on its page alone
    env.conn.execute("DELETE FROM account_events")
    env.conn.commit()
    new_result = ig(new)

    assert CODE in error_of(old_result), f"setup: the older page must give the blocked outcome; got {old_result.error!r}"
    assert new_result.status == old_result.status, (new_result.status, old_result.status)
    assert error_of(new_result).split(":")[0] == error_of(old_result).split(":")[0], (new_result.error, old_result.error)
    assert bool(new_result.post_url) == bool(old_result.post_url) is False
    assert new_result.verified_public is False and new_result.short_confirmed is False


def test_the_new_login_page_saves_evidence_under_the_name_logged_out(ig):
    site = SignedOutSite(NEW_LOGIN_FORM)
    result = ig(site)

    names = evidence_names(result)
    assert any("logged-out" in n for n in names), f"evidence files: {names}; error={result.error!r}"
    html = [p for p in evidence_pages(result) if "logged-out" in p.name]
    assert html, f"no html evidence named logged-out: {names}"
    assert "Log into Instagram" in html[0].read_text(encoding="utf-8", errors="replace"), "the evidence is the page that was seen"
    assert any(n.endswith((".png", ".jpg", ".jpeg")) and "logged-out" in n for n in names), f"no screenshot named logged-out: {names}"


def test_the_bot_never_types_into_the_new_login_form_or_clicks_any_of_its_controls(ig):
    site = SignedOutSite(NEW_LOGIN_FORM)
    result = ig(site)

    assert CODE in error_of(result), f"setup: the page must end blocked first; error={result.error!r}"
    assert site.touched() == [], f"the form was touched: {site.touched()}"


# ------------------------------------------------------------------------------------------------ B1 controls
def test_the_logged_in_page_goes_on_to_the_create_step(env, ig, video):
    _set_ig1_handle(env)
    site = SignedInSite(collapsed("a"))
    result = ig(site)
    assert_past_create_step(site, result)
    assert CODE not in error_of(result) and NOT_KNOWN not in error_of(result)
    assert "Instagram identity:" not in error_of(result)
    assert env.rows("SELECT value FROM kv WHERE key=?", (f"instagram_user_id:ig1:{ACCOUNT_HANDLE}",)) == [("4242",)]


@pytest.mark.parametrize("field", ["pass", "password"])
def test_a_logged_in_page_that_also_holds_a_password_field_still_counts_as_logged_in(env, ig, field):
    _set_ig1_handle(env)
    site = LoggedInWithPassword(field)
    result = ig(site)
    assert_past_create_step(site, result)
    assert CODE not in error_of(result), f"a logged-in page with a password field was taken for the login page: {result.error!r}"
    assert NOT_KNOWN not in error_of(result)
    assert "Instagram identity:" not in error_of(result)


def test_a_logged_in_page_showing_a_different_account_refuses_and_uploads_nothing(env, ig):
    _set_ig1_handle(env, ACCOUNT_HANDLE)
    site = SignedInSite(collapsed("a"), handle=OTHER_HANDLE)
    result = ig(site)

    assert result.status == "failed_safe", f"status={result.status!r} error={result.error!r}"
    assert error_of(result).startswith("Instagram identity:"), f"expected PS2 identity refusal, got {result.error!r}"
    assert CODE not in error_of(result) and NOT_KNOWN not in error_of(result)
    assert site.first("create_click") is None, f"must not open create for another account: {site.events}"
    assert site.first("selected") is None, f"must not select video for another account: {site.events}"
    assert site.first("share_click") is None, f"must not click Share for another account: {site.events}"
    assert site.configure_calls == [], f"must not call configure for another account: {site.configure_calls}"
    assert not result.post_url
    assert env.rows("SELECT status FROM posts WHERE status IN ('published', 'unknown')") == []
    assert env.rows("SELECT key, value FROM kv WHERE key LIKE 'instagram_user_id:ig1:%'") == []


def test_a_page_with_none_of_the_markers_still_ends_in_the_marker_step_failure(ig):
    site = SignedOutSite('<div><p>Something went wrong. Please try again later.</p><a href="/about/">About</a></div>')
    result = ig(site)
    assert NOT_KNOWN in error_of(result), f"status={result.status!r} error={result.error!r}"
    assert CODE not in error_of(result)
    assert site.touched() == []


def test_saved_profile_chooser_ends_blocked_with_login_required_and_saves_logged_out_evidence(ig):
    site = SignedOutSite(SAVED_PROFILE_CHOOSER)
    result, took = timed(ig, site)

    assert result.status == "failed_safe", f"status={result.status!r} error={result.error!r}"
    assert CODE in error_of(result), f"status={result.status!r} error={result.error!r}"
    assert NOT_KNOWN not in error_of(result), f"the step failure of the unknown page: {result.error!r}"
    assert took < FAST, f"saved-profile chooser took {took:.1f} s to recognise"
    names = evidence_names(result)
    assert any("logged-out" in n for n in names), f"evidence: {names}"

