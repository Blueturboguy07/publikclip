"""A campaign that requires one of its approved sounds: the refusal is final, remembered, and not retried (spec only).

Spec: sound-spec.md and its Addendum A. Live on 2026-12-06 an Instagram reel for a music campaign could not be
submitted. In the submit form the checklist row "Uses the campaign's required sound" was neutral before the press and
turned red after it, and the form showed "This campaign requires one of its approved sounds. Repost using a required
sound, then submit." The bot cannot attach a campaign sound when it uploads, so retrying is pointless.

  1. the still-open form with that message (or the red row) gives the reason
     "submit form still open after submit: required sound missing";
  2. the post's submission ends at once in the state a post whose submit window passed has ("expired"), with a detail
     containing "required sound missing", and later passes never open the browser for the post again;
  3. kv `requires_sound:<campaign_id>` holds the ISO time it was seen, `autoclip.loop.sound_blocked(conn, cid, now=None)`
     is True while the flag is live (7 days), one owner notice per campaign, one warn event (stage "submit");
     a published post of a flagged campaign is recorded in the same final state without opening the browser;
  4. every other refusal of an open form (no sound message) stays the retryable failure it is today, sets no flag;
  A1. `autoclip.submit.contentrewards.page_requires_sound(page) -> bool`: True when the page html holds
     "mustUseProvided":true (whitespace tolerant, also backslash escaped inside a script string) or the visible text
     matches /you must use one of these sounds/i; never raises;
  A2. `JoinResult.requires_sound: bool = False`, set by join_campaign / read_campaign_footage; the loop turns a True
     into the same flag and the same once-per-campaign owner notice;
  A3. when the campaign page states the rule the submit form is NOT opened, nothing is pressed, and the post ends in
     the same final state and detail with the flag, the notice and a warn event.

Harness. Same approach as test_contentrewards_submit_form.py and test_contentrewards_popup.py: the REAL patchright and
Chrome (headless) through tests/realbrowser.py, the fake contentrewards.com `Site` of the submit form module extended
by `SoundSite`, the public `autoclip.submit.submit` entry point (and `autoclip.loop.submit_stage` for the "later pass"
tests), the pass-through `_drive` spy. The page is real HTML and JS; nothing in the page object is mocked.

What the spec leaves open and these tests do not pin: where the reason text is carried (exception text, result detail,
submissions row or log; the tests accept any of them), the log fields beyond level, stage and the site's message, the
ISO format of the flag time, and the reason text of a `not_ready` public check (Addendum item 4: the public check fake
of the suite only answers True or False, so no reason can be handed in through the public contract).
"""
from __future__ import annotations

import json
import tempfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from conftest import iso, make_campaign
from loopkit import utcnow
from test_contentrewards_submit_form import (  # noqa: F401  (fixtures re-exported on purpose)
    CAMPAIGN_URL,
    POST_URL,
    Site,
    clip_json,
    env,
    guards,
    last,
    clip_json,
    log_records,
    run_submit,
    sub_rows,
    why,
)


@pytest.fixture
def make_post(env, public):
    """make_post() -> id of a fresh, public, published post with a distinct social video identity per call (PS9)."""
    public.result = True
    counter = [0]

    def _make() -> int:
        counter[0] += 1
        n = counter[0]
        code = "FORM123xyz" if n == 1 else f"FORM123xyz{n}"
        url = POST_URL if n == 1 else f"https://www.instagram.com/reel/{code}/"
        pid = env.seed.post("ig1", utcnow() - timedelta(minutes=5), key=f"k-form-{n}", post_url=url,
                            post_id=code, verified_public=1, short_confirmed=1)
        env.conn.execute("UPDATE clips SET json=? WHERE id=(SELECT clip_id FROM posts WHERE id=?)",
                         (clip_json(22.0), pid))
        env.conn.commit()
        return pid

    return _make


CAMPAIGN_ID = "cr-1"  # the campaign's id in the database (campaigns.id, posts and submissions), seeded by the env fixture;
# the flag key is requires_sound:<this id>, never something parsed from the page url
SOUND_MSG = "This campaign requires one of its approved sounds. Repost using a required sound, then submit."
REASON = "submit form still open after submit: required sound missing"
DETAIL = "required sound missing"
FINAL = "expired"  # the state a post whose 30 minute submit window passed ends in (test_submit_pause_retry.py)
NOTICE = ("the site refuses clips without one of the campaign's approved sounds; this bot cannot attach a sound yet, "
          "so its posts will not earn")
TITLE = "Clip the Daily Podcast"  # make_campaign's default title, the campaign "cr-1" of the env fixture
FLAG = f"requires_sound:{CAMPAIGN_ID}"
CHECKS_NEUTRAL = (True, True, True, False)  # the sound row stays grey and empty after the link is typed

