"""Never post a clip for a Content Rewards campaign that is not accepting submissions (ROUND-SPEC.md R1 to R8).

Written from ROUND-SPEC.md, the live facts of 2026-12-15 and the public surface only. Nothing here reads a function
body under autoclip/src.

THE SEAM THE BUILDER MUST PROVIDE (the public contract these tests are written against)
------------------------------------------------------------------------------------------
Module `autoclip.campaignstatus`:

    CAMPAIGN_STATUS_FRESH_MIN = 60      # a reading is fresh when it is at most this many minutes old
    CAMPAIGN_STATUS_STALE_H = 6         # an unreadable page falls back to the last reading only while it is younger

    @dataclass Reading(accepting: bool, reason: str, ts: datetime)      # ts is timezone aware (UTC)

    classify(data_status: str | None, status_line: str | None) -> tuple[bool, str]
        pure. accepting iff data_status == "active" and status_line, trimmed, starts with "Accepting"
        (case-insensitive). The reason has at most 200 characters and is visible page text only.

    read_public(campaign) -> Reading
        does the network read of the campaign's public detail page (no login, no bot profile). It may raise.
        The tests replace THIS ONE FUNCTION (every autoclip module attribute bound to it, through
        loopkit._patch_everywhere, and the module attribute itself). The rest of the bot must call it
        for every read of a public detail page, with the Campaign (or its id as a fallback) as the only argument.

    record(conn, campaign_id, reading) -> None      # R1: one stored reading per campaign, the newest wins
    latest(conn, campaign_id) -> Reading | None

Everything else is asserted through existing public entry points: loop.post_stage (real and dry_run=True),
loop.plan_posts, loop.scan_clips, loop.work_order, loop.pick_heavy_job, loop.clip_allowed, loop.submit_stage,
loop.run (one pass), scout.run, the posts, clips, submissions, account_events and kv tables, the jsonl logs
(`msg == "campaign paused"`, `level == "warning"`, fields `campaign_id` and `reason`) and the owner notices
(`logs/needs-you.md`, one line containing "campaign paused" per notice).

Where the spec leaves a place open (where the "campaign paused: <text>" reason of a closed submission is kept, where
the reason "status unknown" is shown) the tests accept any place in the database, the logs, the owner notices or the
returned records, and require the exact wording to be there (see world_text).
"""
from __future__ import annotations

import dataclasses
import functools
import importlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from conftest import MIDDAY, iso, make_campaign, set_submit_button
from loopclock import FakeClock
from loopkit import _patch_everywhere, neutralize_stages, pick_campaign, run_loop_once, seed_ready_clip, utcnow  # noqa: F401  (utcnow opts into the fixed midday clock)
from selfimprovekit import all_log_text, needs_you_text
from test_join_gate_nospeech import add_sources, job_cid, kv_set, use_settings
from test_selfheal_loop import PostStub, install_submit, post_result

try:
    from autoclip import campaignstatus as cs

    CS_ERROR = ""
except ImportError as exc:  # the module does not exist yet: every test fails with a clear message
    cs = None  # type: ignore[assignment]
    CS_ERROR = f"campaignstatus missing: {exc}"

SCRIPTS_CAMPAIGN_STATUS = True  # conftest: this module scripts campaignstatus.read_public itself
NOW = MIDDAY  # 2026-12-01 12:00 UTC, the fixed clock of the loop suites
FAR_END = iso(NOW + timedelta(days=30))
PODCASTS = "podcasts"
IG = ["instagram"]

# the live case: Savvy (b001c4a9 style ids) is paused by the brand, a second campaign in the same niche still accepts
SAVVY = "cr-1487da74"
SAVVY_TITLE = "Savvy Money Podcast Clips"
OTHER = "cr-7c3a90e1"
OTHER_TITLE = "Podcast Alpha Weekly Clips"
DUNE = "cr-f4016f60"
DUNE_TITLE = "Dune Awakening Podcast Moments"
PAUSED_LINE = "Paused by the brand since Dec 15"
ACCEPTING_LINE = "Accepting submissions"
NOT_ACCEPTING_LINE = "Not accepting submissions"
# the three ways the live page says it (the refund wording is the one the join step already knows from the live site)
PAUSE_TEXTS = ["Paused by the brand since Dec 15", "Out of budget since Dec 7", "The brand requested a refund. Payouts are on hold"]


def need() -> None:
    if cs is None:
        pytest.fail(CS_ERROR, pytrace=False)


def as_utc(d: datetime) -> datetime:
    return d if d.tzinfo is not None else d.replace(tzinfo=timezone.utc)


def same_time(a: datetime, b: datetime) -> bool:
    return as_utc(a) == as_utc(b)


# ================================================================================================================
# fakes and the world
# ================================================================================================================
class PublicPages:
    """Stands in for campaignstatus.read_public: scripted public detail pages, every call recorded.

    A page is a pair (data status, "Status:" line) run through the real classify, or an exception (page unreadable).
    A campaign nobody scripted shows an accepting page."""

    def __init__(self) -> None:
        self.now = NOW
        self.pages: dict = {}
        self.calls: list[str] = []

    def show(self, cid: str, data_status, status_line) -> None:
        self.pages[cid] = (data_status, status_line)

    def accepting(self, cid: str) -> None:
        self.show(cid, "active", ACCEPTING_LINE)

    def paused(self, cid: str, line: str = PAUSED_LINE) -> None:
        self.show(cid, "paused", line)

    def down(self, cid: str, exc: BaseException | None = None) -> None:
        self.pages[cid] = exc if exc is not None else OSError("connection reset by peer")

    def __call__(self, campaign):
        cid = getattr(campaign, "id", campaign)
        self.calls.append(str(cid))
        page = self.pages.get(cid, ("active", ACCEPTING_LINE))
        if isinstance(page, BaseException):
            raise page
        accepting, reason = cs.classify(*page)
        return cs.Reading(accepting=accepting, reason=reason, ts=self.now)


class PostSpy(PostStub):
    """The social posting lane: records which file went out and which public pages had been read by then."""

    def __init__(self, page: PublicPages) -> None:
        super().__init__(post_result("published"))
        self.page = page
        self.paths: list[str] = []
        self.reads_at_call: list[list[str]] = []

    def __call__(self, cfg, platform, account_id, video_path, caption, hashtags, title=None, idempotency_key=None, **kw):
        self.paths.append(str(video_path))
        self.reads_at_call.append(list(self.page.calls))
        return super().__call__(cfg, platform, account_id, video_path, caption, hashtags, title, idempotency_key, **kw)


