"""PT1, PT4, PT5 (rules "A due post goes out on time"). Written from the rules and public signatures only."""
from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta, timezone

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip.config import Account
from autoclip.post import pacing

UTC = timezone.utc
DAY = date(2026, 12, 20)


def naive(dt):
    return dt.astimezone(UTC).replace(tzinfo=None)


def window(hours: str, d: date):
    a, b = (time.fromisoformat(x) for x in hours.split("-"))
    start, end = datetime.combine(d, a), datetime.combine(d, b)
    return start, end if end > start else end + timedelta(days=1)


# ------------------------------------------------------------------------------------------------ PT1
@st.composite
def scenarios(draw):
    open_h = draw(st.integers(0, 23))
    length = draw(st.sampled_from([4, 7, 9, 12, 15, 18, 23]))  # hours; crosses midnight when open_h + length > 24
    hours = f"{open_h:02d}:00-{(open_h + length) % 24:02d}:{draw(st.sampled_from(['00', '30']))}"
    caps = {}
    if (low := draw(st.integers(0, 4))):
        caps["min_daily_cap"] = low
    if draw(st.booleans()):
        caps["daily_cap"] = draw(st.integers(1, 4))
    gap = draw(st.sampled_from([None, 180, 210, 300]))
    change = st.one_of(st.none(), st.none(), st.none(), st.tuples(st.just("min_daily_cap"), st.integers(0, 4)),
                       st.tuples(st.just("daily_cap"), st.sampled_from([None, 1, 2, 3, 4])))
    steps = draw(st.lists(st.tuples(st.integers(1, 200), st.sampled_from(["no", "no", "due", "hand"]), change),
                          min_size=2, max_size=25))
    s = dict(platform=draw(st.sampled_from(["instagram", "youtube", "tiktok"])), age=draw(st.integers(0, 40)),
             hours=hours, caps=caps, gap=gap, first=draw(st.integers(-60, length * 60)), steps=steps,
             draws=draw(st.integers(0, 10**6)))
    if draw(st.booleans()):  # a day that can grow: a small plan in a long window, the cap raised part way through
        length = draw(st.sampled_from([15, 18, 23]))
        raise_at = draw(st.integers(1, len(steps) - 1))
        steps[raise_at] = (steps[raise_at][0], steps[raise_at][1], ("raise", 4))
        s.update(age=draw(st.integers(10, 40)), hours=f"{open_h:02d}:00-{(open_h + length) % 24:02d}:30",
                 caps={"daily_cap": draw(st.sampled_from([2, 2, 3]))}, first=draw(st.integers(-60, 120)))
    return s


