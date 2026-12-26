"""Paused Content Rewards campaign at join: immediate paused result, kv paused:<id>, 24h cooldown (ROUND-SPEC B).

Written strictly from ROUND-SPEC.md section B and existing real-browser test helpers (tests/realbrowser.py,
tests/test_contentrewards_submit_form.py, tests/test_contentrewards_required_sound.py), without reading anything
under autoclip/src.

Harness: real patchright + headless Chrome through tests/realbrowser.py, serving a fake contentrewards.com
campaign page over request interception (no network, no sleeps, no wait loops). Both `contentrewards.join_campaign`
and `loop.join_stage` / `loop.work_order` / `loop.pick_heavy_job` run for real.

Covers:
  - Disabled "Join Campaign" button + each of the three live paused/budget banners:
      1. "Paused" with "The brand requested a refund. Payouts are on hold"
      2. "Paused by the brand since Dec 7"
      3. "Out of budget since Dec 7"
    returns JoinResult with status == "paused" immediately (well below the 30 s click timeout).
  - Case-insensitive matching and 200-character truncation of stored `text`.
  - Loop integration:
      * does NOT count toward the join failure limit (no fail:join:<id> increment);
      * does NOT record a self-heal signature;
      * does NOT spend daily join budget or mark the campaign joined;
      * writes kv `paused:<campaign_id>` = JSON {"text": "<matching line, <= 200 chars>", "ts": "<iso>"};
      * logs info `campaign paused at join` with `campaign_id` and `text`;
      * treats the campaign as not live for 24 hours from `ts`; after 24 hours allows one new join attempt,
        and a still-paused page rewrites the kv entry.
  - Controls:
      * disabled "Join Campaign" button WITHOUT paused / out of budget / requested a refund text keeps
        today's failure behaviour (not status "paused", no paused:<id> kv, no paused log);
      * enabled "Join Campaign" button still clicks and joins even if brief text contains the word "paused";
      * PAUSE file produces status "paused" without writing paused:<id> or logging `campaign paused at join`.
"""
from __future__ import annotations

import importlib
import json
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

from conftest import MIDDAY, iso, make_campaign
from loopclock import FakeClock
from loopkit import neutralize_stages, pick_campaign
from nichekit import fleet
from realbrowser import patched_browser
from test_join_gate_nospeech import job_cid, joins_total, kv, use_settings
from test_refused_campaigns_free_slots import FAR_END, IG, add, ids, order


def signatures(env) -> list[dict]:
    return [dict(r) for r in env.conn.execute("SELECT * FROM fix_signatures ORDER BY first_seen")]

HOST = "contentrewards.com"
CAMPAIGN_ID = "cr-paused"
CAMPAIGN_URL = f"https://{HOST}/c/campaigns/{CAMPAIGN_ID}"

SCREENS = {
    "refund": (
        '<div role="alert" class="banner">'
        '<h2>Paused</h2>'
        '<p>The brand requested a refund. Payouts are on hold</p>'
        '</div>'
    ),
    "paused_brand": (
        '<div role="alert" class="banner">'
        '<p>Paused by the brand since Dec 7</p>'
        '</div>'
    ),
    "out_of_budget": (
        '<div role="alert" class="banner">'
        '<p>Out of budget since Dec 7</p>'
        '</div>'
    ),
    "none": (
        '<div class="notice">'
        '<p>Applications are temporarily locked while assets sync.</p>'
        '</div>'
    ),
}

EXPECTED_MATCH_SUBSTRINGS = {
    "refund": ("paused", "requested a refund"),
    "paused_brand": ("paused by the brand since dec 7",),
    "out_of_budget": ("out of budget since dec 7",),
}

FAST_BUDGET_S = 10.0  # well below the 30 s Playwright click timeout


class PausedSite:
    """Fake contentrewards.com campaign page with a Join Campaign button and optional paused banner."""

    def __init__(
        self,
        *,
        screen: str = "paused_brand",
        button_disabled: bool = True,
        aria_disabled: bool = False,
        custom_banner: str | None = None,
    ) -> None:
        self.screen = screen
        self.button_disabled = button_disabled
        self.aria_disabled = aria_disabled
        self.custom_banner = custom_banner
        self.events: list[tuple[str, str]] = []

    def loads(self) -> int:
        return sum(1 for name, _d in self.events if name == "load")

    def join_clicks(self) -> int:
        return sum(1 for name, _d in self.events if name == "join_click")

    def html(self) -> str:
        banner = (
            f'<div role="alert" class="banner"><p>{self.custom_banner}</p></div>'
            if self.custom_banner is not None
            else SCREENS[self.screen]
        )
        attrs = []
        if self.button_disabled and not self.aria_disabled:
            attrs.append("disabled")
        if self.aria_disabled:
            attrs.append('aria-disabled="true"')
        attr_str = (" " + " ".join(attrs)) if attrs else ""
        return f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Campaign</title></head>