class World:
    def __init__(self, env, tmp_path, page: PublicPages, spy: PostSpy) -> None:
        self.env, self.tmp, self.page, self.spy = env, tmp_path, page, spy
        self.loop = importlib.import_module("autoclip.loop")
        self.paths: dict[str, str] = {}

    # -- seeding
    def campaign(self, cid: str, title: str, score: float, *, status: str = "joined", source: str = "contentrewards",
                 ends_at: str = FAR_END, **over):
        c = make_campaign(id=cid, source=source, url=f"https://www.{source}.example/c/{cid}", title=title,
                          platforms=list(IG), cpm_by_platform={"instagram": 3.0}, score=float(score), ends_at=ends_at,
                          **over)
        pick_campaign(self.env, c, status=status)
        self.env.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(score), cid))
        self.env.conn.commit()
        return c

    def clip(self, cid: str, name: str, score: float = 80.0) -> str:
        path = self.tmp / f"{cid}-{name}.mp4"
        path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
        clip_id = seed_ready_clip(self.env, campaign_id=cid, path=path, platform="instagram")
        payload = json.loads(self.env.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])
        payload.update(score=float(score), phash=f"ph-{cid}-{name}")
        self.env.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(payload), float(score), clip_id))
        self.env.conn.commit()
        self.paths[str(clip_id)] = str(path)
        return str(clip_id)

    def put(self, cid: str, accepting: bool, minutes_ago: float, reason: str | None = None, now: datetime = NOW) -> None:
        """A stored reading made `minutes_ago` minutes before `now` (written with the public record function)."""
        text = reason or (ACCEPTING_LINE if accepting else PAUSED_LINE)
        cs.record(self.env.conn, cid, cs.Reading(accepting=accepting, reason=text, ts=now - timedelta(minutes=minutes_ago)))

    # -- the calls under test
    def stage(self, account: str = "ig1", now: datetime = NOW, dry: bool = False) -> dict:
        out = self.loop.post_stage(self.env.conn, self.env.cfg, now=now, account_id=account, dry_run=dry)
        assert out, f"post_stage gave nothing for {account}"
        return out[0]

    def plan(self, now: datetime = NOW) -> dict[str, dict]:
        return {e["account"]: e for e in self.loop.plan_posts(self.env.conn, self.env.cfg, now)}

    # -- observation
    def posted_campaigns(self) -> list[str]:
        return [r[0] for r in self.env.rows(
            "SELECT c.campaign_id FROM posts p JOIN clips c ON c.id = p.clip_id ORDER BY p.id")]

    def clip_status(self, clip_id: str) -> str:
        return self.env.rows("SELECT status FROM clips WHERE id=?", (clip_id,))[0][0]

    def campaign_status(self, cid: str) -> str:
        return self.env.rows("SELECT status FROM campaigns WHERE id=?", (cid,))[0][0]

    def snapshot(self) -> dict:
        """Every table the bot keeps, except the pacing day plan that a dry run of the post stage has always drawn."""
        tables = ("clips", "posts", "submissions", "campaigns", "sources", "account_events")
        snap = {t: self.env.rows(f"SELECT * FROM {t} ORDER BY 1, 2") for t in tables}
        snap["kv"] = self.env.rows("SELECT key, value FROM kv WHERE key NOT LIKE 'pacing:%' ORDER BY key")
        return snap


@pytest.fixture
def env(make_env, monkeypatch, public):
    public.result = False
    created = iso(NOW - timedelta(days=12))
    return make_env([
        {"id": "ig1", "platform": "instagram", "niche": PODCASTS, "created_at": created},
        {"id": "ig2", "platform": "instagram", "niche": PODCASTS, "created_at": created},
    ])


@pytest.fixture
def page(monkeypatch, env):
    fake = PublicPages()
    if cs is not None:  # without the module every test fails in its first line (need), not in a fixture
        _patch_everywhere(monkeypatch, cs.read_public, fake)
        monkeypatch.setattr(cs, "read_public", fake)
    return fake


@pytest.fixture
def w(env, page, monkeypatch, tmp_path):
    import autoclip.post as postmod

    spy = PostSpy(page)
    _patch_everywhere(monkeypatch, postmod.post, spy)
    install_submit(monkeypatch)
    monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)
    return World(env, tmp_path, page, spy)


@pytest.fixture
def live(w):
    """The live case: Savvy is the best ranked campaign (its clip is the top pick), a second podcast campaign is behind it."""
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    w.campaign(OTHER, OTHER_TITLE, 60.0)
    w.savvy_clip = w.clip(SAVVY, "ep12", 95.0)
    w.other_clip = w.clip(OTHER, "ep40", 70.0)
    return w


# ---- reading what the bot told the owner and the logs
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


def warning_events(env, cid: str | None = None) -> list[dict]:
    return [r for r in log_records(env) if r.get("msg") == "campaign paused" and r.get("level") == "warning"
            and (cid is None or r.get("campaign_id") == cid)]


def notices(env) -> list[str]:
    return [ln for ln in needs_you_text(env.cfg).splitlines() if "campaign paused" in ln.lower()]


def world_text(env, *extra) -> str:
    """Every word the bot kept: the rows of the tables that can carry a reason, the logs, the owner notices and the
    records the call under test returned. Used where the spec fixes the wording but not the place."""
    parts = [repr(x) for x in extra]
    for table in ("submissions", "posts", "account_events", "kv", "clips"):
        parts += [str(tuple(r)) for r in env.conn.execute(f"SELECT * FROM {table}").fetchall()]
    parts += [all_log_text(env.cfg), needs_you_text(env.cfg)]
    return "\n".join(parts).casefold()


def mentions(env, *needles: str, extra=()) -> bool:
    text = world_text(env, *extra)
    return all(n.casefold() in text for n in needles)


# ================================================================================================================
# the constants and classify (pure)
# ================================================================================================================
def test_the_seam_constants_are_the_ones_the_spec_names():
    need()
    assert cs.CAMPAIGN_STATUS_FRESH_MIN == 60
    assert cs.CAMPAIGN_STATUS_STALE_H == 6


@pytest.mark.parametrize("data_status, line, accepting", [
    ("active", "Accepting submissions", True),
    ("active", "accepting submissions", True),
    ("active", "ACCEPTING SUBMISSIONS", True),
    ("active", "  Accepting submissions until Dec 30  ", True),
    ("active", "\tAccepting", True),
    ("active", "Not accepting submissions", False),       # Dune Awakening on the live site
    ("active", "Paused by the brand since Dec 15", False),
    ("active", "Closed", False),
    ("active", "", False),
    ("active", "   ", False),
    ("active", None, False),
    ("paused", "Accepting submissions", False),           # the data says paused, whatever the line says
    ("paused", "Paused by the brand since Dec 15", False),
    ("completed", "Accepting submissions", False),
    ("closed", "Accepting submissions", False),
    ("", "Accepting submissions", False),
    (None, "Accepting submissions", False),
    (None, None, False),
])
def test_classify_accepts_only_active_data_with_an_accepting_status_line(data_status, line, accepting):
    need()
    got, reason = cs.classify(data_status, line)
    assert got is accepting
    assert isinstance(reason, str) and len(reason) <= 200
    if not accepting:
        assert reason.strip(), "a not accepting reading always says why"