# ------------------------------------------------------------------------------------------------ the fake page
EXTRA = """<style>
li.fail{color:#f35}
.ico[data-state=failed]{background:#f35;border-color:#f35}
#soundmsg{color:#f35;font-weight:600}
</style>
<script>
(function () {
  const mode = CFG.sound;
  if (!mode) return;
  const row = document.querySelectorAll('#checks li')[3];
  const readTicked = () => {
    const a = document.getElementById('accept');
    if (!a) return true;
    return a.getAttribute('role') === 'checkbox' ? a.getAttribute('aria-checked') === 'true' : a.checked;
  };
  document.getElementById('send').addEventListener('click', () => {
    if (!readTicked()) return;   // an unticked press is the box's problem, not the sound's
    if (mode === 'full' || mode === 'row') {
      row.classList.add('fail', 'text-[#f35]');
      row.setAttribute('aria-invalid', 'true');
      row.querySelector('.ico').setAttribute('data-state', 'failed');
    }
    if (mode === 'full' || mode === 'text') {
      const p = document.createElement('p');
      p.id = 'soundmsg'; p.setAttribute('role', 'alert'); p.textContent = CFG.sound_msg;
      document.getElementById('dlg').insertBefore(p, document.getElementById('send'));
    }
    fetch('/__t/sound_refused?d=&t=' + Date.now(), {keepalive: true}).catch(() => {});
  });
})();
</script>
"""

# What the live campaign page carries (Addendum A): visible text and the embedded JSON.
RULE_TEXT = ('<section id="soundreq"><h3>Sound requirements</h3>'
             '<p>You must use one of these sounds - you cannot use a sound of your own.</p>'
             '<p>Set Me Free – Nova Wolf</p>'
             '<a href="https://www.tiktok.com/music/Set-Me-Free-Nova-Wolf-7000000000000000001">Set Me Free on TikTok</a>'
             '</section>')
JSON_TRUE = ('{"rules":{"sound":{"keepOriginalAudio":false,"mustUseProvided":true,'
             '"links":["https://www.tiktok.com/music/Set-Me-Free-Nova-Wolf-7000000000000000001"]}},'
             '"requirement":{"sounds":[{"name":"Set Me Free - Nova Wolf"}]}}')
JSON_SPACED = JSON_TRUE.replace('"mustUseProvided":true', '"mustUseProvided" :  true')
JSON_FALSE = JSON_TRUE.replace('"mustUseProvided":true', '"mustUseProvided":false')
ESCAPED_TRUE = JSON_TRUE.replace('"', '\\"')  # the same document as it sits inside a JS string literal
PAGE_RULES = {
    "text": RULE_TEXT,                                                              # visible text only
    "json": f'<script id="__data" type="application/json">{JSON_TRUE}</script>',    # embedded JSON only
    "json_spaced": f'<script id="__data" type="application/json">{JSON_SPACED}</script>',
    "escaped": f'<script>self.__next_f.push([1,"{ESCAPED_TRUE}"]);</script>',      # backslash escaped in a script string
    "control": f'<script id="__data" type="application/json">{JSON_FALSE}</script>',  # mustUseProvided false, no text
    None: "",
}


class SoundSite(Site):
    """The fake campaign page of a music campaign.

    sound   None   the checklist has the neutral fourth row "Uses the campaign's required sound" and the site takes the
                   clip as usual (use `on_press` / `after` of Site to change that);
            "full" on the press with the box ticked the form stays open, the row turns red (class text-[#f35], aria-invalid
                   and data-state="failed") and the form shows exactly SOUND_MSG;
            "row"  the same without the text (only the red row);
            "text" the same without the red row (only the text).
    rule    None | "text" | "json" | "json_spaced" | "escaped" | "control": how the campaign PAGE states the rule
            (visible text, only embedded JSON, JSON with whitespace, JSON backslash escaped in a script string, or a
            control whose JSON says "mustUseProvided":false and shows no such text).
    Events: sound_refused (the refusal was shown); plus the base events (load, open_click, link_filled, press).
    """

    def __init__(self, *, sound: str | None = "full", rule: str | None = None, **kw):
        kw.setdefault("checks", CHECKS_NEUTRAL)
        if sound is not None:
            kw.setdefault("on_press", "stay")
        super().__init__(**kw)
        self.sound, self.rule = sound, rule
        self.cfg["sound"] = sound
        self.cfg["sound_msg"] = SOUND_MSG

    def html(self) -> str:
        html = super().html()
        head, sep, tail = html.rpartition("</body>")
        visible = PAGE_RULES[self.rule] if self.rule in ("text",) else ""
        hidden = PAGE_RULES[self.rule] if self.rule not in ("text", None) else ""
        return head + EXTRA + visible + hidden + sep + tail

    def loads(self) -> int:
        return len(self.all("load"))


