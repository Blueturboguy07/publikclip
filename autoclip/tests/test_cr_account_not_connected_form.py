"""Content Rewards refuses a clip because the account is not connected: how the bot reads the form (ROUND-SPEC Part A, A0 to A2).

Live on 2026-12-13 Content Rewards refused two Instagram clips after "Submit clip" was clicked. The form stayed open,
showed a new red line ("This campaign requires your Instagram account to be connected by signing in with Instagram.
Connect it with Instagram in Settings, then submit again.") and its primary control "Submit clip" had been replaced by a
link "Open Settings" (href "/c/settings?tab=accounts&connect=1"). The bot treated it as a retryable failure.

  A1. Recognised when, after the submit click, the form is still open and EITHER its text matches (case-insensitive)
      `requires your (Instagram|TikTok|YouTube) account to be connected` OR its primary control has become a link whose
      href starts with `/c/settings` and contains `connect=1`. The platform named in the sentence is used when present,
      otherwise the post's own platform. The bot never clicks "Open Settings" and never opens the settings page. The
      required-sound refusal and the generic "submit form still open after submit" result stay as they are.
  A2. One try only: the submission ends in the final state `expired` (a `submissions` row, like the required-sound ending),
      so nothing retries it and no browser is opened for it again. The row's `marketplace_ref` starts with
      `account not connected on Content Rewards (instagram)` (platform in lower case), then carries the site's sentence,
      total at most 500 characters. The value returned by the submit call is a Submission with status `expired` and the
      same detail.
  A3 (the flag, here only its content). kv `cr_connect_needed:<account_id>` holds JSON {"platform", "text", "ts"}.

Harness. Same approach as test_contentrewards_required_sound.py: the REAL patchright and Chrome (headless) through
tests/realbrowser.py, the fake contentrewards.com `Site` of test_contentrewards_submit_form.py extended by
`NotConnectedSite` (which builds the markup of A0 after the press), the public `autoclip.submit.submit` entry point and
`autoclip.loop.submit_stage`. The page is real HTML and JS; nothing in the page object is mocked. The settings page is a
route of the fake site that records every request, and the link records every click.

What the spec leaves open and these tests do not pin: where the refusal is recognised (inside submit() or in the loop:
the row, the returned value and the flag are checked through the loop's submit stage, which covers both), how long the
bot waits before it reads the form as refused, the `text` field of the flag when the page shows no sentence (only the
link), and the exact form of the ISO time.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import pytest

from conftest import make_campaign
from loopkit import utcnow
from test_contentrewards_required_sound import SoundSite  # noqa: F401
from test_contentrewards_submit_form import (  # noqa: F401  (fixtures re-exported on purpose)
    CAMPAIGN_URL,
    HOST,
    Site,
    clip_json,
    guards,
    last,
    log_records,
    run_submit,
    sub_rows,
    why,
)

PREFIX = "account not connected on Content Rewards"
SENTENCE = ("This campaign requires your Instagram account to be connected by signing in with Instagram. "
            "Connect it with Instagram in Settings, then submit again.")
HREF = "/c/settings?tab=accounts&connect=1"
FINAL = "expired"
FLAG_PREFIX = "cr_connect_needed:"
MESSAGE = "submit refused: account not connected"


def sentence_for(platform: str) -> str:
    p = {"instagram": "Instagram", "tiktok": "TikTok", "youtube": "YouTube"}[platform]
    return (f"This campaign requires your {p} account to be connected by signing in with {p}. "
            f"Connect it with {p} in Settings, then submit again.")


# ------------------------------------------------------------------------------------------------ the fake page
EXTRA = """<style>
#ncmsg{color:#f35;font-weight:500}
.clip-picker-cta-on{display:inline-block;background:#f60;color:#fff;padding:10px 22px;text-decoration:none}
</style>
<script>
(function () {
  const nc = CFG.nc;
  if (!nc) return;
  const refuses = () => nc.match === '*' || link.value.indexOf(nc.match) >= 0;
  // a link whose address says "the form's primary control": click on it is reported (the bot must never click it)
  document.addEventListener('click', (e) => {
    const a = e.target.closest && e.target.closest('a[href]');
    if (a && a.getAttribute('href').indexOf('/c/settings') === 0) beacon('settings_click', a.getAttribute('href'));
  }, true);
  // for a post this site refuses, the plain press does nothing (the refusal below is all that happens)
  link.addEventListener('input', () => { CFG.on_press = refuses() ? 'stay' : 'accept'; });
  send.addEventListener('click', () => {
    if (!refuses()) return;
    if (accept && !readChecked(accept)) return;          // an unticked press is the box's problem
    const dlg = document.getElementById('dlg');
    if (nc.mode !== 'link') {
      const p = document.createElement('p');
      p.id = 'ncmsg'; p.setAttribute('data-clip-picker-block', '');
      p.className = 'text-pretty px-1 pt-2 font-medium text-[13px] leading-[1.4] text-[#f35]';
      p.textContent = nc.sentence;
      dlg.insertBefore(p, document.getElementById('checks').nextSibling);
    }
    if (nc.mode !== 'text') {
      const a = document.createElement('a');
      a.className = 'clip-picker-cta-shadow clip-picker-cta-on';
      a.setAttribute('href', nc.href);
      a.textContent = 'Open Settings';
      send.replaceWith(a);
    }
    beacon('connect_refused');
  });
})();
</script>
"""


class NotConnectedSite(Site):
    """The fake campaign page of a campaign that wants the creator's account connected.

    match     "instagram" | "youtube" | "*" | None: the form refuses a post whose link contains this text (None: never);
              any other post is taken as usual (after="close_toast", post=200)
    mode      "both" (A0 as it is live: the sentence and the link "Open Settings" in place of "Submit clip")
              | "text" (only the sentence, the button stays "Submit clip") | "link" (only the link, no sentence)
    sentence  the site's sentence (default: the live Instagram wording)
    href      the address of the replacement link
    Events (besides the base ones): connect_refused (the refusal was shown), settings_click (the link was clicked).
    `settings_hits` lists every request the browser made for /c/settings.
    """

    def __init__(self, *, match: str | None = "instagram", mode: str = "both", sentence: str = SENTENCE,
                 href: str = HREF, **kw):
        kw.setdefault("on_press", "accept")
        super().__init__(**kw)
        self.cfg["nc"] = None if match is None else {"match": match, "mode": mode, "sentence": sentence, "href": href}
        self.settings_hits: list[str] = []

    def html(self) -> str:
        html = super().html()
        head, sep, tail = html.rpartition("</body>")
        return head + EXTRA + sep + tail

    def _route(self, route) -> None:
        u = urlparse(route.request.url)
        if u.hostname in (HOST, "www." + HOST) and u.path.startswith("/c/settings"):
            self.settings_hits.append(route.request.url)
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body>Settings</body></html>")
            return
        super()._route(route)

    def loads(self) -> int:
        return len(self.all("load"))


# ------------------------------------------------------------------------------------------------ fixtures
@pytest.fixture
def env(make_env):
    """ig1, ig2 (Instagram) and yt1 (YouTube); one Content Rewards campaign "cr-1" that takes both platforms."""
    e = make_env()
    e.seed.campaign(make_campaign(id="cr-1", url=CAMPAIGN_URL, required_tags=[], required_mentions=[],
                                  platforms=["instagram", "youtube"], cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
                                  brief_text="Clip the best moments of the podcast episode."))
    return e


@pytest.fixture
def make_post(env, public):
    """make_post(account="ig1", platform="instagram", age_min=5) -> id of a fresh, public, published post."""
    public.result = True
    counter = [0]

    def _make(account: str = "ig1", platform: str = "instagram", age_min: float = 5.0) -> int:
        counter[0] += 1
        n = counter[0]
        url = (f"https://www.instagram.com/reel/NC{n:03d}xyz/" if platform == "instagram"
               else f"https://www.youtube.com/shorts/nc{n:03d}xyz")
        pid = env.seed.post(account, utcnow() - timedelta(minutes=age_min), platform=platform, key=f"k-nc-{n}",
                            post_url=url, post_id=f"NC{n:03d}xyz", verified_public=1, short_confirmed=1)
        env.conn.execute("UPDATE clips SET json=? WHERE id=(SELECT clip_id FROM posts WHERE id=?)", (clip_json(22.0), pid))
        env.conn.commit()
        return pid

    return _make


@pytest.fixture
def run_stage(env, monkeypatch):
    """run_stage(site) -> results of one pass of the loop's submit stage against the fake site, in real headless Chrome."""
    from autoclip import loop
    from autoclip.post import browser as B
    from realbrowser import patched_browser

    monkeypatch.setattr(B, "pause", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)

    def run(site: Site):
        with patched_browser(monkeypatch, site):
            return loop.submit_stage(env.conn, env.cfg, now=utcnow())

    return run


# ------------------------------------------------------------------------------------------------ observers
def sub_state(env, pid) -> list[tuple[str, str]]:
    """[(status, marketplace_ref)] of the submissions rows of the post."""
    return [(str(r[0]).lower(), str(r[1] or "")) for r in sub_rows(env, pid)]


def flag_of(env, account: str):
    from autoclip import db

    return db.kv_get(env.conn, FLAG_PREFIX + account)


def flag_json(env, account: str) -> dict:
    raw = flag_of(env, account)
    assert raw, f"kv {FLAG_PREFIX}{account} was not set"
    return json.loads(raw)


def parse_ts(text: str) -> datetime:
    t = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def squash(text: str) -> str:
    return " ".join(str(text).split())


def refusal_events(env) -> list[dict]:
    return [r for r in log_records(env) if MESSAGE in (str(r.get("msg", "")), str(r.get("message", "")))]


def assert_refused_for_good(env, site, pid, *, platform: str, sentence: str | None) -> str:
    """The row of a post the form refused for the account: final, tagged, short; the site was asked once. Returns the ref."""
    rows = sub_state(env, pid)
    assert len(rows) == 1, f"rows={rows}"
    status, ref = rows[0]
    assert status == FINAL, f"status {status!r} ref {ref!r}"
    assert ref.startswith(f"{PREFIX} ({platform})"), f"ref {ref!r}"
    assert len(ref) <= 500, f"ref has {len(ref)} characters"
    if sentence is not None:
        assert squash(sentence)[:200] in squash(ref), f"the site's sentence is not in the ref: {ref!r}"
    assert site.all("connect_refused"), f"the fake site never showed its refusal; events={site.names()}"
    assert site.all("settings_click") == [], "Open Settings was clicked"
    assert site.settings_hits == [], f"the settings page was opened: {site.settings_hits}"
    assert site.posts == [], "a refused clip must not have been posted to the site"
    return ref


# ------------------------------------------------------------------------------------------------ harness self check
def test_the_fake_form_shows_the_markup_of_the_live_refusal_after_a_ticked_press():
    from test_contentrewards_required_sound import open_real_page
    from test_contentrewards_submit_form import POST_URL

    site = NotConnectedSite(match="*", mode="both")
    with open_real_page(site) as page:
        page.click("#open")
        page.fill("#link", POST_URL)
        page.wait_for_timeout(2400)
        assert page.locator("#dlg >> text=Submit clip").count() == 1
        page.click("label.cb")
        page.click("#send")
        page.wait_for_timeout(500)
        assert page.is_visible("#dlg"), "the form stays open"
        assert page.locator("#ncmsg").inner_text() == SENTENCE
        links = page.locator("#dlg a")
        assert links.count() == 1 and links.first.inner_text() == "Open Settings"
        assert links.first.get_attribute("href") == HREF
        assert page.locator("#dlg >> text=Submit clip").count() == 0, "the link is the only element with that text in the form"
        assert site.posts == [] and site.all("connect_refused") and site.settings_hits == [] and site.all("settings_click") == []


def test_the_fake_form_still_takes_a_clip_of_a_post_it_does_not_refuse():
    from test_contentrewards_required_sound import open_real_page

    site = NotConnectedSite(match="youtube")
    with open_real_page(site) as page:
        page.click("#open")
        page.fill("#link", "https://www.instagram.com/reel/OK1/")
        page.wait_for_timeout(2400)
        page.click("label.cb")
        page.click("#send")
        page.wait_for_timeout(600)
        assert not page.is_visible("#dlg") and len(site.posts) == 1 and site.all("connect_refused") == []


# ------------------------------------------------------------------------------------------------ A1 and A2: recognition and the ending
@pytest.mark.parametrize("mode", ["both", "text", "link"])
def test_the_refusal_is_recognised_by_the_sentence_by_the_link_or_by_both_and_ends_the_post_for_good(
        env, make_post, run_stage, mode):
    site = NotConnectedSite(mode=mode)
    pid = make_post()
    run_stage(site)

    ref = assert_refused_for_good(env, site, pid, platform="instagram", sentence=SENTENCE if mode != "link" else None)
    assert site.loads() == 1, f"events={site.names()}"

    # one try only: nothing opens the browser for this post again, nothing changes
    before, events = sub_rows(env, pid), len(site.events)
    run_stage(site)
    run_stage(site)
    assert len(site.events) == events, f"requests to the site after the refusal: {site.names()[events:]}"
    assert sub_rows(env, pid) == before, "the row of the refused post changed"
    assert ref == before[0][1]


def test_the_sentence_is_recognised_in_any_letter_case(env, make_post, run_stage):
    shout = SENTENCE.upper()
    site = NotConnectedSite(mode="text", sentence=shout)
    pid = make_post()
    run_stage(site)
    rows = sub_state(env, pid)
    assert len(rows) == 1 and rows[0][0] == FINAL and rows[0][1].startswith(f"{PREFIX} (instagram)"), rows


@pytest.mark.parametrize("platform", ["tiktok", "youtube"])
def test_the_platform_named_in_the_sentence_is_the_one_used_for_the_ref_and_the_flag(env, make_post, run_stage, platform):
    sentence = sentence_for(platform)
    site = NotConnectedSite(mode="both", sentence=sentence)
    pid = make_post()  # an Instagram post: the sentence's platform wins
    run_stage(site)

    ref = assert_refused_for_good(env, site, pid, platform=platform, sentence=sentence)
    assert not ref.startswith(f"{PREFIX} (instagram)")
    flag = flag_json(env, "ig1")
    assert flag["platform"] == platform, flag


def test_a_youtube_post_refused_with_the_youtube_wording_is_filed_as_youtube(env, make_post, run_stage):
    sentence = sentence_for("youtube")
    site = NotConnectedSite(match="youtube", mode="both", sentence=sentence)
    pid = make_post("yt1", "youtube")
    run_stage(site)
    assert_refused_for_good(env, site, pid, platform="youtube", sentence=sentence)
    assert flag_json(env, "yt1")["platform"] == "youtube"
    assert flag_of(env, "ig1") is None, "only the account of the refused post is flagged"


def test_with_only_the_link_the_posts_own_platform_is_used(env, make_post, run_stage):
    site = NotConnectedSite(match="youtube", mode="link")
    pid = make_post("yt1", "youtube")
    run_stage(site)
    assert_refused_for_good(env, site, pid, platform="youtube", sentence=None)
    assert flag_json(env, "yt1")["platform"] == "youtube"


def test_the_flag_holds_platform_text_and_the_time_of_the_refusal(env, make_post, run_stage):
    pid = make_post()
    site = NotConnectedSite(mode="both")
    start = utcnow()
    run_stage(site)

    flag = flag_json(env, "ig1")
    assert set(flag) == {"platform", "text", "ts"}, flag
    assert flag["platform"] == "instagram"
    assert squash(flag["text"]) == squash(SENTENCE), flag["text"]
    assert abs(parse_ts(flag["ts"]) - start) < timedelta(minutes=30), f"ts {flag['ts']!r} vs now {start}"
    assert env.rows("SELECT key FROM kv WHERE key LIKE 'cr_connect_needed:%'") == [(FLAG_PREFIX + "ig1",)]
    assert sub_state(env, pid)[0][0] == FINAL


def test_a_long_sentence_is_cut_so_that_the_ref_has_at_most_500_characters(env, make_post, run_stage):
    long_text = SENTENCE + " " + ("Please read the connection guide. " * 40)
    site = NotConnectedSite(mode="text", sentence=long_text)
    pid = make_post()
    run_stage(site)
    rows = sub_state(env, pid)
    assert len(rows) == 1 and rows[0][0] == FINAL, rows
    assert rows[0][1].startswith(f"{PREFIX} (instagram)") and len(rows[0][1]) <= 500, len(rows[0][1])
    assert flag_json(env, "ig1")["platform"] == "instagram"


def test_the_submit_call_returns_an_expired_submission_with_the_same_detail_as_the_row(env, make_post, run_submit):
    site = NotConnectedSite(mode="both")
    pid = make_post()
    result, _calls = run_submit(site, pid)

    rows = sub_state(env, pid)
    assert len(rows) == 1 and rows[0][0] == FINAL, rows
    assert str(result.status).lower() == FINAL, f"returned {result.status!r} / {why(result)!r}"
    assert why(result) == rows[0][1], f"returned detail {why(result)!r}, row {rows[0][1]!r}"
    assert why(result).startswith(f"{PREFIX} (instagram)")


# ------------------------------------------------------------------------------------------------ controls: pages that do not match A1
def test_the_required_sound_refusal_keeps_its_own_ending_and_sets_no_connection_flag(env, make_post, run_stage):
    site = SoundSite(sound="full")
    pid = make_post()
    run_stage(site)
    rows = sub_state(env, pid)
    assert len(rows) == 1 and rows[0][0] == FINAL and "required sound missing" in rows[0][1].lower(), rows
    assert not rows[0][1].startswith(PREFIX)
    assert env.rows("SELECT key FROM kv WHERE key LIKE 'cr_connect_needed:%'") == []
    assert refusal_events(env) == []
    assert env.rows("SELECT key FROM kv WHERE key LIKE 'requires_sound:%'") == [("requires_sound:cr-1",)]


def test_a_plain_still_open_form_stays_a_retryable_failure_with_no_flag(env, make_post, run_stage, run_submit):
    site = NotConnectedSite(match=None, on_press="stay")  # the site silently refuses: nothing sent, nothing shown
    pid = make_post()
    run_stage(site)

    rows = sub_state(env, pid)
    assert all(s not in ("submitted", "unknown", FINAL) for s, _d in rows), f"a plain refusal must stay retryable: {rows}"
    assert all(not d.startswith(PREFIX) for _s, d in rows), rows
    assert env.rows("SELECT key FROM kv WHERE key LIKE 'cr_connect_needed:%'") == []
    assert refusal_events(env) == []
    loads = site.loads()
    run_submit(site, pid)
    assert site.loads() > loads, "a plain failure is tried again"


def test_a_link_that_does_not_point_to_the_connect_page_is_not_the_account_refusal(env, make_post, run_stage):
    """The control for the link rule: an `a` in place of the button whose href is a settings tab without connect=1."""
    site = NotConnectedSite(match="*", mode="link", href="/c/settings?tab=billing")
    pid = make_post()
    run_stage(site)

    assert site.all("connect_refused"), "setup: the fake site showed its replacement link"
    rows = sub_state(env, pid)
    assert all(s != FINAL for s, _d in rows), f"a settings link without connect=1 was taken for the refusal: {rows}"
    assert all(not d.startswith(PREFIX) for _s, d in rows), rows
    assert env.rows("SELECT key FROM kv WHERE key LIKE 'cr_connect_needed:%'") == []
    assert site.all("settings_click") == [] and site.settings_hits == []