def test_classify_reason_for_the_not_accepting_line_is_that_visible_line():
    need()
    ok, reason = cs.classify("active", NOT_ACCEPTING_LINE)
    assert ok is False and "not accepting" in reason.lower()
    ok, reason = cs.classify("paused", PAUSED_LINE)
    assert ok is False and "paused" in reason.lower()


def test_classify_a_page_with_a_data_status_but_no_status_line_is_not_accepting_and_says_missing():
    ok, reason = cs.classify("active", None)
    assert ok is False and "missing" in reason.lower()


def test_the_status_line_is_the_text_after_status_up_to_the_next_period():
    page = ("<p>Clip the Savvy podcast for $1.50 per 1,000 views. Status: Accepting clips. Payouts every Friday.</p>")
    line = cs.visible_status_line(page)
    assert line is not None and line.strip().lower().startswith("accepting") and "payouts" not in line.lower()
    assert cs.classify("active", line)[0] is True
    closed = cs.visible_status_line("<p>Clip the Savvy podcast. Status: Not accepting submissions. Paused by the brand.</p>")
    assert closed is not None and closed.strip().lower().startswith("not accepting")
    assert cs.classify("active", closed)[0] is False
    assert cs.visible_status_line("<p>Clip the Savvy podcast. Payouts every Friday.</p>") is None


def test_classify_cuts_a_very_long_status_line_to_200_characters():
    need()
    long_line = "Not accepting submissions " + "because the brand is reviewing every clip " * 40
    ok, reason = cs.classify("active", long_line)
    assert ok is False and 0 < len(reason) <= 200
    ok, reason = cs.classify("active", "Accepting submissions " + "x" * 900)
    assert ok is True and len(reason) <= 200


# ================================================================================================================
# R1: store
# ================================================================================================================
def test_r1_a_stored_reading_comes_back_with_its_three_facts(env):
    need()
    ts = NOW - timedelta(minutes=17)
    cs.record(env.conn, SAVVY, cs.Reading(accepting=False, reason=PAUSED_LINE, ts=ts))
    got = cs.latest(env.conn, SAVVY)
    assert got is not None and got.accepting is False and got.reason == PAUSED_LINE and same_time(got.ts, ts)


def test_r1_a_campaign_nobody_read_has_no_reading(env):
    need()
    assert cs.latest(env.conn, "cr-never-read") is None


def test_r1_the_newest_record_of_a_campaign_wins_and_campaigns_do_not_mix(env):
    need()
    t1, t2, t3 = NOW - timedelta(hours=5), NOW - timedelta(hours=3), NOW - timedelta(hours=1)
    cs.record(env.conn, SAVVY, cs.Reading(accepting=True, reason=ACCEPTING_LINE, ts=t1))
    cs.record(env.conn, OTHER, cs.Reading(accepting=True, reason=ACCEPTING_LINE, ts=t1))
    cs.record(env.conn, SAVVY, cs.Reading(accepting=False, reason=PAUSED_LINE, ts=t2))
    cs.record(env.conn, SAVVY, cs.Reading(accepting=True, reason=ACCEPTING_LINE, ts=t3))
    assert cs.latest(env.conn, SAVVY).accepting is True and same_time(cs.latest(env.conn, SAVVY).ts, t3)
    assert cs.latest(env.conn, OTHER).accepting is True and same_time(cs.latest(env.conn, OTHER).ts, t1)
    cs.record(env.conn, SAVVY, cs.Reading(accepting=False, reason=PAUSED_LINE, ts=NOW))
    assert cs.latest(env.conn, SAVVY).accepting is False and cs.latest(env.conn, OTHER).accepting is True


def test_r1_readings_live_in_the_bots_database_not_in_memory(env):
    need()
    cs.record(env.conn, SAVVY, cs.Reading(accepting=False, reason=PAUSED_LINE, ts=NOW))
    from autoclip import db

    other_conn = db.connect(env.cfg)
    assert cs.latest(other_conn, SAVVY) is not None and cs.latest(other_conn, SAVVY).accepting is False


# ================================================================================================================
# R3 and the live case: nothing is posted for a paused campaign, the account posts the next campaign
# ================================================================================================================
def test_live_case_a_paused_campaign_is_not_posted_and_the_account_posts_the_other_campaign(live):
    # setup sanity: with both campaigns accepting the best ranked clip is Savvy's (so the hold is what changes the pick)
    assert str(live.stage(dry=True)["clip"]) == live.savvy_clip

    live.page.paused(SAVVY)
    live.page.accepting(OTHER)
    out = live.stage("ig1")

    assert out["action"] == "post", out
    assert live.spy.paths == [live.paths[live.other_clip]], "the account posted the clip of the accepting campaign"
    assert live.posted_campaigns() == [OTHER]
    assert live.clip_status(live.savvy_clip) == "ready", "the paused campaign's clip is kept, not excluded or failed"
    assert live.paths[live.savvy_clip] and __import__("os").path.exists(live.paths[live.savvy_clip])
    assert live.campaign_status(SAVVY) == "joined", "the campaign row stays joined"
    # R3: both pages were read before the post, no login or social browser involved
    assert SAVVY in live.spy.reads_at_call[0] and OTHER in live.spy.reads_at_call[0]
    # R1: both readings were stored
    assert cs.latest(live.env.conn, SAVVY).accepting is False and "paused" in cs.latest(live.env.conn, SAVVY).reason.lower()
    assert cs.latest(live.env.conn, OTHER).accepting is True and same_time(cs.latest(live.env.conn, OTHER).ts, NOW)


def test_live_case_one_warning_and_one_owner_notice_for_the_pause(live):
    live.page.paused(SAVVY)
    live.stage("ig1")
    events = warning_events(live.env)
    assert len(events) == 1, events
    assert events[0].get("campaign_id") == SAVVY and "paused" in str(events[0].get("reason", "")).lower()
    assert len(notices(live.env)) == 1, needs_you_text(live.env.cfg)


def test_live_case_the_hold_applies_to_every_account_and_nothing_else_is_excluded(live):
    live.page.paused(SAVVY)
    live.stage("ig1")
    for account in ("ig1", "ig2"):
        entry = live.plan()[account]
        assert str(entry["clip"]) != live.savvy_clip, f"{account} must not be offered the paused campaign's clip"
    assert live.clip_status(live.savvy_clip) == "ready"