<body>
  <main>
    <h1>Clip the Daily Podcast</h1>
    {banner}
    <p>Earn $3.00 per 1,000 views clipping episodes.</p>
    <div id="actions">
      <button id="join" type="button"{attr_str}>Join Campaign</button>
    </div>
    <div id="member" hidden>
      <button id="open" type="button">Submit clip</button>
      <a href="https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrSt">Campaign Footage</a>
      <p>Creator requirements: Post on Instagram Reels or YouTube Shorts.</p>
    </div>
  </main>
  <script>
    const beacon = (n, d) => fetch('/__t/' + n + '?d=' + encodeURIComponent(d || ''), {{keepalive: true}}).catch(() => {{}});
    beacon('load');
    const btn = document.getElementById('join');
    btn.addEventListener('click', () => {{
      if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') return;
      beacon('join_click');
      btn.hidden = true;
      document.getElementById('member').hidden = false;
    }});
  </script>
</body>
</html>"""

    def install(self, ctx) -> None:
        ctx.route("**/*", self._route)

    def _route(self, route) -> None:
        u = urlparse(route.request.url)
        if u.hostname not in (HOST, "www." + HOST):
            route.abort()
            return
        if u.path.startswith("/__t/"):
            q = parse_qs(u.query)
            self.events.append((u.path[len("/__t/"):], (q.get("d") or [""])[0]))
            route.fulfill(status=204, body="")
        elif u.path.startswith("/c/campaigns/"):
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self.html())
        else:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body></body></html>")


@pytest.fixture(autouse=True)
def guards():
    """Override conftest's subprocess/socket guard: this module drives real headless Chrome."""
    return None


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def clock(monkeypatch):
    fc = FakeClock(MIDDAY)
    fc.install(monkeypatch)
    return fc


@pytest.fixture
def env(make_env, monkeypatch, public, clock):
    from autoclip.post import browser as B

    public.result = False
    e = make_env(fleet())
    neutralize_stages(monkeypatch)
    monkeypatch.setattr(B, "pause", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)
    use_settings(e, top_n_campaigns=5)
    c = make_campaign(
        id=CAMPAIGN_ID,
        source="contentrewards",
        url=CAMPAIGN_URL,
        title="Podcast Show Paused",
        brief_text="Clip the best moments of the podcast episode and add captions.",
        platforms=list(IG),
        cpm_by_platform={"instagram": 3.0},
        score=90.0,
        ends_at=FAR_END,
    )
    pick_campaign(e, c, status="open")
    e.conn.execute("UPDATE campaigns SET score=90.0 WHERE id=?", (CAMPAIGN_ID,))
    e.conn.commit()
    return e


def log_records(env) -> list[dict]:
    out: list[dict] = []
    if env.cfg.logs_dir.exists():
        for p in sorted(env.cfg.logs_dir.glob("*.jsonl")):
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return out


def paused_logs(env, cid: str | None = None) -> list[dict]:
    evs = [r for r in log_records(env) if r.get("msg") == "campaign paused at join"]
    if cid is not None:
        evs = [r for r in evs if r.get("campaign_id") == cid]
    return evs


def paused_kv(env, cid: str = CAMPAIGN_ID) -> dict | None:
    raw = kv(env, f"paused:{cid}")
    if raw is None:
        return None
    return json.loads(raw) if isinstance(raw, str) else raw


def status_of(res) -> str:
    if isinstance(res, dict):
        return str(res.get("status") or res.get("action") or "")
    return str(res.status)


# ================================================================================================================
# 1. Real browser join_campaign on all three live paused screens
# ================================================================================================================
@pytest.mark.parametrize("screen", ["refund", "paused_brand", "out_of_budget"])
def test_join_campaign_returns_paused_immediately_for_each_live_banner(env, monkeypatch, screen):
    from autoclip.submit import contentrewards as cr

    site = PausedSite(screen=screen, button_disabled=True)
    t0 = time.monotonic()
    with patched_browser(monkeypatch, site):
        res = cr.join_campaign(env.cfg, CAMPAIGN_URL)
    elapsed = time.monotonic() - t0

    assert site.loads() >= 1, f"page never loaded; events={site.events}"
    assert res.status == "paused", f"screen={screen}: expected status='paused', got {res!r}"
    assert elapsed < FAST_BUDGET_S, f"screen={screen}: took {elapsed:.1f}s (must not wait for click timeout)"
    detail_low = (res.detail or "").lower()
    assert any(sub in detail_low for sub in EXPECTED_MATCH_SUBSTRINGS[screen]), (
        f"screen={screen}: expected matching banner line in detail, got {res.detail!r}"
    )