# ------------------------------------------------------------------------------------------------ helpers
@pytest.fixture
def make_post(env, public):
    """make_post() -> id of a fresh, public, published post with its own unique video address."""
    public.result = True
    counter = [0]

    def _make() -> int:
        counter[0] += 1
        code = f"SOUND{counter[0]}xyz"
        url = f"https://www.instagram.com/reel/{code}/"
        pid = env.seed.post("ig1", utcnow() - timedelta(minutes=5), key=f"k-sound-{counter[0]}", post_url=url,
                            post_id=code, verified_public=1, short_confirmed=1)
        env.conn.execute("UPDATE clips SET json=? WHERE id=(SELECT clip_id FROM posts WHERE id=?)",
                         (clip_json(22.0), pid))
        env.conn.commit()
        return pid

    return _make


@pytest.fixture
def two_campaigns(env):
    """A second campaign "cr-2" (its own page url on the same fake site)."""
    env.seed.campaign(make_campaign(id="cr-2", url="https://contentrewards.com/c/campaigns/other-campaign",
                                    title="Another podcast campaign", required_tags=[], required_mentions=[]))
    return env


def sub_state(env, pid) -> list[tuple[str, str]]:
    """[(status, detail)] of the submissions rows of the post."""
    return [(str(r[0]).lower(), str(r[1] or "")) for r in sub_rows(env, pid)]


def reason_text(rec, result, env, pid) -> str:
    """Every place the reason could be carried: the _drive exception, the returned submission, the row, the log."""
    parts = [str(rec.exc) if rec is not None and rec.exc is not None else "", why(result)]
    parts += [d for _s, d in sub_state(env, pid)]
    parts += [json.dumps(r, default=str) for r in log_records(env)]
    return "\n".join(parts)


@pytest.fixture
def run_stage(env, run_submit, monkeypatch):
    """run_stage(site) -> results of one pass of the loop's submit stage against the fake site."""
    from autoclip import loop
    from realbrowser import patched_browser

    def run(site: Site):
        with patched_browser(monkeypatch, site):
            return loop.submit_stage(env.conn, env.cfg, now=utcnow())

    return run


def owner_notices(env, phrase: str = "approved sound") -> int:
    """How many times the owner was told: the larger of the notify_owner log events and the needs-you lines."""
    logged = [r for r in log_records(env) if r.get("notify_owner") and phrase in str(r.get("msg", "")).lower()]
    path = env.cfg.logs_dir / "needs-you.md"
    lines = [ln for ln in (path.read_text(encoding="utf-8").splitlines() if path.exists() else []) if phrase in ln.lower()]
    return max(len(logged), len(lines))


def owner_text(env) -> str:
    logged = [str(r.get("msg", "")) for r in log_records(env) if r.get("notify_owner")]
    path = env.cfg.logs_dir / "needs-you.md"
    return "\n".join(logged + (path.read_text(encoding="utf-8").splitlines() if path.exists() else []))


def flag_time(env, cid: str = CAMPAIGN_ID) -> datetime:
    from autoclip import db

    raw = db.kv_get(env.conn, f"requires_sound:{cid}")
    assert raw, f"kv requires_sound:{cid} was not set"
    t = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def set_flag(env, when: datetime, cid: str = CAMPAIGN_ID) -> None:
    from autoclip import db

    db.kv_set(env.conn, f"requires_sound:{cid}", iso(when))


def kv_flag(env, cid: str = CAMPAIGN_ID):
    from autoclip import db

    return db.kv_get(env.conn, f"requires_sound:{cid}")


def expired_baseline_state(env, make_post) -> str:
    """The status a post whose submit window passed ends in, as the code produces it today (not a constant of ours)."""
    from autoclip import loop

    pid = make_post()
    env.conn.execute("UPDATE posts SET posted_at=? WHERE id=?", (iso(utcnow() - timedelta(minutes=45)), pid))
    env.conn.commit()
    loop.submit_stage(env.conn, env.cfg, now=utcnow())
    rows = sub_state(env, pid)
    assert len(rows) == 1, f"setup: the expired baseline made rows {rows}"
    return rows[0][0]


def open_real_page(site: Site, url: str = CAMPAIGN_URL):
    """Context manager helper: yields a real headless page of `site`, already at `url`."""
    import contextlib

    from realbrowser import real_patchright

    @contextlib.contextmanager
    def cm():
        real = real_patchright()["sync_api"]
        with real.sync_playwright() as pw, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
            ctx = pw.chromium.launch_persistent_context(user_data_dir=profile, channel="chrome", headless=True)
            try:
                site.install(ctx)
                page = ctx.new_page()
                page.goto(url)
                page.wait_for_timeout(300)
                yield page
            finally:
                ctx.close()

    return cm()


