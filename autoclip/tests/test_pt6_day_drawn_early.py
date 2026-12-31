"""PT6: the day is planned before it opens (docs/INVARIANTS.md; builds on PT1, PT2 and AD11).

Written from the rule and the public contract. The real post lane makes the passes over a real database; only the
clock is moved (and, for the one test that posts, the site's upload and public check are fakes). "Stored plan" is
read through `day_plan` on a throw-away copy of the database: a stored plan is returned without writing anything.
"""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import appdata, loop
from autoclip.post import pacing
from loopclock import FakeClock

UTC = timezone.utc
DAY = date(2026, 12, 30)
LATEST_DAY_START = timedelta(minutes=45)  # a day's first post is offset 0 to 45 minutes after the window opens


def iso_day(d):
    return f"{d.isoformat()}T00:00:00Z"


def account(aid="yt1", platform="youtube", *, age=30, hours="09:00-23:00", sched_age=None, **over):
    a = {"id": aid, "platform": platform, "niche": "podcasts", "active_hours": hours}
    if age is not None:
        a["created_at"] = iso_day(DAY - timedelta(days=age))
    if sched_age is not None:
        a["schedule_start"] = (DAY - timedelta(days=sched_age)).isoformat()
    a.update(over)
    return a


class World:
    def __init__(self, env, monkeypatch, tz="UTC"):
        self.env, self.conn, self.cfg = env, env.conn, env.cfg
        self.cfg.settings["timezone"] = tz
        self.tz = ZoneInfo(tz)
        self.clock = FakeClock(datetime(2026, 12, 29, 12, 0, tzinfo=UTC)).install(monkeypatch)
        self.lane = loop.PostLane(self.cfg, loop.State())

    def utc(self, local):
        return local.replace(tzinfo=self.tz).astimezone(UTC)

    def local(self, utc):
        return utc.astimezone(self.tz).replace(tzinfo=None)

    def pass_at(self, local):
        self.clock.set(self.utc(local))
        return self.lane.one_pass(self.conn)

    def copy(self):
        mem = sqlite3.connect(":memory:")
        mem.row_factory = sqlite3.Row
        self.conn.backup(mem)
        return mem

    def stored_plan(self, aid, d, now_local):
        """The plan of (account, day) if the database holds one, else None."""
        mem = self.copy()
        count = "SELECT key, value FROM kv WHERE key LIKE 'pacing:plan:%' ORDER BY key"
        before = [tuple(r) for r in mem.execute(count)]
        plan = pacing.day_plan(mem, self.cfg, self.cfg.account(aid), d, now_local, [])
        after = [tuple(r) for r in mem.execute(count)]
        mem.close()
        return plan if before == after else None

    def shown(self, aid, local):
        """AD11 next_slot_at at `local`, as local naive time (None when nothing is shown)."""
        mem = self.copy()
        v = appdata.next_slot_at(mem, self.cfg, self.cfg.account(aid), self.utc(local))
        mem.close()
        if v is None:
            return None
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return self.local(t if t.tzinfo else t.replace(tzinfo=UTC))

    def pacing_rows(self):
        return [tuple(r) for r in self.conn.execute(
            "SELECT key, value FROM kv WHERE key LIKE 'pacing:plan:%' ORDER BY key")]

    def forget(self):
        self.conn.execute("DELETE FROM kv")
        self.conn.commit()


@pytest.fixture
def world(make_env, monkeypatch):
    def _make(accounts, tz="UTC"):
        return World(make_env(accounts), monkeypatch, tz)

    return _make


def assert_shown_is_the_plan(shown, plan, ws):
    """max(E, plan[0]): E, the day's earliest time, lies within 45 minutes after the window opens."""
    assert shown is not None, f"no time shown; the plan is {plan}"
    if plan[0] >= ws + LATEST_DAY_START:
        assert abs(shown - plan[0]) < timedelta(seconds=1), f"shown {shown}, the post goes out at {plan[0]}"
    else:
        assert plan[0] - timedelta(seconds=1) <= shown < ws + LATEST_DAY_START, f"shown {shown}, plan {plan}"