# ================================================================================================================
# 2. Full loop.join_stage integration: kv, no failure count, no self-heal, info log, truncation
# ================================================================================================================
def test_join_stage_on_paused_campaign_sets_kv_logs_info_and_skips_failure_and_selfheal(env, loop, clock, monkeypatch):
    site = PausedSite(screen="paused_brand", button_disabled=True)
    t0 = time.monotonic()
    with patched_browser(monkeypatch, site):
        res = loop.join_stage(env.conn, env.cfg, CAMPAIGN_ID)
    elapsed = time.monotonic() - t0

    assert site.loads() >= 1
    assert status_of(res) == "paused", res
    assert elapsed < FAST_BUDGET_S, f"took {elapsed:.1f}s"

    # Not a failure: no fail:join increment, no self-heal signature, no join budget spent, not joined
    assert int(kv(env, f"fail:join:{CAMPAIGN_ID}") or 0) == 0, kv(env, f"fail:join:{CAMPAIGN_ID}")
    assert signatures(env) == [], f"paused campaign must not be recorded for self-heal: {signatures(env)}"
    assert joins_total(env, clock.now()) == 0
    status = env.rows("SELECT status FROM campaigns WHERE id=?", (CAMPAIGN_ID,))[0][0]
    assert status != "joined", status

    # kv paused:<campaign_id> = JSON {"text": ..., "ts": <iso>}
    entry = paused_kv(env, CAMPAIGN_ID)
    assert isinstance(entry, dict), f"paused:{CAMPAIGN_ID} must be JSON object, got {entry!r}"
    assert set(entry) >= {"text", "ts"}, entry
    assert "paused by the brand since dec 7" in entry["text"].lower(), entry
    assert len(entry["text"]) <= 200, entry
    ts = datetime.fromisoformat(entry["ts"])
    assert ts.tzinfo is not None, entry

    # Info log `campaign paused at join` with campaign_id and text
    logs = paused_logs(env, CAMPAIGN_ID)
    assert len(logs) == 1, f"expected one 'campaign paused at join' log, got {logs}"
    assert logs[0].get("level") == "info", logs[0]
    assert logs[0].get("campaign_id") == CAMPAIGN_ID, logs[0]
    assert logs[0].get("text") == entry["text"], logs[0]


def test_paused_banner_matching_is_case_insensitive_and_truncates_text_to_200_chars(env, loop, monkeypatch):
    long_banner = "OUT OF BUDGET SINCE DEC 7 " + ("detail " * 40)
    site = PausedSite(custom_banner=long_banner, button_disabled=True)
    with patched_browser(monkeypatch, site):
        res = loop.join_stage(env.conn, env.cfg, CAMPAIGN_ID)

    assert status_of(res) == "paused", res
    entry = paused_kv(env, CAMPAIGN_ID)
    assert entry is not None, "paused:<id> must be set for uppercase OUT OF BUDGET"
    assert "out of budget" in entry["text"].lower(), entry
    assert len(entry["text"]) <= 200, f"text must be at most 200 chars, got {len(entry['text'])}"
    logs = paused_logs(env, CAMPAIGN_ID)
    assert len(logs) == 1 and len(logs[0].get("text", "")) <= 200, logs