# ------------------------------------------------------------------------------------------------ harness self check
def test_the_fake_sound_form_is_neutral_before_the_press_and_red_with_the_message_after_it():
    """Guards the harness: neutral row before; with the box ticked a press keeps the form open, reddens the row, shows the text."""
    for sound, red, text in (("full", True, True), ("row", True, False), ("text", False, True)):
        site = SoundSite(sound=sound, box="styled")
        with open_real_page(site) as page:
            page.click("#open")
            page.fill("#link", POST_URL)
            page.wait_for_timeout(2400)
            row = page.locator("#checks li").nth(3)
            assert "Uses the campaign's required sound" in row.inner_text()
            assert "text-[#f35]" not in (row.get_attribute("class") or "")
            assert row.get_attribute("aria-invalid") is None
            assert row.locator(".ico").get_attribute("data-state") == "idle", "the sound row is grey and empty before the press"
            assert page.locator("#soundmsg").count() == 0
            page.click("label.cb")
            page.click("#send")
            page.wait_for_timeout(500)
            assert page.is_visible("#dlg"), "the form stays open"
            assert site.posts == [] and site.all("press") and site.all("sound_refused")
            assert ("text-[#f35]" in (row.get_attribute("class") or "")) is red
            if red:
                assert row.get_attribute("aria-invalid") == "true" and row.locator(".ico").get_attribute("data-state") == "failed"
            if text:
                assert page.locator("#soundmsg").inner_text() == SOUND_MSG
            else:
                assert page.locator("#soundmsg").count() == 0 and SOUND_MSG not in page.inner_text("#dlg")


def test_the_fake_sound_form_without_the_variant_still_accepts_a_ticked_press_and_the_row_stays_neutral():
    site = SoundSite(sound=None, box="styled")
    with open_real_page(site) as page:
        page.click("#open")
        page.fill("#link", POST_URL)
        page.wait_for_timeout(2400)
        assert page.locator("#checks li").nth(3).locator(".ico").get_attribute("data-state") == "idle"
        page.click("label.cb")
        page.click("#send")
        page.wait_for_timeout(600)
        assert not page.is_visible("#dlg") and len(site.posts) == 1 and site.all("sound_refused") == []


@pytest.mark.parametrize("rule, has_text, has_json_true", [
    ("text", True, False), ("json", False, True), ("json_spaced", False, True), ("escaped", False, True),
    ("control", False, False), (None, False, False)])
def test_the_fake_campaign_page_states_the_rule_the_way_the_live_page_does(rule, has_text, has_json_true):
    site = SoundSite(sound=None, rule=rule)
    with open_real_page(site) as page:
        visible = page.inner_text("body")
        html = page.content()
        assert ("You must use one of these sounds" in visible) is has_text
        if has_text:
            assert "Sound requirements" in visible and "Nova Wolf" in visible
            assert "tiktok.com/music/" in html
        assert ("mustUseProvided" in html) is (rule not in (None, "text"))
        assert ("mustUseProvided\":true" in html or "mustUseProvided\\\":true" in html
                or "mustUseProvided\" :  true" in html) is has_json_true
        assert "You must use one of these sounds" not in visible or has_text, "the rule text only where it belongs"


# ------------------------------------------------------------------------------------------------ 1. the refusal
@pytest.mark.parametrize("sound", ["full", "row", "text"])
def test_a_still_open_form_with_the_sound_message_or_the_red_row_ends_the_post_with_the_required_sound_reason(
        env, make_post, run_submit, sound):
    site = SoundSite(sound=sound)
    pid = make_post()
    result, calls = run_submit(site, pid)
    rec = last(calls)

    assert site.all("sound_refused"), f"the fake site never showed its refusal; events={site.names()}"
    assert site.presses() and site.presses()[0]["accept"] is True, "the box was ticked before the press"
    assert rec.exc is not None and rec.returned is None, f"_drive returned {rec.returned!r}"
    assert REASON in reason_text(rec, result, env, pid), (
        f"reason {REASON!r} not found; exc={rec.exc!r} result={why(result)!r} rows={sub_state(env, pid)}")