def at(d, hhmm):
    return datetime.combine(d, time.fromisoformat(hhmm))


# (window, schedule age or None, pass times before the opening, opening)
CASES = {
    "plain window": ("09:00-23:00", None, ["00:00", "00:05", "02:11", "08:59"], "09:00"),
    "with a schedule": ("09:00-23:00", 20, ["00:05", "02:11", "08:59"], "09:00"),
    # yesterday's window 04:00-01:00 closed at 01:00; today's opens at 04:00
    "overnight window": ("04:00-01:00", None, ["01:05", "02:11", "03:59"], "04:00"),
}


@pytest.mark.parametrize("case", CASES)
def test_pt6_the_time_shown_from_midnight_is_the_planned_one_and_stays(world, case):
    hours, sched, times, opens = CASES[case]
    w = world([account(hours=hours, sched_age=sched)])
    ws = at(DAY, opens)
    for trial in range(12):
        w.forget()
        first = at(DAY, times[0])
        w.pass_at(first)
        plan = w.stored_plan("yt1", DAY, first)
        assert plan, f"trial {trial}: no plan after the first pass of the day"
        assert all(s >= ws for s in plan), plan
        shown = w.shown("yt1", first)
        assert_shown_is_the_plan(shown, plan, ws)
        rows = w.pacing_rows()
        for hhmm in times[1:]:
            now = at(DAY, hhmm)
            w.pass_at(now)
            assert w.pacing_rows() == rows, f"the plan changed at {hhmm}"
            assert w.stored_plan("yt1", DAY, now) == plan
            assert w.shown("yt1", now) == shown, f"the shown time moved at {hhmm}"
        assert pacing.day_plan(w.conn, w.cfg, w.cfg.account("yt1"), DAY, at(DAY, times[-1]), []) == plan
        assert w.pacing_rows() == rows, "calling day_plan again changed the database"


def test_pt6_overnight_window_the_new_day_is_stored_while_yesterdays_is_still_open(world):
    w = world([account(hours="04:00-01:00")])
    w.pass_at(at(DAY, "00:30"))
    plan = w.stored_plan("yt1", DAY, at(DAY, "00:30"))
    assert plan and all(s >= at(DAY, "04:00") for s in plan), plan


def test_pt6_overnight_window_with_a_schedule_shows_the_planned_time_at_night(world):
    w = world([account(hours="04:00-01:00", sched_age=20)])
    for trial in range(12):
        w.forget()
        now = at(DAY, "02:11")
        w.pass_at(now)
        plan = w.stored_plan("yt1", DAY, now)
        assert plan, f"trial {trial}: 02:11 and no plan yet; shown now: {w.shown('yt1', now)}"
        assert_shown_is_the_plan(w.shown("yt1", now), plan, at(DAY, "04:00"))


def test_pt6_every_day_gets_its_plan_from_its_first_pass(world):
    w = world([account(hours="09:00-23:00"), account("ig1", "instagram", hours="12:00-20:00")])
    seen = []
    for n in range(4):
        d = DAY + timedelta(days=n)
        w.pass_at(at(d, "00:01"))
        for aid, opens in (("yt1", "09:00"), ("ig1", "12:00")):
            plan = w.stored_plan(aid, d, at(d, "00:01"))
            assert plan and all(s >= at(d, opens) for s in plan), (aid, d, plan)
            assert_shown_is_the_plan(w.shown(aid, at(d, "00:01")), plan, at(d, opens))
            seen.append(plan)
        assert w.stored_plan("yt1", d + timedelta(days=1), at(d, "00:01")) is None, "tomorrow was drawn already"
    assert len(seen) == 8