def test_live_case_a_later_pass_still_holds_and_does_not_repeat_the_notice(live):
    live.page.paused(SAVVY)
    live.stage("ig1")
    later = NOW + timedelta(hours=3)
    live.page.now = later
    live.stage("ig2", now=later)
    assert all(not p.endswith(f"{SAVVY}-ep12.mp4") for p in live.spy.paths)
    assert live.clip_status(live.savvy_clip) == "ready"
    assert len(notices(live.env)) == 1 and len(warning_events(live.env, SAVVY)) == 1


def test_status_active_but_the_status_line_says_not_accepting_is_held(w):
    w.campaign(DUNE, DUNE_TITLE, 92.0)
    w.campaign(OTHER, OTHER_TITLE, 60.0)
    dune_clip = w.clip(DUNE, "ep3", 96.0)
    w.clip(OTHER, "ep40", 70.0)
    w.page.show(DUNE, "active", NOT_ACCEPTING_LINE)
    assert cs.classify("active", NOT_ACCEPTING_LINE)[0] is False  # what read_public would conclude from that page
    out = w.stage("ig1")
    assert out["action"] == "post" and w.posted_campaigns() == [OTHER]
    assert w.clip_status(dune_clip) == "ready"
    reading = cs.latest(w.env.conn, DUNE)
    assert reading.accepting is False and "not accepting" in reading.reason.lower()


def test_only_the_paused_campaigns_clips_are_held_when_nothing_else_is_left(live):
    live.page.paused(SAVVY)
    live.env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (live.other_clip,))
    live.env.conn.commit()
    out = live.stage("ig1")
    assert out["action"] == "skip" and "campaign paused" in str(out["reason"]).lower(), out
    assert live.spy.paths == [] and live.posted_campaigns() == []
    assert live.clip_status(live.savvy_clip) == "ready"


# ---- R3: the freshness rule
@pytest.mark.parametrize("age_min", [0, 30, 59, 60, 61, 180])
def test_r3_a_reading_is_fresh_up_to_60_minutes_and_re_read_after(w, age_min):
    w.campaign(OTHER, OTHER_TITLE, 60.0)
    w.clip(OTHER, "ep40", 70.0)
    w.put(OTHER, True, age_min)
    w.page.accepting(OTHER)
    out = w.stage("ig1")
    assert out["action"] == "post" and w.posted_campaigns() == [OTHER]
    assert OTHER in w.page.calls, f"LI1: posting pass requires a live read regardless of stored age {age_min}m"  # LI1
    assert same_time(cs.latest(w.env.conn, OTHER).ts, NOW), "LI1: the live reading is stored"  # LI1


def test_r3_a_stale_accepting_reading_is_replaced_by_a_page_that_now_says_paused(live):
    live.put(SAVVY, True, 180)
    live.put(OTHER, True, 180)
    live.page.paused(SAVVY)
    live.page.accepting(OTHER)
    out = live.stage("ig1")
    assert out["action"] == "post" and live.posted_campaigns() == [OTHER]
    assert cs.latest(live.env.conn, SAVVY).accepting is False and same_time(cs.latest(live.env.conn, SAVVY).ts, NOW)
    assert live.clip_status(live.savvy_clip) == "ready"


def test_r3_a_fresh_accepting_reading_posts_without_reading_the_page_again(live):
    live.put(SAVVY, True, 10)
    live.page.paused(SAVVY)
    live.page.accepting(OTHER)
    out = live.stage("ig1")
    assert out["action"] == "post" and live.posted_campaigns() == [OTHER]  # LI1: live read catches pause even with 10m cached reading
    assert SAVVY in live.page.calls  # LI1
    assert live.clip_status(live.savvy_clip) == "ready"  # LI1


def test_r3_a_campaign_with_no_reading_yet_is_read_before_its_first_post(live):
    live.page.accepting(SAVVY)
    out = live.stage("ig1")
    assert out["action"] == "post" and live.posted_campaigns() == [SAVVY]
    assert SAVVY in live.spy.reads_at_call[0], "the page is read before the social browser is asked to post"
    assert cs.latest(live.env.conn, SAVVY).accepting is True


# ---- R3: the page cannot be read
@pytest.mark.parametrize("exc", [OSError("connection reset by peer"), TimeoutError("read timed out"), RuntimeError("HTTP 503")])
def test_unreadable_page_with_a_last_reading_2_hours_old_posts(live, exc):
    live.put(SAVVY, True, 120)
    live.page.down(SAVVY, exc)
    live.page.accepting(OTHER)
    out = live.stage("ig1")
    assert out["action"] == "post" and live.posted_campaigns() == [OTHER]  # LI2: unknown intake never posts blindly
    assert live.clip_status(live.savvy_clip) == "ready"  # LI2
    last = cs.latest(live.env.conn, SAVVY)
    assert last.accepting is True and same_time(last.ts, NOW - timedelta(minutes=120))  # LI2


@pytest.mark.parametrize("exc", [OSError("connection reset by peer"), TimeoutError("read timed out")])
def test_unreadable_page_with_a_last_reading_7_hours_old_is_held_with_status_unknown(live, exc):
    live.put(SAVVY, True, 7 * 60)
    live.page.down(SAVVY, exc)
    live.page.accepting(OTHER)
    out = live.stage("ig1")
    assert live.posted_campaigns() == [OTHER], "the account posts the next clip from the campaign it can verify"
    assert live.clip_status(live.savvy_clip) == "ready"
    assert mentions(live.env, "status unknown", extra=[out]), "the hold says why: status unknown"


@pytest.mark.parametrize("age_min", [5 * 60 + 59, 6 * 60, 6 * 60 + 1])
def test_the_stale_limit_is_6_hours_exactly(w, age_min):
    w.campaign(OTHER, OTHER_TITLE, 60.0)
    w.clip(OTHER, "ep40", 70.0)
    w.put(OTHER, True, age_min)
    w.page.down(OTHER)
    out = w.stage("ig1")
    assert out["action"] == "skip", out  # LI2: unreadable page holds regardless of prior reading age
    assert w.posted_campaigns() == []  # LI2


def test_unreadable_page_and_no_reading_at_all_is_held_with_status_unknown(live):
    live.page.down(SAVVY)
    live.page.accepting(OTHER)
    out = live.stage("ig1")
    assert live.posted_campaigns() == [OTHER]
    assert live.clip_status(live.savvy_clip) == "ready"
    assert mentions(live.env, "status unknown", extra=[out])