# ------------------------------------------------------------------------------------------------ 2 and 3. final, not retried, remembered
def test_a_refused_post_ends_final_is_never_retried_and_the_campaign_is_remembered_notified_and_logged_once(
        env, make_post, run_submit, run_stage, two_campaigns):
    """One real refusal (the form takes about a minute to be judged still open), then everything it must leave behind."""
    from autoclip import loop

    baseline = expired_baseline_state(env, make_post)
    site = SoundSite(sound="full")
    first, second = make_post(), make_post()
    result, calls = run_submit(site, first)

    # the final state: the one an expired post has, with the detail
    rows = sub_state(env, first)
    assert len(rows) == 1, f"rows={rows}"
    status, detail = rows[0]
    assert status not in ("submitted", "unknown"), rows
    assert status == baseline == FINAL, f"final state {status!r}, an expired post's state {baseline!r}"
    assert DETAIL in detail.lower(), f"detail {detail!r}"
    assert str(result.status).lower() == baseline, f"the returned submission is {result.status!r}"
    assert REASON in reason_text(last(calls), result, env, first), f"exc={last(calls).exc!r} rows={rows}"

    # remembered per campaign
    seen = flag_time(env)
    assert loop.sound_blocked(env.conn, CAMPAIGN_ID) is True
    assert loop.sound_blocked(env.conn, "cr-2") is False and loop.sound_blocked(env.conn, "cr-unknown") is False
    assert env.rows("SELECT key FROM kv WHERE key LIKE 'requires_sound:%'") == [(FLAG,)], "exactly one flag"
    assert loop.sound_blocked(env.conn, CAMPAIGN_ID, now=seen + timedelta(days=6, hours=23)) is True
    assert loop.sound_blocked(env.conn, CAMPAIGN_ID, now=seen + timedelta(days=7, hours=1)) is False, "lapses after 7 days"
    assert loop.sound_blocked(env.conn, CAMPAIGN_ID, now=seen + timedelta(days=30)) is False

    # one owner notice naming the campaign, one warn event with the site's message, post and campaign
    assert owner_notices(env) == 1, f"owner text: {owner_text(env)!r}"
    assert TITLE in owner_text(env) and NOTICE in owner_text(env), owner_text(env)
    warns = [r for r in log_records(env) if str(r.get("level", "")).lower() in ("warn", "warning")
             and not r.get("notify_owner") and "approved sounds" in json.dumps(r, default=str)]
    assert len(warns) == 1, f"expected one warn event with the site's message, got {warns}"
    blob = json.dumps(warns[0], default=str)
    assert warns[0].get("stage") == "submit" and CAMPAIGN_ID in blob and str(first) in blob, blob

    # no retry: later passes never touch the site and leave the row alone
    before, events = sub_rows(env, first), len(site.events)
    assert site.loads() == 1 and len(site.presses()) == 1
    run_stage(site)
    run_submit(site, first)
    run_stage(site)
    assert len(site.events) == events, f"requests to the site after the refusal: {site.names()[events:]}"
    assert sub_rows(env, first) == before, "the row of the refused post changed"

    # a second published post of the same campaign: no page load, same final state, no second notice or warn
    run_submit(site, second)
    assert site.loads() == 1, f"the page was loaded for a post of a flagged campaign; events={site.names()}"
    rows2 = sub_state(env, second)
    assert len(rows2) == 1 and rows2[0][0] == FINAL and DETAIL in rows2[0][1].lower(), rows2
    assert owner_notices(env) == 1, f"a second post told the owner again: {owner_text(env)!r}"
    assert len([r for r in log_records(env) if str(r.get("level", "")).lower() in ("warn", "warning")
                and not r.get("notify_owner") and "approved sounds" in json.dumps(r, default=str)]) == 1


# ------------------------------------------------------------------------------------------------ 3. the flag and its clock
def test_sound_blocked_reads_a_stored_iso_time_and_lapses_after_seven_days(env):
    from autoclip import loop

    t0 = utcnow()
    assert loop.sound_blocked(env.conn, CAMPAIGN_ID) is False, "no flag, not blocked"
    set_flag(env, t0 - timedelta(days=2))
    assert loop.sound_blocked(env.conn, CAMPAIGN_ID, now=t0) is True
    set_flag(env, t0 - timedelta(days=8))
    assert loop.sound_blocked(env.conn, CAMPAIGN_ID, now=t0) is False
    set_flag(env, t0 - timedelta(days=6, hours=20))
    assert loop.sound_blocked(env.conn, CAMPAIGN_ID, now=t0) is True


# ------------------------------------------------------------------------------------------------ 4. other posts of the campaign
def test_a_flag_written_by_hand_blocks_a_fresh_post_without_any_browser(env, make_post, run_submit):
    set_flag(env, utcnow() - timedelta(hours=3))
    site = SoundSite(sound=None)  # even a site that would accept the clip is not asked
    pid = make_post()
    run_submit(site, pid)
    assert site.events == [], f"requests made for a flagged campaign: {site.names()}"
    rows = sub_state(env, pid)
    assert len(rows) == 1 and rows[0][0] == FINAL and DETAIL in rows[0][1].lower(), rows


def test_the_next_pass_of_the_loop_files_a_flagged_campaigns_post_without_opening_the_browser(env, make_post, run_stage):
    set_flag(env, utcnow() - timedelta(hours=1))
    site = SoundSite(sound="full")
    pid = make_post()
    run_stage(site)
    assert site.events == [], f"the submit stage opened the browser for a flagged campaign: {site.names()}"
    rows = sub_state(env, pid)
    assert len(rows) == 1 and rows[0][0] == FINAL and DETAIL in rows[0][1].lower(), rows