def test_pt6_the_local_day_of_the_pacing_zone_counts(world):
    w = world([account(hours="09:00-23:00")], tz="America/Los_Angeles")
    now = at(DAY, "00:05")  # 08:05 UTC
    w.pass_at(now)
    plan = w.stored_plan("yt1", DAY, now)
    assert plan and all(s >= at(DAY, "09:00") for s in plan), plan
    assert_shown_is_the_plan(w.shown("yt1", now), plan, at(DAY, "09:00"))


def test_pt6_only_accounts_that_may_post_that_day_get_a_plan(world):
    accounts = [
        account("yes-yt"),
        account("yes-new-yt", age=0),  # YouTube may post from day 0
        account("yes-sched", "instagram", sched_age=0),
        account("yes-ig", "instagram"),
        account("no-new-ig", "instagram", age=1),  # Instagram posts nothing on days 0 to 2
        account("no-cap", caps={"daily_cap": 0}),
        account("no-inactive", active=False),
        account("no-dates", age=None),
        account("no-sched-yet", sched_age=-1),  # the schedule starts tomorrow
        account("no-warmup", warmup_until=(DAY + timedelta(days=3)).isoformat()),
    ]
    w = world(accounts)
    now = at(DAY, "00:05")
    w.pass_at(now)
    held = {a["id"]: w.stored_plan(a["id"], DAY, now) for a in accounts}
    wrong = {aid: p for aid, p in held.items() if bool(p) != aid.startswith("yes")}
    assert not wrong, wrong
    keys = [k for k, _v in w.pacing_rows()]
    assert not [k for k in keys if ":no-" in k], keys


def test_pt6_a_paused_bot_plans_nothing_and_plans_after_the_pause(world):
    w = world([account()])
    pause = w.env.touch_pause()
    for hhmm in ("00:05", "02:11"):
        w.pass_at(at(DAY, hhmm))
        assert w.pacing_rows() == []
    pause.unlink()
    w.pass_at(at(DAY, "03:00"))
    assert w.stored_plan("yt1", DAY, at(DAY, "03:00"))


def test_pt6_the_post_goes_out_at_the_time_shown_since_midnight(make_env, monkeypatch, tmp_path):
    import autoclip.post as postmod
    from autoclip.post import browser, instagram
    from conftest import make_campaign
    from loopkit import pick_campaign, seed_ready_clip

    env = make_env([account("ig1", "instagram", hours="06:00-23:00")])
    w = World(env, monkeypatch)
    pick_campaign(env, make_campaign(ends_at="2027-02-01T00:00:00+00:00", fetched_at=iso_day(DAY)), status="joined")
    video = tmp_path / "a.mp4"
    video.write_bytes(b"x" * 1000)
    seed_ready_clip(env, path=video)
    uploads = []

    def upload(*_a, mark_unknown, **_k):
        mark_unknown()
        uploads.append(w.local(w.clock.now()))
        return browser.Outcome("https://www.instagram.com/reel/OK1/", "OK1", [])

    monkeypatch.setattr(instagram, "upload_reel", upload)
    monkeypatch.setattr(postmod, "public_check_detail", lambda *_a, **_k: (True, ""))

    now = at(DAY, "00:05")
    w.pass_at(now)
    shown = w.shown("ig1", now)
    assert shown is not None and shown >= at(DAY, "06:00"), shown
    step = timedelta(minutes=5)
    while not uploads and now < at(DAY, "23:00"):
        now += step
        if now < shown:
            assert w.shown("ig1", now) == shown, f"the shown time moved at {now}"
        w.pass_at(now)
    assert uploads, f"nothing was posted; shown was {shown}"
    assert shown <= uploads[0] < shown + step, f"shown {shown}, posted {uploads[0]}"