def test_pt1_property_no_planned_slot_moves_later(make_env):
    env = make_env()
    grown = {"with two or more slots owed": 0, "while the next slot was due": 0}

    @seed(20261230)
    @settings(max_examples=400, deadline=None, database=None, suppress_health_check=list(HealthCheck))
    @given(scenarios())
    def check(s):
        random.seed(s["draws"])
        for table in ("kv", "posts"):
            env.conn.execute(f"DELETE FROM {table}")
        env.conn.commit()
        caps = dict(s["caps"])
        acct = Account(id="a", platform=s["platform"], handle="h", profile_dir="p", niche="gaming",
                       created_at=DAY - timedelta(days=s["age"]), caps=caps, active_hours=s["hours"])
        if s["gap"]:
            caps["min_gap_minutes"] = s["gap"]
            if hasattr(acct, "min_gap_minutes"):
                acct.min_gap_minutes = s["gap"]
        env.cfg.accounts = [acct]
        gap = timedelta(minutes=pacing.account_gap_minutes(acct))
        assert gap >= timedelta(minutes=s["gap"] or 180)
        start, end = window(s["hours"], DAY)
        now = start + timedelta(minutes=s["first"])
        done, seen = [], []  # seen: (now, posts made, plan)
        most = 0  # the highest cap the day has had: the owner may lower it after slots were planned

        for step, post, change in s["steps"]:
            if change:  # the owner edits a setting while the day is running
                name, value = change
                if name == "raise":
                    name = "min_daily_cap"
                    caps.pop("daily_cap", None)
                if value:
                    caps[name] = value
                else:
                    caps.pop(name, None)
            plan = pacing.day_plan(env.conn, env.cfg, acct, DAY, now, list(done))
            k = len(done)
            cap = pacing.daily_cap(acct, DAY, env.conn, env.cfg)
            assert cap <= min(5, caps.get("daily_cap", 5))
            most = max(most, cap)
            if plan is None:  # no posting at all today: only right when there is no cap
                assert cap == 0, f"the plan of the day vanished at {now} with cap {cap}: {seen[-1:]}"
                now = now + timedelta(minutes=step)
                if now >= end:
                    break
                continue
            assert len(plan) <= max(most, k), f"cap {most} exceeded: {plan}"
            if seen and len(plan) > len(seen[-1][2]):
                before = seen[-1][2]
                grown["with two or more slots owed"] += len(before) - k >= 2
                grown["while the next slot was due"] += k < len(before) and before[k] <= now
            for x, y in zip(plan[k:], plan[k + 1:]):
                assert y - x >= gap, f"slots closer than {gap}: {plan} (made {done})"
            for t1, k1, p1 in seen:
                ctx = f"\n t1={t1} made={k1} {p1}\n t2={now} made={k} {plan}"
                if len(p1) > k:  # slots still owed
                    assert len(plan) >= len(p1), "the plan got shorter" + ctx
                for i in range(k, min(len(p1), len(plan))):
                    assert plan[i] <= p1[i], f"slot {i} moved later" + ctx
                if len(plan) == len(p1):
                    assert plan[k:] == p1[k:], "replaced by a plan that is not longer" + ctx
                if k1 == k and k < len(p1) and p1[k] <= t1:
                    assert plan[k] <= now, "a due slot stopped being due" + ctx
            seen.append((now, k, list(plan)))

            last = done[-1] if done else None
            spaced = last is None or now - last >= gap
            inside = start <= now < end
            due = inside and k < len(plan) and plan[k] <= now
            if spaced and inside and k < cap and (post == "hand" or (post == "due" and due)):
                done.append(now)
                env.seed.post("a", now.replace(tzinfo=UTC), platform=s["platform"])
            now = now + timedelta(minutes=step)
            if now >= end:
                break

    check()
    assert all(n >= 10 for n in grown.values()), f"the property no longer reaches growing plans: {grown}"


def fresh(env, trial, caps):
    random.seed(trial)
    env.conn.execute("DELETE FROM kv")
    env.conn.commit()
    env.cfg.accounts = [Account(id="a", platform="youtube", handle="h", profile_dir="p", niche="gaming",
                                created_at=DAY - timedelta(days=30), caps=caps, active_hours="00:00-23:59")]
    return env.cfg.accounts[0]


@pytest.mark.parametrize("due", [False, True], ids=["two slots owed", "next slot already due"])
def test_pt1_the_owner_raises_the_cap_on_a_plan_that_is_running(make_env, due):
    env = make_env()
    grew = 0
    for trial in range(60):
        acct = fresh(env, trial, {"daily_cap": 2})
        midnight = datetime.combine(DAY, time(0, 0))
        first = list(pacing.day_plan(env.conn, env.cfg, acct, DAY, midnight, []))
        assert len(first) == 2, first
        t1 = first[0] + timedelta(minutes=5) if due else midnight + timedelta(minutes=1)
        old = list(pacing.day_plan(env.conn, env.cfg, acct, DAY, t1, []))
        acct.caps.clear()
        acct.caps["min_daily_cap"] = 4
        for minutes in (5, 10, 90):
            t2 = t1 + timedelta(minutes=minutes)
            new = list(pacing.day_plan(env.conn, env.cfg, acct, DAY, t2, []))
            ctx = f"draw {trial}, due={due}\n t1={t1} {old}\n t2={t2} {new}"
            assert len(new) >= len(old), "the plan got shorter: " + ctx
            assert all(b <= a for a, b in zip(old, new)), "a slot moved later: " + ctx
            assert len(new) > len(old) or new == old, "replaced by a plan that is not longer: " + ctx
            assert len(new) <= 4 and all(y - x >= timedelta(hours=3) for x, y in zip(new, new[1:])), ctx
            if due:
                assert new[0] <= t2, "the due slot stopped being due: " + ctx
                assert pacing.plan_allows(env.conn, env.cfg, "a", t2.replace(tzinfo=UTC)), ctx
            grew += len(new) > len(old)
            old, t1 = new, t2
    assert grew, "no draw ever gained a slot: the situation this test is about was never reached"


FIELD = [  # (platform, window that ends late at night, first post of the evening as hh:mm)
    ("youtube", "08:00-23:00", "16:00"),
    ("instagram", "08:00-23:00", "15:10"),
    ("tiktok", "06:00-23:30", "17:00"),
    ("youtube", "10:00-01:00", "18:00"),
]