def test_a_flag_older_than_seven_days_allows_a_new_attempt_and_a_site_that_dropped_the_rule_accepts(env, make_post, run_submit):
    set_flag(env, utcnow() - timedelta(days=8))
    site = SoundSite(sound=None, after="close_toast", post=200)
    pid = make_post()
    result, _calls = run_submit(site, pid)
    assert site.loads() == 1, "an old flag must not block the attempt"
    assert result.status == "submitted", f"status={result.status!r} why={why(result)!r}"
    assert [s for s, _d in sub_state(env, pid)] == ["submitted"]


# ------------------------------------------------------------------------------------------------ 5. notices and events
# ------------------------------------------------------------------------------------------------ 6. controls
@pytest.mark.parametrize("on_press", ["stay"])
def test_a_refusal_without_any_sound_message_stays_a_retryable_failure_that_loads_the_page_again(
        env, make_post, run_submit, on_press):
    from autoclip import loop

    site = SoundSite(sound=None, on_press=on_press)
    pid = make_post()
    result, calls = run_submit(site, pid)
    rec = last(calls)
    assert rec.exc is not None
    msg = str(rec.exc)
    assert "submit form still open after submit" in msg, msg
    assert DETAIL not in msg.lower() and DETAIL not in "\n".join(d for _s, d in sub_state(env, pid)).lower()
    rows = sub_state(env, pid)
    assert all(s not in ("submitted", "unknown", FINAL) for s, _d in rows), f"a plain refusal must stay retryable: {rows}"
    assert str(result.status).lower() not in ("submitted", "unknown", FINAL), result.status
    assert kv_flag(env) is None, "no flag without a sound message"
    assert owner_notices(env) == 0

    loads = site.loads()
    run_submit(site, pid)
    assert site.loads() > loads, "a plain failure must be tried again (the page was not loaded on the next pass)"
    assert kv_flag(env) is None and loop.sound_blocked(env.conn, CAMPAIGN_ID) is False


def test_the_neutral_sound_row_on_a_site_that_accepts_the_clip_is_submitted_and_sets_no_flag(env, make_post, run_submit):
    from autoclip import loop

    site = SoundSite(sound=None, after="close_toast", post=200)
    pid = make_post()
    result, _calls = run_submit(site, pid)

    assert result.status == "submitted", f"status={result.status!r} why={why(result)!r} events={site.names()}"
    assert [s for s, _d in sub_state(env, pid)] == ["submitted"]
    assert kv_flag(env) is None and loop.sound_blocked(env.conn, CAMPAIGN_ID) is False
    assert owner_notices(env) == 0 and len(site.posts) == 1


def test_another_campaigns_flag_does_not_block_this_campaign(env, make_post, run_submit, two_campaigns):
    from autoclip import loop

    set_flag(env, utcnow() - timedelta(hours=2), "cr-2")
    assert loop.sound_blocked(env.conn, "cr-2") is True and loop.sound_blocked(env.conn, CAMPAIGN_ID) is False
    site = SoundSite(sound=None, after="close_toast", post=200)
    pid = make_post()
    result, _calls = run_submit(site, pid)  # the post belongs to cr-1
    assert result.status == "submitted", f"status={result.status!r} why={why(result)!r}"
    assert site.loads() == 1


# ================================================================================================================
# Addendum A1: page_requires_sound(page)
# ================================================================================================================
@pytest.mark.parametrize("rule, expected", [("text", True), ("json", True), ("json_spaced", True), ("escaped", True),
                                            ("control", False), (None, False)])
def test_page_requires_sound_reads_the_text_the_json_and_the_escaped_json_of_the_page(rule, expected):
    from autoclip.submit.contentrewards import page_requires_sound

    with open_real_page(SoundSite(sound=None, rule=rule)) as page:
        got = page_requires_sound(page)
    assert got is expected, f"rule={rule!r}: page_requires_sound returned {got!r}"
    assert isinstance(got, bool)


def test_page_requires_sound_matches_the_visible_sentence_in_any_letter_case():
    from autoclip.submit.contentrewards import page_requires_sound

    site = SoundSite(sound=None)
    with open_real_page(site) as page:
        page.evaluate("() => { const p = document.createElement('p'); p.textContent = 'YOU MUST USE ONE OF THESE SOUNDS.'; document.body.appendChild(p); }")
        assert page_requires_sound(page) is True


def test_page_requires_sound_does_not_trip_on_other_sound_wording():
    from autoclip.submit.contentrewards import page_requires_sound

    site = SoundSite(sound=None)
    with open_real_page(site) as page:
        page.evaluate("() => { const p = document.createElement('p'); p.textContent = 'You may use any sound you like. Original audio is fine.'; document.body.appendChild(p); }")
        assert page_requires_sound(page) is False