# ------------------------------------------------------------------------------------------ property
@st.composite
def cases(draw):
    platform = draw(st.sampled_from(["youtube", "instagram", "tiktok"]))
    sched = draw(st.sampled_from([None, None, -1, 0, 4, 30]))
    age = draw(st.sampled_from([0, 2, 3, 8, 40]))
    open_h = draw(st.integers(1, 14))
    length = draw(st.sampled_from([4, 9, 15, 21]))
    if sched is not None:
        length = min(length, 23 - open_h)  # a scheduled overnight window has its own test above
    end_h = (open_h + length) % 24
    if end_h > open_h:
        closed_until = 0  # yesterday's window ended before midnight
    else:
        closed_until = end_h * 60 + 1
    if closed_until >= open_h * 60:
        closed_until = 0
    minute = draw(st.integers(closed_until, open_h * 60 - 1))
    return dict(platform=platform, sched=sched, age=age, hours=f"{open_h:02d}:00-{end_h:02d}:00", minute=minute,
                open_h=open_h, cap=draw(st.sampled_from([None, None, 0, 1, 4])), active=draw(st.sampled_from([True, True, False])),
                tz=draw(st.sampled_from(["UTC", "America/Los_Angeles", "Asia/Kolkata"])))


def may_post(c):
    """Worked out from the ramps: no cap for a cap of 0, before a schedule starts, or in a new account's first days."""
    if not c["active"] or c["cap"] == 0:
        return False
    if c["sched"] is not None:
        return c["sched"] >= 0
    return c["platform"] == "youtube" or c["age"] >= 3


def test_pt6_property_a_pass_before_the_opening_leaves_the_plan_that_is_shown(make_env, monkeypatch):
    import json

    env = make_env([account()])
    w = World(env, monkeypatch)
    seen = {True: 0, False: 0}

    @seed(20261230)
    @settings(max_examples=150, deadline=None, database=None, derandomize=True,
              suppress_health_check=list(HealthCheck))
    @given(cases())
    def check(c):
        row = account("a", c["platform"], age=c["age"], hours=c["hours"], sched_age=c["sched"], active=c["active"])
        if c["cap"] is not None:
            row["caps"] = {"daily_cap": c["cap"]}
        (env.home / "accounts.yaml").write_text(json.dumps({"accounts": [row]}))
        from autoclip import config

        w.cfg = config.load()
        w.cfg.settings["timezone"] = c["tz"]
        w.tz = ZoneInfo(c["tz"])
        w.lane = loop.PostLane(w.cfg, loop.State())
        assert [a.id for a in w.cfg.accounts] == ["a"]
        w.forget()
        now = datetime.combine(DAY, time(0, 0)) + timedelta(minutes=c["minute"])
        ws = datetime.combine(DAY, time(c["open_h"], 0))
        w.pass_at(now)
        plan = w.stored_plan("a", DAY, now)
        expected = may_post(c)
        seen[expected] += 1
        if not expected:
            assert plan is None and w.pacing_rows() == [], (c, plan, w.pacing_rows())
            return
        assert plan, (c, "no stored plan")
        assert 1 <= len(plan) <= 5 and (c["cap"] is None or len(plan) <= c["cap"]), (c, plan)
        assert all(s >= ws for s in plan), (c, plan)
        assert all(b - a >= timedelta(hours=3) for a, b in zip(plan, plan[1:])), (c, plan)
        shown = w.shown("a", now)
        assert_shown_is_the_plan(shown, plan, ws)
        rows = w.pacing_rows()
        later = now + (ws - now) / 2
        w.pass_at(later)
        assert w.pacing_rows() == rows and w.stored_plan("a", DAY, later) == plan, (c, "the plan changed")
        assert w.shown("a", later) == shown, (c, "the shown time moved")

    check()
    assert min(seen.values()) >= 20, seen


# ------------------------------------------------------------- "for every active account": mixed, any order, one pass
KINDS = ["created", "schedule", "both", "neither", "inactive", "no cap", "young instagram", "not posting"]
WINDOWS = ["09:00-23:00", "12:00-20:00", "06:00-10:00", "04:00-01:00", "20:00-04:00", "00:00-23:00", "01:00-23:00"]