def test_unreadable_page_with_a_last_reading_that_was_paused_stays_held(live):
    live.put(SAVVY, False, 120)
    live.page.down(SAVVY)
    out = live.stage("ig1")
    assert live.posted_campaigns() == [OTHER] and out["action"] == "post"
    assert live.clip_status(live.savvy_clip) == "ready"


def test_unreadable_page_does_not_overwrite_the_last_reading(live):
    live.put(SAVVY, True, 120)
    live.page.down(SAVVY)
    live.stage("ig1")
    got = cs.latest(live.env.conn, SAVVY)
    assert got.accepting is True and same_time(got.ts, NOW - timedelta(minutes=120))


# ================================================================================================================
# R4: hold
# ================================================================================================================
def test_r4_a_stored_not_accepting_reading_holds_the_clips_on_every_account_without_any_page_read(live):
    live.put(SAVVY, False, 20)
    live.put(OTHER, True, 20)
    for account in ("ig1", "ig2"):
        entry = live.plan()[account]
        assert entry["action"] == "would_post" and str(entry["clip"]) == live.other_clip, entry
    assert live.page.calls == []


def test_r4_a_held_campaign_with_a_stale_not_accepting_reading_is_still_held(live):
    live.put(SAVVY, False, 3 * 24 * 60)  # three days old
    live.put(OTHER, True, 10)
    assert str(live.plan()["ig1"]["clip"]) == live.other_clip


def test_r4_the_plan_and_the_post_stage_name_campaign_paused_when_only_held_clips_are_left(live):
    live.env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (live.other_clip,))
    live.env.conn.commit()
    live.put(SAVVY, False, 20)
    entry = live.plan()["ig1"]
    assert entry["action"] == "skip" and "campaign paused" in entry["reason"].lower(), entry
    real = live.stage("ig1", dry=True)
    assert real["action"] == "skip" and "campaign paused" in str(real["reason"]).lower()
    assert str(real["reason"]) == entry["reason"], "the plan carries the same reason as the post stage"
    assert live.clip_status(live.savvy_clip) == "ready"


def test_r4_the_hold_leaves_files_and_ready_status_alone_through_real_passes(live):
    live.put(SAVVY, False, 20)
    live.put(OTHER, True, 20)
    live.stage("ig1")
    assert live.clip_status(live.savvy_clip) == "ready"
    import os

    assert os.path.exists(live.paths[live.savvy_clip])
    assert live.campaign_status(SAVVY) == "joined"


def test_r4_the_join_time_paused_flag_holds_a_joined_campaign_too(live):
    from autoclip import db

    db.set_paused_flag(live.env.conn, SAVVY, PAUSED_LINE, NOW - timedelta(hours=1))
    entry = live.plan()["ig1"]
    assert entry["action"] == "would_post" and str(entry["clip"]) == live.other_clip, entry
    assert live.clip_status(live.savvy_clip) == "ready"


def test_r4_a_campaign_that_is_merely_unseen_in_listings_still_posts(live):
    kv_set(live.env, f"unseen:{SAVVY}", "3")
    live.put(SAVVY, True, 10)
    entry = live.plan()["ig1"]
    assert entry["action"] == "would_post" and str(entry["clip"]) == live.savvy_clip, entry


def test_ruling4_a_newer_accepting_reading_beats_the_join_time_paused_flag(live):
    from autoclip import db

    db.set_paused_flag(live.env.conn, SAVVY, PAUSED_LINE, NOW - timedelta(hours=1))
    live.put(SAVVY, True, 10)       # read 10 minutes ago, the flag is 60 minutes old
    entry = live.plan()["ig1"]
    assert entry["action"] == "would_post" and str(entry["clip"]) == live.savvy_clip, entry


def test_ruling4_a_tie_between_the_flag_time_and_an_accepting_reading_counts_as_accepting(live):
    from autoclip import db

    db.set_paused_flag(live.env.conn, SAVVY, PAUSED_LINE, NOW - timedelta(hours=1))
    live.put(SAVVY, True, 60)
    assert str(live.plan()["ig1"]["clip"]) == live.savvy_clip


def test_ruling4_an_accepting_reading_older_than_the_flag_does_not_release_the_campaign(live):
    from autoclip import db

    live.put(SAVVY, True, 180)
    db.set_paused_flag(live.env.conn, SAVVY, PAUSED_LINE, NOW - timedelta(hours=1))
    assert str(live.plan()["ig1"]["clip"]) == live.other_clip


def test_ruling4_a_newer_not_accepting_reading_with_the_flag_stays_held(live):
    from autoclip import db

    db.set_paused_flag(live.env.conn, SAVVY, PAUSED_LINE, NOW - timedelta(hours=1))
    live.put(SAVVY, False, 10)
    assert str(live.plan()["ig1"]["clip"]) == live.other_clip


def test_ruling5_the_post_stage_does_not_re_read_a_held_campaign_only_the_scout_reopens_it(live):
    live.put(SAVVY, False, 180)
    live.put(OTHER, True, 10)
    live.page.accepting(SAVVY)      # it has reopened, but nobody has looked yet
    out = live.stage("ig1")
    assert out["action"] == "post" and live.posted_campaigns() == [OTHER]
    assert SAVVY not in live.page.calls, "the post stage does not re-read a campaign whose clips are held"
    assert cs.latest(live.env.conn, SAVVY).accepting is False
    run_scout(live, listed_copy(live, SAVVY), listed_copy(live, OTHER), now=NOW + timedelta(hours=1))
    assert cs.latest(live.env.conn, SAVVY).accepting is True


def test_r4_held_clips_do_not_count_toward_the_clip_buffer(w):
    use_settings(w.env, clip_buffer=2)
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    w.campaign(OTHER, OTHER_TITLE, 60.0)
    w.clip(SAVVY, "a", 90.0)
    w.clip(SAVVY, "b", 85.0)
    from autoclip import db

    camp = db.get_campaign(w.env.conn, OTHER)
    # control: while Savvy accepts, its two ready clips fill the buffer of both accounts
    w.put(SAVVY, True, 10)
    assert w.loop.clip_allowed(w.env.conn, w.env.cfg, camp, NOW) is False
    # held: the two clips are not postable, so they do not count and the other campaign may be clipped
    w.put(SAVVY, False, 5)
    assert w.loop.clip_allowed(w.env.conn, w.env.cfg, camp, NOW) is True