def test_page_requires_sound_never_raises_and_says_false_when_the_page_cannot_be_read():
    from autoclip.submit.contentrewards import page_requires_sound

    class Broken:
        url = CAMPAIGN_URL

        def __getattr__(self, name):
            def boom(*a, **k):
                raise RuntimeError("page is gone")
            return boom

    assert page_requires_sound(Broken()) is False
    assert page_requires_sound(None) is False

    site = SoundSite(sound=None, rule="text")
    with open_real_page(site) as page:
        page.close()
        assert page_requires_sound(page) is False, "a closed page is an error, and an error is False"


# ================================================================================================================
# Addendum A3: the campaign page states the rule, the submit form is never opened
# ================================================================================================================
@pytest.mark.parametrize("rule", ["text", "json", "escaped"])
def test_a_campaign_page_that_states_the_rule_is_refused_without_opening_the_submit_form(env, make_post, run_submit, rule):
    # The form itself would take the clip (sound=None): only the page statement can refuse it.
    site = SoundSite(sound=None, rule=rule, after="close_toast", post=200)
    pid = make_post()
    result, _calls = run_submit(site, pid)

    assert site.loads() == 1, f"the campaign page is read once; events={site.names()}"
    assert site.all("open_click") == [], "the Submit clip opener was clicked although the page states the rule"
    assert site.all("link_filled") == [] and site.all("press") == [] and site.posts == [], f"events={site.names()}"
    rows = sub_state(env, pid)
    assert len(rows) == 1 and rows[0][0] == FINAL and DETAIL in rows[0][1].lower(), rows
    assert str(result.status).lower() == FINAL, result.status
    assert "submitted" not in [s for s, _d in rows]
    assert kv_flag(env), "the flag must be set from the page statement"
    assert owner_notices(env) == 1 and NOTICE in owner_text(env) and TITLE in owner_text(env)
    warns = [r for r in log_records(env) if str(r.get("level", "")).lower() in ("warn", "warning")
             and r.get("stage") == "submit" and not r.get("notify_owner")
             and "sound" in json.dumps(r, default=str).lower()]
    assert len(warns) == 1, f"one warn event expected, got {warns}"
    assert CAMPAIGN_ID in json.dumps(warns[0], default=str) and str(pid) in json.dumps(warns[0], default=str)


def test_a_control_page_with_mustuseprovided_false_is_submitted_as_usual(env, make_post, run_submit):
    site = SoundSite(sound=None, rule="control", after="close_toast", post=200)
    pid = make_post()
    result, _calls = run_submit(site, pid)
    assert result.status == "submitted", f"status={result.status!r} why={why(result)!r} events={site.names()}"
    assert len(site.presses()) == 1 and len(site.posts) == 1
    assert kv_flag(env) is None and owner_notices(env) == 0


def test_a_second_campaign_gets_its_own_notice_when_its_page_states_the_rule(env, make_post, run_submit, two_campaigns, monkeypatch):
    import autoclip.submit as submod
    from realbrowser import patched_browser

    run_submit(SoundSite(sound=None, rule="text"), make_post())
    pid2 = make_post()
    env.conn.execute("UPDATE clips SET campaign_id='cr-2' WHERE id=(SELECT clip_id FROM posts WHERE id=?)", (pid2,))
    env.conn.commit()
    with patched_browser(monkeypatch, SoundSite(sound=None, rule="text")):
        submod.submit(env.conn, env.cfg, pid2, "cr-2")
    assert env.rows("SELECT key FROM kv WHERE key LIKE 'requires_sound:%' ORDER BY key") == [(FLAG,), ("requires_sound:cr-2",)]
    assert owner_notices(env) == 2, f"one notice per campaign, got: {owner_text(env)!r}"
    assert "Another podcast campaign" in owner_text(env)



def test_a_page_that_states_the_rule_is_not_retried_by_later_passes(env, make_post, run_submit, run_stage):
    site = SoundSite(sound=None, rule="text")
    pid = make_post()
    run_submit(site, pid)
    before, events = sub_rows(env, pid), len(site.events)
    run_stage(site)
    run_submit(site, pid)
    assert len(site.events) == events, f"requests after the final state: {site.names()[events:]}"
    assert sub_rows(env, pid) == before


def test_a_second_post_of_a_campaign_flagged_from_its_page_never_loads_the_page(env, make_post, run_submit):
    site = SoundSite(sound=None, rule="json")
    first, second = make_post(), make_post()
    run_submit(site, first)
    run_submit(site, second)
    assert site.loads() == 1, f"events={site.names()}"
    rows = sub_state(env, second)
    assert len(rows) == 1 and rows[0][0] == FINAL and DETAIL in rows[0][1].lower(), rows
    assert owner_notices(env) == 1