def kind_account(aid, kind, platform, hours):
    if kind == "created":
        return account(aid, platform, hours=hours)
    if kind == "schedule":
        return account(aid, platform, age=None, sched_age=12, hours=hours)
    if kind == "both":
        return account(aid, platform, sched_age=0, hours=hours)
    if kind == "neither":
        return account(aid, platform, age=None, hours=hours)
    if kind == "inactive":
        return account(aid, platform, hours=hours, active=False)
    if kind == "no cap":
        return account(aid, platform, hours=hours, caps={"daily_cap": 0})
    if kind == "young instagram":
        return account(aid, "instagram", age=1, hours=hours)
    return account(aid, platform, hours=hours, posting=False)


def expectation(kind, hours, minute):
    """True: a plan. False: none. None: the rule does not speak (the window is open or over, or posting is off)."""
    start, end = (int(part[:2]) * 60 for part in hours.split("-"))
    scheduled_overnight = kind in ("schedule", "both") and end < start
    if kind == "not posting":
        return None
    if kind in ("neither", "inactive", "no cap", "young instagram"):
        return False
    if minute >= start or (scheduled_overnight and minute < end):
        return None
    return True


def test_pt6_property_one_pass_serves_every_account_of_a_mixed_set(make_env, monkeypatch):
    import json

    from autoclip import config

    env = make_env([account()])
    w = World(env, monkeypatch)
    seen = {True: 0, False: 0}

    @seed(20261230)
    @settings(max_examples=120, deadline=None, database=None, derandomize=True,
              suppress_health_check=list(HealthCheck))
    @given(st.lists(st.tuples(st.sampled_from(KINDS), st.sampled_from(["youtube", "instagram", "tiktok"]),
                              st.sampled_from(WINDOWS)), min_size=2, max_size=7),
           st.sampled_from([0, 1, 59, 61, 200, 239, 241, 359, 500]))
    def check(specs, minute):
        rows = [kind_account(f"a{i}", *spec) for i, spec in enumerate(specs)]
        (env.home / "accounts.yaml").write_text(json.dumps({"accounts": rows}))
        w.cfg = config.load()
        w.cfg.settings["timezone"] = "UTC"
        w.lane = loop.PostLane(w.cfg, loop.State())
        w.forget()
        now = datetime.combine(DAY, time(0, 0)) + timedelta(minutes=minute)
        w.pass_at(now)
        for i, (kind, _platform, hours) in enumerate(specs):
            expected = expectation(kind, hours, minute)
            if expected is None:
                continue
            seen[expected] += 1
            plan = w.stored_plan(f"a{i}", DAY, now)
            if expected:
                assert plan, (f"a{i}", specs, minute)
                start, end = (int(part[:2]) for part in hours.split("-"))
                opens = 0 if kind in ("schedule", "both") and end < start else start  # split at midnight: two windows
                assert all(s >= datetime.combine(DAY, time(opens)) for s in plan), (specs, plan)
            else:
                assert not plan, (f"a{i}", specs, minute, plan)
                assert not [k for k, _v in w.pacing_rows() if f":a{i}:" in k], (specs, w.pacing_rows())

    check()
    assert min(seen.values()) >= 100, seen


@pytest.mark.parametrize("first", ["inactive", "neither", "no cap", "young instagram", "not posting", "open window"])
def test_pt6_an_account_that_gets_nothing_does_not_stop_the_ones_after_it(world, first):
    head = (account("first", hours="00:00-23:00") if first == "open window"
            else kind_account("first", first, "youtube", "09:00-23:00"))
    w = world([head, account("ig1", "instagram", hours="12:00-20:00"),
               account("sched", "tiktok", age=None, sched_age=5)])
    now = at(DAY, "00:05")
    w.pass_at(now)
    for aid in ("ig1", "sched"):
        assert w.stored_plan(aid, DAY, now), (first, aid)