def test_r4_no_clip_or_fetch_job_is_started_for_a_held_campaign_and_reopening_frees_it(w):
    use_settings(w.env, top_n_campaigns=5)
    w.campaign("cr-held-fetch", "Podcast Held Fetch", 95.0)          # joined, no footage yet: would be fetched
    w.campaign("cr-held-clip", "Podcast Held Clip", 94.0)            # joined, footage waiting: would be clipped
    w.campaign("cr-fine", "Podcast Fine", 50.0)                      # accepting, footage waiting
    add_sources(w.env, "cr-held-clip", 1)
    add_sources(w.env, "cr-fine", 1)

    def worked() -> list[str]:
        return [c.id for _lane, _rank, c in w.loop.work_order(w.env.conn, w.env.cfg, NOW)]

    assert {"cr-held-fetch", "cr-held-clip", "cr-fine"} <= set(worked()), "setup: all three are workable"
    w.put("cr-held-fetch", False, 10)
    w.put("cr-held-clip", False, 10)
    w.put("cr-fine", True, 10)
    assert worked() == ["cr-fine"], worked()
    job = w.loop.pick_heavy_job(w.env.conn, w.env.cfg, NOW)
    assert job is not None and job_cid(job) == "cr-fine", job

    w.put("cr-held-fetch", True, 1)
    w.put("cr-held-clip", True, 1)
    assert {"cr-held-fetch", "cr-held-clip", "cr-fine"} <= set(worked()), "the hold ended at once"


# ================================================================================================================
# R5: reopen
# ================================================================================================================
def test_r5_an_accepting_reading_ends_the_hold_at_once(live):
    live.put(SAVVY, False, 30)
    assert str(live.plan()["ig1"]["clip"]) == live.other_clip
    live.put(SAVVY, True, 0)
    entry = live.plan()["ig1"]
    assert entry["action"] == "would_post" and str(entry["clip"]) == live.savvy_clip, entry


def test_r5_the_next_pass_after_a_reopen_posts_the_clip(live):
    live.page.paused(SAVVY)
    live.stage("ig1")
    assert live.posted_campaigns() == [OTHER]
    later = NOW + timedelta(hours=5)
    live.page.now = later
    live.page.accepting(SAVVY)
    live.env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (live.other_clip,))
    live.env.conn.commit()
    cs.record(live.env.conn, SAVVY, live.page(SimpleNamespace(id=SAVVY)))  # what the next scout refresh stores
    out = live.stage("ig2", now=later)
    assert out["action"] == "post" and live.posted_campaigns() == [OTHER, SAVVY], out


# ================================================================================================================
# R2: the scout refresh
# ================================================================================================================
class ListingSource:
    """A discover listing: returns copies of the campaigns it was given."""

    name = "contentrewards"

    def __init__(self, *campaigns) -> None:
        self.campaigns = list(campaigns)

    def fetch(self, ctx):
        return [dataclasses.replace(c) for c in self.campaigns]


def run_scout(w: World, *listed, now: datetime = NOW):
    from autoclip import scout

    client = SimpleNamespace(request_count=0, close=lambda: None, tripped=None)
    w.page.now = now
    return scout.run(w.env.conn, w.env.cfg, adapters=[ListingSource(*listed)], client=client, now=now)


def listed_copy(w: World, cid: str):
    from autoclip import db

    return db.get_campaign(w.env.conn, cid)


def test_r2_the_scout_rereads_every_joined_campaign_that_has_not_ended_even_when_unlisted(w):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)                                              # joined, still listed
    w.campaign(OTHER, OTHER_TITLE, 60.0)                                              # joined, gone from the listings
    w.campaign("cr-ended", "Podcast Ended", 70.0, ends_at=iso(NOW - timedelta(days=2)))  # joined, over
    w.campaign("cl-1", "Podcast Clipster Show", 70.0, source="clipster")             # joined, other source
    w.page.paused(SAVVY)
    w.page.accepting(OTHER)
    fresh = make_campaign(id="cr-new", url="https://www.contentrewards.example/c/cr-new", title="Podcast Brand New",
                          platforms=list(IG), cpm_by_platform={"instagram": 3.0}, score=70.0, ends_at=FAR_END)
    run_scout(w, listed_copy(w, SAVVY), fresh)

    assert SAVVY in w.page.calls and OTHER in w.page.calls, w.page.calls
    assert "cr-ended" not in w.page.calls, "a campaign that has ended is not read"
    assert "cl-1" not in w.page.calls, "Clipster has no public Content Rewards page"
    assert cs.latest(w.env.conn, SAVVY).accepting is False
    assert cs.latest(w.env.conn, OTHER).accepting is True and same_time(cs.latest(w.env.conn, OTHER).ts, NOW)
    assert cs.latest(w.env.conn, "cl-1") is None and cs.latest(w.env.conn, "cr-ended") is None
    assert w.campaign_status(SAVVY) == "joined" and w.campaign_status(OTHER) == "joined"


def test_r2_a_campaign_that_was_not_accepting_is_read_again_and_the_reopening_is_seen(live):
    live.page.paused(SAVVY)
    run_scout(live, listed_copy(live, SAVVY), listed_copy(live, OTHER), now=NOW)
    assert cs.latest(live.env.conn, SAVVY).accepting is False
    assert str(live.plan()["ig1"]["clip"]) == live.other_clip

    later = NOW + timedelta(hours=4)
    live.page.calls.clear()
    live.page.accepting(SAVVY)
    run_scout(live, listed_copy(live, SAVVY), listed_copy(live, OTHER), now=later)
    assert SAVVY in live.page.calls, "a held campaign is still re-read"
    assert cs.latest(live.env.conn, SAVVY).accepting is True and same_time(cs.latest(live.env.conn, SAVVY).ts, later)
    entry = live.loop.plan_posts(live.env.conn, live.env.cfg, later)[0]
    assert entry["action"] == "would_post" and str(entry["clip"]) == live.savvy_clip, entry


def test_r2_a_page_that_cannot_be_read_does_not_stop_the_scout_or_the_other_readings(live):
    live.put(SAVVY, True, 600)
    live.page.down(SAVVY)
    live.page.paused(OTHER)
    ranked = run_scout(live, listed_copy(live, SAVVY), listed_copy(live, OTHER))
    assert isinstance(ranked, list)
    assert cs.latest(live.env.conn, OTHER).accepting is False
    assert cs.latest(live.env.conn, SAVVY).accepting is True, "the old reading is not replaced by a failure"


@pytest.mark.parametrize("was_accepting", [True, False])
def test_ruling6_a_scout_read_error_keeps_the_previous_reading_unchanged_and_the_scout_continues(live, was_accepting):
    live.put(SAVVY, was_accepting, 600)
    before = cs.latest(live.env.conn, SAVVY)
    live.page.down(SAVVY, TimeoutError("read timed out"))
    live.page.paused(OTHER)
    run_scout(live, listed_copy(live, SAVVY), listed_copy(live, OTHER))
    after = cs.latest(live.env.conn, SAVVY)
    assert after.accepting == was_accepting and after.reason == before.reason and same_time(after.ts, before.ts)
    assert cs.latest(live.env.conn, OTHER).accepting is False, "the scout went on to the next campaign"
    assert len(warning_events(live.env, SAVVY)) == 0