@pytest.mark.parametrize("platform, hours, first", FIELD)
def test_pt1_field_case_a_clip_becomes_due_after_the_first_evening_post(make_env, platform, hours, first):
    """2026-12-29: min cap 4, 3 h spacing, window ending late; asked every 5 minutes after the first post."""
    env = make_env()
    for trial in range(6):
        random.seed(1000 + trial)
        for table in ("kv", "posts"):
            env.conn.execute(f"DELETE FROM {table}")
        env.conn.commit()
        acct = Account(id="a", platform=platform, handle="h", profile_dir="p", niche="gaming",
                       created_at=DAY - timedelta(days=30), caps={"min_daily_cap": 4}, active_hours=hours)
        env.cfg.accounts = [acct]
        start, end = window(hours, DAY)
        now = datetime.combine(DAY, time.fromisoformat(first))
        done = [now]
        env.seed.post("a", now.replace(tzinfo=UTC), platform=platform)
        promised = None
        became_due = None
        while (now := now + timedelta(minutes=5)) < end:
            plan = pacing.day_plan(env.conn, env.cfg, acct, DAY, now, list(done))
            if promised is None and len(plan) > 1:
                promised = plan[1]
            elif promised is not None:
                assert plan[1] <= promised, f"trial {trial}: the next slot moved from {promised} to {plan[1]} at {now}"
            if len(plan) > 1 and plan[1] <= now and pacing.plan_allows(env.conn, env.cfg, "a", now.replace(tzinfo=UTC)):
                became_due = now
                break
        # 3 h after the first post there are still at least 3 h of window left in each case
        assert became_due is not None, f"trial {trial}: nothing became due after {done[0]} until {end}"


def test_pt1_a_short_plan_still_gains_slots_that_fit_and_moves_none_later(make_env):
    env = make_env()
    random.seed(7)
    acct = Account(id="a", platform="youtube", handle="h", profile_dir="p", niche="gaming",
                   created_at=DAY - timedelta(days=1), caps={}, active_hours="00:00-23:00")
    env.cfg.accounts = [acct]
    early = datetime.combine(DAY, time(0, 0))
    before = list(pacing.day_plan(env.conn, env.cfg, acct, DAY, early, []))
    assert len(before) == 1
    acct.caps["min_daily_cap"] = 3  # the owner asks for more while the day is running
    after = pacing.day_plan(env.conn, env.cfg, acct, DAY, early + timedelta(minutes=5), [])
    assert len(after) > len(before), f"a short plan that fits more was not extended: {before} -> {after}"
    assert len(after) <= 3 and after[0] <= before[0]
    assert all(y - x >= timedelta(hours=3) for x, y in zip(after, after[1:])), after
    assert pacing.day_plan(env.conn, env.cfg, acct, DAY, early + timedelta(minutes=10), []) == after


# ------------------------------------------------------------------------------------------------ PT4
# The real loop and the real post() run; only the lock waits are shortened and the site driver is faked.
START = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)


@pytest.fixture
def posting(make_env, monkeypatch, tmp_path):
    from autoclip import loop
    from autoclip.post import browser, instagram
    import autoclip.post as postmod
    from loopclock import FakeClock
    from loopkit import neutralize_stages, pick_campaign, seed_ready_clip

    env = make_env([{"id": "ig1", "platform": "instagram", "niche": "podcasts",
                     "created_at": "2026-11-01T00:00:00Z", "active_hours": "00:00-23:59"}])
    env.clock = FakeClock(START).install(monkeypatch)
    neutralize_stages(monkeypatch)
    pick_campaign(env, status="joined")
    video = tmp_path / "a.mp4"
    video.write_bytes(b"x" * 1000)
    seed_ready_clip(env, path=video)

    env.locks = {n: getattr(browser, n) for n in ("browser_locks", "profile_lock")}
    for name, key in (("browser_locks", "wait_seconds"), ("profile_lock", "timeout_s")):
        monkeypatch.setattr(browser, name, lambda *a, _f=env.locks[name], _k=key, **k: _f(*a, **{**k, _k: 0.02}))

    env.site = {"fails": False, "uploads": 0}

    def upload(*_a, mark_unknown, **_k):
        if env.site["fails"]:
            raise browser.StepError("Next button missing")
        mark_unknown()
        env.site["uploads"] += 1
        return browser.Outcome("https://www.instagram.com/reel/OK1/", "OK1", [])

    monkeypatch.setattr(instagram, "upload_reel", upload)
    monkeypatch.setattr(postmod, "public_check_detail", lambda *_a, **_k: (True, ""))

    def go(minutes):
        env.clock.set(START + timedelta(minutes=minutes))
        return loop.post_stage(env.conn, env.cfg, env.clock.now())

    env.go = go
    return env