# ================================================================================================================
# Addendum A2: JoinResult.requires_sound and the loop
# ================================================================================================================
def test_a_join_result_defaults_to_not_requiring_a_sound_and_can_carry_the_flag():
    from autoclip.submit.contentrewards import JoinResult

    assert JoinResult(status="joined").requires_sound is False
    assert JoinResult("already_joined", ["https://example.com/a"], "ok").requires_sound is False
    assert JoinResult(status="joined", requires_sound=True).requires_sound is True


@pytest.mark.parametrize("rule, expected", [("text", True), ("json", True), ("escaped", True), ("control", False), (None, False)])
def test_read_campaign_footage_reports_whether_the_page_requires_a_sound(env, monkeypatch, rule, expected):
    from autoclip.post import browser as B
    from autoclip.submit import contentrewards as cr
    from realbrowser import patched_browser

    monkeypatch.setattr(B, "pause", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)
    site = SoundSite(sound=None, rule=rule)
    with patched_browser(monkeypatch, site):
        res = cr.read_campaign_footage(env.cfg, CAMPAIGN_URL)
    assert site.loads() >= 1, f"the campaign page was never opened; events={site.names()}"
    assert getattr(res, "requires_sound", None) is expected, f"rule={rule!r}: {res!r}"


@pytest.mark.parametrize("rule, expected", [("text", True), ("control", False)])
def test_join_campaign_reports_whether_the_page_requires_a_sound(env, monkeypatch, rule, expected):
    from autoclip.post import browser as B
    from autoclip.submit import contentrewards as cr
    from realbrowser import patched_browser

    monkeypatch.setattr(B, "pause", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)
    site = SoundSite(sound=None, rule=rule)
    with patched_browser(monkeypatch, site):
        res = cr.join_campaign(env.cfg, CAMPAIGN_URL)
    assert site.loads() >= 1, f"the campaign page was never opened; events={site.names()}"
    assert getattr(res, "requires_sound", None) is expected, f"rule={rule!r}: {res!r}"


def test_the_loop_sets_the_flag_and_tells_the_owner_once_when_a_join_result_says_a_sound_is_required(env, monkeypatch):
    from autoclip import loop
    import autoclip.submit.contentrewards as cr

    env.seed.campaign(make_campaign(id="cr-m", title="Music campaign", url="https://www.contentrewards.example/c/cr-m"))
    env.conn.execute("UPDATE campaigns SET status='open', score=90 WHERE id='cr-m'")
    env.conn.commit()
    calls = []

    def join_campaign(*a, **k):
        calls.append(a)
        return SimpleNamespace(status="joined", footage_urls=[], detail="stub", requires_sound=True)

    monkeypatch.setattr(cr, "join_campaign", join_campaign)
    loop.join_stage(env.conn, env.cfg, "cr-m")
    assert calls, "setup: the join stub was never called"
    assert kv_flag(env, "cr-m"), "the loop must set requires_sound:<campaign_id> from a join result that says so"
    assert loop.sound_blocked(env.conn, "cr-m") is True
    assert owner_notices(env) == 1 and "Music campaign" in owner_text(env) and NOTICE in owner_text(env)


def test_a_join_result_without_the_flag_sets_nothing(env, monkeypatch):
    from autoclip import loop
    import autoclip.submit.contentrewards as cr

    env.seed.campaign(make_campaign(id="cr-m", title="Music campaign", url="https://www.contentrewards.example/c/cr-m"))
    env.conn.execute("UPDATE campaigns SET status='open', score=90 WHERE id='cr-m'")
    env.conn.commit()
    monkeypatch.setattr(cr, "join_campaign", lambda *a, **k: SimpleNamespace(status="joined", footage_urls=[], detail="stub",
                                                                            requires_sound=False))
    loop.join_stage(env.conn, env.cfg, "cr-m")
    assert kv_flag(env, "cr-m") is None and loop.sound_blocked(env.conn, "cr-m") is False and owner_notices(env) == 0


def test_ps9_same_social_video_submitted_to_second_campaign_returns_duplicate_without_browser(env, public, two_campaigns, browser):
    """PS9: a social video already submitted to cr-1 gives duplicate on cr-2 with zero browser opens."""
    from autoclip import submit as submod

    public.result = True
    pid1 = env.seed.post("ig1", utcnow() - timedelta(minutes=5), key="k-ps9-1", post_url=POST_URL,
                         post_id="FORM123xyz", verified_public=1, short_confirmed=1)
    env.seed.submission(pid1, CAMPAIGN_ID, status="submitted")
    pid2 = env.seed.post("ig1", utcnow() - timedelta(minutes=4), key="k-ps9-2", post_url=POST_URL,
                         post_id="FORM123xyz", verified_public=1, short_confirmed=1)
    browser.reset()
    res = submod.submit(env.conn, env.cfg, pid2, "cr-2")
    assert res.status == "duplicate"
    assert not browser.touched