def test_r2_the_scout_run_does_not_hold_or_release_anything_else(live):
    live.page.accepting(SAVVY)
    live.page.accepting(OTHER)
    run_scout(live, listed_copy(live, SAVVY), listed_copy(live, OTHER))
    assert live.clip_status(live.savvy_clip) == "ready" and live.clip_status(live.other_clip) == "ready"
    assert str(live.plan()["ig1"]["clip"]) == live.savvy_clip


# ================================================================================================================
# R7: one notice per pause
# ================================================================================================================
def test_r7_the_notice_is_sent_once_per_pause_and_again_only_after_a_reopen(live):
    listing = (listed_copy(live, SAVVY), listed_copy(live, OTHER))
    steps = [("paused", 1), ("paused", 1), ("accepting", 1), ("accepting", 1), ("paused", 2), ("paused", 2)]
    for i, (state, expected) in enumerate(steps):
        getattr(live.page, state)(SAVVY)
        run_scout(live, *listing, now=NOW + timedelta(hours=3 * i))
        assert len(notices(live.env)) == expected, f"step {i} ({state}): {needs_you_text(live.env.cfg)}"
        assert len(warning_events(live.env, SAVVY)) == expected


def test_r7_the_warning_carries_the_campaign_id_and_the_reason(live):
    live.page.paused(SAVVY, "Paused by the brand since Dec 15")
    run_scout(live, listed_copy(live, SAVVY), listed_copy(live, OTHER))
    (event,) = warning_events(live.env)
    assert event["campaign_id"] == SAVVY
    assert "paused by the brand" in str(event["reason"]).lower() and len(str(event["reason"])) <= 200


def test_r7_a_campaign_first_seen_not_accepting_counts_as_a_new_pause(live):
    live.page.paused(OTHER)
    run_scout(live, listed_copy(live, SAVVY), listed_copy(live, OTHER))
    assert [e["campaign_id"] for e in warning_events(live.env)] == [OTHER]


def test_r7_a_still_accepting_campaign_never_warns(live):
    for i in range(3):
        run_scout(live, listed_copy(live, SAVVY), listed_copy(live, OTHER), now=NOW + timedelta(hours=2 * i))
    assert warning_events(live.env) == [] and notices(live.env) == []


def test_r7_the_post_stage_and_the_scout_share_one_notice_for_the_same_pause(live):
    live.page.paused(SAVVY)
    live.stage("ig1")
    run_scout(live, listed_copy(live, SAVVY), listed_copy(live, OTHER), now=NOW + timedelta(hours=2))
    assert len(notices(live.env)) == 1 and len(warning_events(live.env, SAVVY)) == 1


# ================================================================================================================
# Clipster and the other sources stay as they are
# ================================================================================================================
@pytest.mark.parametrize("source", ["clipster", "vyro", "elev8or"])
def test_clipster_and_other_sources_are_never_read_and_never_held_by_a_reading(w, source):
    w.campaign("cl-1", "Podcast Moments Show", 90.0, source=source)
    w.clip("cl-1", "ep1", 90.0)
    before = w.plan()["ig1"]

    w.page.paused("cl-1")
    w.put("cl-1", False, 10, "Paused by the brand since Dec 15")
    after = w.plan()["ig1"]
    assert (after["action"], after["clip"], after["reason"]) == (before["action"], before["clip"], before["reason"])
    assert "campaign paused" not in after["reason"].lower()

    w.stage("ig1")
    assert w.page.calls == [], f"no public page read for a {source} campaign"
    assert warning_events(w.env) == [] and notices(w.env) == []


# ================================================================================================================
# read-only paths stay read-only
# ================================================================================================================
def test_dry_run_never_reads_a_page_and_never_writes_a_reading(live):
    live.put(SAVVY, True, 180)       # stale: a real pass would re-read it
    live.page.paused(SAVVY)          # and would find it paused
    before = live.snapshot()
    reading_before = cs.latest(live.env.conn, SAVVY)
    out = live.stage("ig1", dry=True)
    assert out["action"] == "would_post"
    assert live.page.calls == []
    after = cs.latest(live.env.conn, SAVVY)
    assert after.accepting == reading_before.accepting and same_time(after.ts, reading_before.ts)
    assert live.snapshot() == before, "a dry run changes nothing"
    assert live.spy.paths == []


def test_dry_run_with_no_reading_at_all_writes_none(live):
    live.page.paused(SAVVY)
    live.stage("ig1", dry=True)
    assert live.page.calls == []
    assert cs.latest(live.env.conn, SAVVY) is None and cs.latest(live.env.conn, OTHER) is None


def test_the_post_plan_never_reads_a_page_and_writes_no_reading_or_notice(live):
    live.put(SAVVY, True, 400)
    live.page.paused(SAVVY)
    before = live.snapshot()
    plan = live.loop.plan_posts(live.env.conn, live.env.cfg, NOW)
    assert [e["account"] for e in plan] == ["ig1", "ig2"]
    assert live.page.calls == []
    assert live.snapshot() == before
    assert warning_events(live.env) == [] and notices(live.env) == []


def test_the_plan_shows_held_clips_from_the_stored_reading_only(live):
    live.put(SAVVY, False, 400)       # old not accepting reading: shown held, page not asked
    live.page.accepting(SAVVY)        # the page would say accepting, but views never ask
    plan = live.plan()
    assert str(plan["ig1"]["clip"]) == live.other_clip and str(plan["ig2"]["clip"]) == live.other_clip
    assert live.page.calls == []


# ================================================================================================================
# R6 and R8: the submit step
# ================================================================================================================
SUBMIT_START = NOW + timedelta(hours=-3)
POST_URL = "https://www.instagram.com/reel/FRESH777/"


class SubmitWorld:
    def __init__(self, env, clock: FakeClock, pid: int) -> None:
        self.env, self.clock, self.pid = env, clock, pid

    def drive(self, last_minute: int, *, first_minute: int = 0, button: bool = False) -> dict[int, list[tuple]]:
        """One loop pass per minute from first_minute to last_minute, the submit button of the page as given."""
        seen: dict[int, list[tuple]] = {}
        for minute in range(first_minute, last_minute + 1):
            self.clock.set(SUBMIT_START + timedelta(minutes=minute))
            set_submit_button(button)
            run_loop_once(self.env)
            seen[minute] = self.env.rows("SELECT status, marketplace_ref FROM submissions WHERE post_id=?", (self.pid,))
        return seen