def counts(env):
    """(failures in a row of the account, posting attempts of its clip, cooldowns and account events)."""
    kv = dict(env.conn.execute("SELECT key, value FROM kv").fetchall())
    tries = sum(int(v) for k, v in kv.items() if k.startswith("post_attempts:") and k.endswith(":ig1"))
    events = env.conn.execute("SELECT COUNT(*) FROM account_events").fetchone()[0]
    return int(kv.get("consec_fail:ig1", 0)), tries, kv.get("cooldown:ig1"), events


HOLDS = {
    "another session has the machine browser lock": lambda env: env.locks["browser_locks"](env.home, "other", wait_seconds=1),
    "another session has this account's lock": lambda env: env.locks["browser_locks"](env.home, "ig1", wait_seconds=1),
    "the Chrome profile is in use": lambda env: env.locks["profile_lock"](env.home, env.home / "profiles" / "ig1", timeout_s=1),
}


@pytest.mark.parametrize("earlier_failures", [0, 2])
@pytest.mark.parametrize("hold", HOLDS)
def test_pt4_a_busy_browser_counts_nothing_and_is_tried_again(posting, hold, earlier_failures):
    env = posting
    env.site["fails"] = True
    for i in range(earlier_failures):
        env.go(100 * i - 200)  # real failures earlier the same day
    env.site["fails"] = False
    before = counts(env)
    assert before[:2] == (earlier_failures, earlier_failures)

    with HOLDS[hold](env):
        for i in range(5):  # more busy passes than failures it takes to rest an account
            out = env.go(10 * i)
            assert out and "busy" in str(out[0].get("reason", "")).lower(), f"pass {i} never reached the lock: {out}"
            assert counts(env) == before, f"pass {i}: a busy browser was charged to the account: {out}"
    assert env.site["uploads"] == 0

    out = env.go(55)
    assert env.site["uploads"] == 1, f"not tried again once the browser was free: {out}"
    assert out[0]["status"] == "published", out


def test_pt4_a_real_failure_still_counts(posting):
    env = posting
    env.site["fails"] = True
    for i in range(2):
        out = env.go(100 * i)
        assert out[0]["status"] == "failed_safe", out
        assert counts(env)[:2] == (i + 1, i + 1), f"a real failure was not counted: {counts(env)}"


# ------------------------------------------------------------------------------------------------ PT5
@pytest.mark.parametrize("where", ["tick", "lane"])
def test_pt5_the_heartbeat_is_renewed_at_the_start_of_every_stage(make_env, monkeypatch, where):
    import contextlib

    from autoclip import db, loop
    from loopclock import FakeClock

    env = make_env()
    clock = FakeClock(datetime(2026, 12, 1, 12, 0, tzinfo=UTC)).install(monkeypatch)
    slow = timedelta(minutes=10)
    stale, seen = [], []

    def heartbeat():
        return datetime.fromisoformat(db.kv_get(env.conn, "heartbeat"))

    def work(cfg, stage, *_a, **_k):  # no stage does real work; time passes in the watcher below
        return True, []

    real_stage = loop._stage

    def stage(conn, cfg, st_, name, now, **kw):
        inner = real_stage(conn, cfg, st_, name, now, **kw)

        @contextlib.contextmanager
        def watched():
            with inner as value:
                seen.append(name)
                if heartbeat() != clock.now():
                    stale.append((name, str(clock.now() - heartbeat())))
                yield value
                clock.advance(slow)  # only the watched thread moves the clock: a worker thread cannot race it

        return watched()

    monkeypatch.setattr(loop, "call_stage", work)
    monkeypatch.setattr(loop, "_stage", stage)
    db.kv_set(env.conn, "heartbeat", clock.now().isoformat())
    clock.advance(timedelta(hours=1))
    state = loop.State()
    if where == "tick":
        loop.tick(env.conn, env.cfg, state, wait_heavy=True)
        expected = {"scout", "captions", "post", "submit", "janitor", "track", "fleet_health"}
    else:
        loop.PostLane(env.cfg, state).one_pass(env.conn)
        expected = {"post", "submit"}
    assert expected <= set(seen), f"stages that ran: {seen}"
    assert not stale, f"stages that started with an old heartbeat: {stale}"