# ================================================================================================================
# 3. 24-hour not-live cooldown, single retry after 24h, rewrite when still paused
# ================================================================================================================
def test_paused_campaign_is_not_live_for_24h_then_retries_once_and_rewrites_kv(env, loop, clock, monkeypatch):
    add(env, loop, "cr-next", 50.0, status="open", platforms=IG, lane="music")

    # Initial join hits paused page
    with patched_browser(monkeypatch, PausedSite(screen="refund", button_disabled=True)):
        res1 = loop.join_stage(env.conn, env.cfg, CAMPAIGN_ID)
    assert status_of(res1) == "paused", res1
    entry1 = paused_kv(env, CAMPAIGN_ID)
    assert entry1 is not None
    ts1 = datetime.fromisoformat(entry1["ts"])

    # Within 24h: campaign is not live, dropped from work_order, picker picks cr-next
    before_24h = clock.now() + timedelta(hours=23, minutes=59)
    assert CAMPAIGN_ID not in ids(order(env, loop, before_24h))
    job_during = loop.pick_heavy_job(env.conn, env.cfg, before_24h)
    assert job_during is not None and job_during[0] == "join" and job_cid(job_during) == "cr-next", job_during

    # After 24h: one new join attempt is allowed
    clock.advance(timedelta(hours=24, minutes=1))
    after_24h = clock.now()
    assert CAMPAIGN_ID in ids(order(env, loop, after_24h))
    job_retry = loop.pick_heavy_job(env.conn, env.cfg, after_24h)
    assert job_retry is not None and job_retry[0] == "join" and job_cid(job_retry) == CAMPAIGN_ID, job_retry

    # Still paused page rewrites paused:<id> with a fresh ts and blocks it for another 24h
    with patched_browser(monkeypatch, PausedSite(screen="out_of_budget", button_disabled=True)):
        res2 = loop.join_stage(env.conn, env.cfg, CAMPAIGN_ID)
    assert status_of(res2) == "paused", res2
    entry2 = paused_kv(env, CAMPAIGN_ID)
    assert entry2 is not None
    ts2 = datetime.fromisoformat(entry2["ts"])
    assert ts2 > ts1, (entry1, entry2)
    assert "out of budget" in entry2["text"].lower(), entry2
    assert int(kv(env, f"fail:join:{CAMPAIGN_ID}") or 0) == 0
    assert CAMPAIGN_ID not in ids(order(env, loop, after_24h + timedelta(minutes=1)))


# ================================================================================================================
# 4. Controls (must keep today's behaviour)
# ================================================================================================================
def test_control_disabled_join_button_without_paused_text_keeps_todays_behaviour(env, loop, monkeypatch):
    site = PausedSite(screen="none", button_disabled=True)
    with patched_browser(monkeypatch, site):
        res = loop.join_stage(env.conn, env.cfg, CAMPAIGN_ID)

    assert site.loads() >= 1
    assert status_of(res) != "paused", f"disabled button without paused/budget/refund text must not return paused: {res!r}"
    assert paused_kv(env, CAMPAIGN_ID) is None, "must not set paused:<id>"
    assert paused_logs(env, CAMPAIGN_ID) == [], "must not log campaign paused at join"
    assert int(kv(env, f"fail:join:{CAMPAIGN_ID}") or 0) >= 1, "still counts as a join failure"


def test_control_enabled_join_button_still_joins_even_when_page_text_mentions_paused(env, monkeypatch):
    from autoclip.submit import contentrewards as cr

    site = PausedSite(
        button_disabled=False,
        custom_banner="Tip: never leave the game paused while recording highlights.",
    )
    with patched_browser(monkeypatch, site):
        res = cr.join_campaign(env.cfg, CAMPAIGN_URL)

    assert site.loads() >= 1 and site.join_clicks() == 1, site.events
    assert res.status == "joined", res
    assert paused_kv(env, CAMPAIGN_ID) is None


def test_control_pause_file_does_not_mark_campaign_paused(env, loop, clock):
    env.touch_pause()
    res = loop.join_stage(env.conn, env.cfg, CAMPAIGN_ID)

    assert status_of(res) in ("paused", "skip"), res
    assert paused_kv(env, CAMPAIGN_ID) is None, "PAUSE file must not write paused:<campaign_id>"
    assert paused_logs(env, CAMPAIGN_ID) == [], "PAUSE file must not log campaign paused at join"
    assert CAMPAIGN_ID in ids(order(env, loop, clock.now())), "PAUSE file must not mark campaign not live"


def test_control_profile_busy_paused_join_does_not_mark_campaign_paused(env, loop, clock, monkeypatch):
    from types import SimpleNamespace
    import autoclip.submit.contentrewards as cr

    monkeypatch.setattr(
        cr,
        "join_campaign",
        lambda *a, **k: SimpleNamespace(status="paused", footage_urls=[], detail="profile busy", requires_sound=False),
    )
    res = loop.join_stage(env.conn, env.cfg, CAMPAIGN_ID)

    assert status_of(res) == "paused", res
    assert paused_kv(env, CAMPAIGN_ID) is None, "profile busy must not write paused:<campaign_id>"
    assert paused_logs(env, CAMPAIGN_ID) == [], "profile busy must not log campaign paused at join"
    assert CAMPAIGN_ID in ids(order(env, loop, clock.now())), "profile busy must not mark campaign not live"