@pytest.fixture
def sw(env, public, monkeypatch, marketplace_page):
    neutralize_stages(monkeypatch)
    env.seed.campaign(make_campaign(id="cr-1"))
    env.seed.campaign(make_campaign(id="cr-2", title="Another campaign"))
    public.result = True
    clock = FakeClock(SUBMIT_START).install(monkeypatch)
    pid = env.seed.post("ig1", SUBMIT_START, key="k-paused", post_url=POST_URL, post_id="FRESH777",
                        verified_public=1, short_confirmed=1)
    return SubmitWorld(env, clock, pid)


def failure_counters(env) -> dict:
    kv = env.rows("SELECT key, value FROM kv WHERE key LIKE 'consec_fail:%' OR key LIKE 'cooldown:%' "
                  "OR key LIKE 'post_attempts:%' OR key LIKE 'fail:%' ORDER BY key")
    return {"kv": kv, "fix_signatures": env.rows("SELECT sig FROM fix_signatures"),
            "kinds": env.rows("SELECT kind FROM account_events ORDER BY ts, kind")}


@pytest.mark.parametrize("text", PAUSE_TEXTS)
def test_r6_a_disabled_submit_button_with_pause_text_closes_the_submission_in_one_try(sw, marketplace_page, text):
    from autoclip.submit import window as swin
    marketplace_page(text)
    before = failure_counters(sw.env)
    seen = sw.drive(0)
    assert seen[0] == [], f"LI3/LI4: closure inside 30m window writes no final row: {seen[0]}"  # LI3, LI4
    assert swin.intake_hold(sw.env.conn, sw.pid) is not None  # LI4
    reading = cs.latest(sw.env.conn, "cr-1")
    assert reading is not None and reading.accepting is False and text.split(" since")[0].lower()[:12] in reading.reason.lower()
    assert failure_counters(sw.env) == before, "LI4: not a failure for self-heal, lane mutes or account counters"  # LI4
    rows = sw.drive(31, first_minute=31)[31]
    assert len(rows) == 1 and str(rows[0][0]).lower() == "expired", f"LI5: expires after 30m: {rows}"  # LI5
    assert text.split(" since")[0].lower()[:12] in str(rows[0][1]).lower()  # LI5


def test_r6_the_paused_submission_is_not_retried_for_the_rest_of_the_window(sw, marketplace_page, browser):
    marketplace_page(PAUSED_LINE)
    sw.drive(31, first_minute=0)  # LI4, LI5: bounded retries inside 30m window, then expires at minute 31
    touched = len(browser.calls)
    seen = sw.drive(40, first_minute=32)
    assert len(browser.calls) == touched, "LI5: after expiry past 30m, browser is not opened again"  # LI5
    assert all(len(rows) == 1 and str(rows[0][0]).lower() == "expired" for rows in seen.values())  # LI5
    assert sw.env.rows("SELECT COUNT(*) FROM submissions WHERE post_id=?", (sw.pid,)) == [(1,)]  # LI5
    assert not any(str(r[0]).lower() in {"submitted", "approved", "paid"} for rows in seen.values() for r in rows)


def test_r6_the_pause_is_recorded_as_a_not_accepting_reading_with_one_warning_and_one_notice(sw, marketplace_page):
    marketplace_page(PAUSED_LINE)
    sw.drive(0)
    sw.drive(5, first_minute=1)
    assert cs.latest(sw.env.conn, "cr-1").accepting is False
    assert len(warning_events(sw.env, "cr-1")) == 1 and len(notices(sw.env)) == 1


def test_r6_the_spec_word_refunded_alone_is_recognised_as_a_pause_text(sw, marketplace_page):
    from autoclip.submit import window as swin
    marketplace_page("This campaign was refunded by the brand")
    rows = sw.drive(0)[0]
    assert rows == [], rows  # LI3, LI4: held inside 30m window without final row
    assert swin.intake_hold(sw.env.conn, sw.pid) is not None  # LI4
    assert cs.latest(sw.env.conn, "cr-1").accepting is False  # LI3
    expired = sw.drive(31, first_minute=31)[31]
    assert len(expired) == 1 and str(expired[0][0]).lower() == "expired", expired  # LI5
    assert "this campaign was refunded by the brand" in str(expired[0][1]).lower()  # LI5


@pytest.mark.parametrize("text", ["", "Loading", "Join this campaign to submit a clip"])
def test_r6_a_disabled_button_without_pause_text_stays_a_normal_failure(sw, marketplace_page, text):
    marketplace_page(text)
    seen = sw.drive(40)
    for minute in range(0, 30):
        assert not any(str(r[0]).lower() == "expired" for r in seen[minute]), \
            f"minute {minute}: a normal failure keeps retrying until the 30 minute window is over"
    assert [str(r[0]).lower() for r in seen[40]] == ["expired"], seen[40]
    latest = cs.latest(sw.env.conn, "cr-1")
    assert latest is None or latest.accepting is True, "no pause text, no not accepting reading"
    assert warning_events(sw.env) == [] and notices(sw.env) == []
    assert not mentions(sw.env, "campaign paused:")


def test_r6_the_30_minute_window_is_unchanged_a_post_found_after_it_expires_without_opening_the_page(sw, marketplace_page, browser):
    marketplace_page(PAUSED_LINE)
    sw.clock.set(SUBMIT_START + timedelta(minutes=45))
    set_submit_button(False)
    run_loop_once(sw.env)
    assert [str(r[0]).lower() for r in sw.env.rows("SELECT status FROM submissions WHERE post_id=?", (sw.pid,))] == ["expired"]
    assert not browser.touched, "the window is over: no page is opened, so nothing can be found paused"
    assert warning_events(sw.env) == [] and notices(sw.env) == []


def test_r8_only_visible_page_text_is_kept_never_the_whole_page(sw, marketplace_page):
    body = PAUSED_LINE + ". " + ("padding about the campaign rules " * 12) + "RESPONSEBODYTAILMARK-9f3a"
    marketplace_page(body)
    sw.drive(0)
    reading = cs.latest(sw.env.conn, "cr-1")
    assert reading is not None and len(reading.reason) <= 200
    assert "responsebodytailmark" not in world_text(sw.env), "text past the short reason must not be stored or logged"




def _require_seam(fn):
    """Every test of this module starts by checking that autoclip.campaignstatus exists, so a missing module is one
    clear failure per test ("campaignstatus missing") and never a fixture error."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        need()
        return fn(*args, **kwargs)
    return wrapper


for _name, _fn in list(globals().items()):
    if _name.startswith("test_") and callable(_fn):
        globals()[_name] = _require_seam(_fn)
