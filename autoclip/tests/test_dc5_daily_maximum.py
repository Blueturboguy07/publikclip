"""DC5, the daily maximum (owner, 2026-12-30). Written from the rule and the public pacing functions.

1. No account ever has more than 5 posts planned or allowed in one day, whatever its settings say.
2. An account reaches 5 only when its own min_daily_cap is 5 (and its daily_cap does not lower it). Without
   min_daily_cap the age based limits are unchanged.
3. allowed = min(5, max(age based limit, min_daily_cap)), then min with daily_cap when it is set.
4. At least 3 hours between two posts on one account and 15 minutes between any two on the machine. With 5 in a day
   the planned slots keep the 3 hours and stay inside the account's active hours.
"""
from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta, timezone

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip.config import Account
from autoclip.post import pacing

UTC = timezone.utc
DAY = date(2026, 12, 30)
SEED = 20261230
HYP = dict(deadline=None, database=None, suppress_health_check=list(HealthCheck))
THREE_HOURS = timedelta(hours=3)
FIFTEEN = timedelta(minutes=15)
ALL_DAY = "00:00-23:59"
PLATFORMS = ["youtube", "instagram", "tiktok"]
DRAWS = random.Random(SEED)  # stands in for the system's randomness, so every run draws the same plans


@pytest.fixture(autouse=True)
def fixed_draws(monkeypatch):
    DRAWS.seed(SEED)
    monkeypatch.setattr(random, "SystemRandom", lambda *a: DRAWS)


def age_limit(platform: str, age: int, posted_days: int) -> int:
    """The age based limits, written out by hand. Instagram and TikTok are only asked from day 3 on."""
    if platform == "youtube":
        return 1 if age <= 2 else 2 if age <= 6 else 3
    if platform == "instagram":
        return 1 if posted_days < 4 else 2
    return 2 if age <= 7 else 3


def make(env, *, platform="youtube", age=30, hours=ALL_DAY, caps=None, **extra):
    for table in ("kv", "posts"):
        env.conn.execute(f"DELETE FROM {table}")
    env.conn.commit()
    acct = Account(id="a", platform=platform, handle="h", profile_dir="p", niche="gaming",
                   created_at=DAY - timedelta(days=age), caps=dict(caps or {}), active_hours=hours, **extra)
    env.cfg.accounts = [acct]
    return acct


def history(env, acct, days: int):
    """One post on each of the `days` days before the day before DAY (Instagram counts its posting days)."""
    days = min(days, max(0, (DAY - acct.created_at).days - 1))  # never before the account existed
    for i in range(days):
        at = datetime.combine(DAY - timedelta(days=i + 2), time(12), tzinfo=UTC)
        env.seed.post(acct.id, at, platform=acct.platform)


def midnight() -> datetime:
    return datetime.combine(DAY, time(0))


def post(env, acct, at: datetime):
    env.seed.post(acct.id, at.replace(tzinfo=UTC), platform=acct.platform)


def window(hours: str):
    a, b = (time.fromisoformat(x) for x in hours.split("-"))
    start, end = datetime.combine(DAY, a), datetime.combine(DAY, b)
    return start, end if end > start else end + timedelta(days=1)


def assert_spaced_and_inside(slots, hours):
    start, end = window(hours)
    for x, y in zip(slots, slots[1:]):
        assert y - x >= THREE_HOURS, f"less than 3 hours apart: {slots}"
    for x in slots:
        assert start <= x <= end, f"slot {x} outside the active hours {hours}: {slots}"


# whatever an owner could write into the caps of an account
any_number = st.one_of(st.none(), st.integers(0, 8), st.sampled_from([12, 99, 10**6, "5", "9"]))


@st.composite
def any_settings(draw):
    caps = {}
    for name in ("min_daily_cap", "daily_cap", "per_day", "max_per_day", "max_daily_cap", "hard_max"):
        if (v := draw(any_number)) is not None:
            caps[name] = v
    if draw(st.booleans()):
        caps["min_gap_minutes"] = draw(st.sampled_from([0, 1, 30, 180, 240]))
    extra = {}
    if draw(st.booleans()):
        extra = dict(schedule_start=DAY - timedelta(days=draw(st.integers(0, 40))),
                     paid_per_day=draw(st.sampled_from([1, 2])))
    return dict(platform=draw(st.sampled_from(PLATFORMS)), age=draw(st.integers(0, 400)), caps=caps,
                posted=draw(st.integers(0, 6)), extra=extra, draws=draw(st.integers(0, 10**6)))


# ------------------------------------------------------------------------------------------------ 1: never above 5
def test_dc5_1_nine_asked_for_gives_five(make_env):
    env = make_env()
    acct = make(env, caps={"min_daily_cap": 9, "daily_cap": 9})
    assert pacing.daily_cap(acct, DAY, env.conn, env.cfg) == 5
    for draw in range(20):
        DRAWS.seed(draw)
        env.conn.execute("DELETE FROM kv")
        assert len(pacing.day_plan(env.conn, env.cfg, acct, DAY, midnight(), [])) == 5


@pytest.mark.parametrize("platform", PLATFORMS)
def test_dc5_1_no_sixth_post_in_a_day(make_env, platform):
    env = make_env()
    acct = make(env, platform=platform, caps={"min_daily_cap": 9, "daily_cap": 9})
    history(env, acct, 6)
    for hour in (0, 3, 6, 9, 12):
        post(env, acct, datetime.combine(DAY, time(hour, 30)))
    now = datetime.combine(DAY, time(18), tzinfo=UTC)
    assert not pacing.plan_allows(env.conn, env.cfg, "a", now)
    slot = pacing.next_slot(env.conn, env.cfg, "a", now)
    assert slot is None or slot.date() > DAY, f"a sixth post allowed at {slot}"
    hand = pacing.next_slot(env.conn, env.cfg, "a", now, by_hand=True)
    assert hand is None or hand.date() > DAY, f"a sixth post allowed by hand at {hand}"


def test_dc5_1_property_no_settings_plan_or_allow_more_than_five(make_env):
    env = make_env()

    @seed(SEED)
    @settings(max_examples=400, **HYP)
    @given(any_settings())
    def check(s):
        DRAWS.seed(s["draws"])
        acct = make(env, platform=s["platform"], age=s["age"], caps=s["caps"], **s["extra"])
        history(env, acct, s["posted"])
        cap = pacing.daily_cap(acct, DAY, env.conn, env.cfg)
        assert 0 <= cap <= 5
        assert 0 <= pacing.daily_cap(acct, DAY) <= 5
        plan = pacing.day_plan(env.conn, env.cfg, acct, DAY, midnight(), [])
        assert plan is None or len(plan) <= 5
        for hour in (0, 3, 6, 9, 12):
            post(env, acct, datetime.combine(DAY, time(hour, 30)))
        now = datetime.combine(DAY, time(18), tzinfo=UTC)
        # plan_allows has no say without a cap, so a post is allowed only when next_slot gives a time on this day
        slot = pacing.next_slot(env.conn, env.cfg, "a", now)
        assert slot is None or slot.date() > DAY

    check()


# ------------------------------------------------------------------------------- 2: five needs min_daily_cap 5
@pytest.mark.parametrize("platform, age, limit", [
    ("youtube", 0, 1), ("youtube", 4, 2), ("youtube", 7, 3), ("youtube", 300, 3),
    ("instagram", 300, 2), ("tiktok", 5, 2), ("tiktok", 300, 3),
])
def test_dc5_2_without_min_daily_cap_the_age_limits_are_unchanged(make_env, platform, age, limit):
    env = make_env()
    for caps in ({}, {"daily_cap": 5}, {"daily_cap": 99, "per_day": 99, "max_per_day": 99}):
        acct = make(env, platform=platform, age=age, caps=caps)
        history(env, acct, 6)
        assert pacing.daily_cap(acct, DAY, env.conn, env.cfg) == limit, caps
        for draw in range(10):
            DRAWS.seed(draw)
            env.conn.execute("DELETE FROM kv")
            assert len(pacing.day_plan(env.conn, env.cfg, acct, DAY, midnight(), [])) <= limit, caps


@pytest.mark.parametrize("low", [1, 2, 3, 4])
def test_dc5_2_a_min_daily_cap_below_five_never_gives_five(make_env, low):
    env = make_env()
    acct = make(env, caps={"min_daily_cap": low, "daily_cap": 99})
    assert pacing.daily_cap(acct, DAY, env.conn, env.cfg) == max(3, low)


def test_dc5_2_property_five_only_with_min_daily_cap_five(make_env):
    env = make_env()
    fives = [0]

    @seed(SEED + 1)
    @settings(max_examples=600, **HYP)
    @given(any_settings())
    def check(s):
        DRAWS.seed(s["draws"])
        acct = make(env, platform=s["platform"], age=s["age"], caps=s["caps"], **s["extra"])
        history(env, acct, s["posted"])
        low = int(s["caps"].get("min_daily_cap") or 0)
        upper = int(s["caps"]["daily_cap"]) if "daily_cap" in s["caps"] else 5
        cap = pacing.daily_cap(acct, DAY, env.conn, env.cfg)
        plan = pacing.day_plan(env.conn, env.cfg, acct, DAY, midnight(), [])
        if cap >= 5 or (plan is not None and len(plan) >= 5):
            fives[0] += 1
            assert low >= 5 and upper >= 5, f"five without min_daily_cap 5: {s}"
        elif low < 4:
            assert cap <= 3

    check()
    assert fives[0] >= 5, f"the property never reached five: {fives}"


# ------------------------------------------------------------------------------------------------ 3: the formula
@pytest.mark.parametrize("platform", PLATFORMS)
def test_dc5_3_min_daily_cap_five_reaches_five(make_env, platform):
    env = make_env()
    acct = make(env, platform=platform, caps={"min_daily_cap": 5})
    history(env, acct, 6)
    assert pacing.daily_cap(acct, DAY, env.conn, env.cfg) == 5
    assert len(pacing.day_plan(env.conn, env.cfg, acct, DAY, midnight(), [])) == 5


@pytest.mark.parametrize("daily, allowed", [(None, 5), (99, 5), (5, 5), (4, 4), (2, 2), (1, 1), (0, 0)])
def test_dc5_3_daily_cap_still_lowers(make_env, daily, allowed):
    env = make_env()
    acct = make(env, caps={"min_daily_cap": 5} | ({} if daily is None else {"daily_cap": daily}))
    assert pacing.daily_cap(acct, DAY, env.conn, env.cfg) == allowed
    plan = pacing.day_plan(env.conn, env.cfg, acct, DAY, midnight(), [])
    assert len(plan or []) == allowed


@pytest.mark.parametrize("platform", PLATFORMS)
def test_dc5_3_property_allowed_is_the_formula(make_env, platform):
    env = make_env()

    @seed(SEED + 2)
    @settings(max_examples=300, **HYP)
    @given(age=st.integers(0 if platform == "youtube" else 3, 90), posted=st.integers(0, 7),
           low=st.one_of(st.none(), st.integers(0, 9)), daily=st.one_of(st.none(), st.integers(0, 9)))
    def check(age, posted, low, daily):
        caps = {k: v for k, v in (("min_daily_cap", low), ("daily_cap", daily)) if v is not None}
        acct = make(env, platform=platform, age=age, caps=caps)
        history(env, acct, posted)
        posted_days = min(posted, max(0, age - 1))
        allowed = min(5, max(age_limit(platform, age, posted_days), low or 0))
        if daily is not None:
            allowed = min(allowed, daily)
        assert pacing.daily_cap(acct, DAY, env.conn, env.cfg) == allowed, (age, posted, caps)
        plan = pacing.day_plan(env.conn, env.cfg, acct, DAY, midnight(), [])
        assert len(plan or []) <= allowed

    check()


# ------------------------------------------------------------------------------------------------ 4: spacing
@pytest.mark.parametrize("hours", ["08:00-23:00", "10:00-01:00", "00:00-23:59"])
def test_dc5_4_five_slots_three_hours_apart_inside_the_hours(make_env, hours):
    env = make_env()
    acct = make(env, hours=hours, caps={"min_daily_cap": 5})
    for draw in range(100):
        DRAWS.seed(draw)
        env.conn.execute("DELETE FROM kv")
        plan = pacing.day_plan(env.conn, env.cfg, acct, DAY, window(hours)[0], [])
        assert len(plan) == 5, plan
        assert_spaced_and_inside(plan, hours)


@pytest.mark.parametrize("hours", ["08:00-23:00", "09:00-17:00", "18:00-23:00"])
def test_dc5_4_a_late_start_keeps_the_slots_inside_the_hours(make_env, hours):
    env = make_env()
    acct = make(env, hours=hours, caps={"min_daily_cap": 5})
    start, end = window(hours)
    for minutes in (90, 240, 600):
        now = min(start + timedelta(minutes=minutes), end - timedelta(minutes=75))
        DRAWS.seed(minutes)
        env.conn.execute("DELETE FROM kv")
        assert_spaced_and_inside(pacing.day_plan(env.conn, env.cfg, acct, DAY, now, []), hours)


@st.composite
def days(draw):
    open_h = draw(st.integers(0, 23))
    length = draw(st.sampled_from([4, 7, 9, 12, 14, 15, 18, 23]))
    hours = f"{open_h:02d}:00-{(open_h + length) % 24:02d}:00"
    return dict(platform=draw(st.sampled_from(PLATFORMS)), hours=hours, length=length,
                first=draw(st.integers(0, length * 60 - 61)), draws=draw(st.integers(0, 10**6)),
                gap=draw(st.sampled_from([None, 0, 30, 180])),
                steps=draw(st.lists(st.tuples(st.integers(1, 200), st.booleans()), min_size=2, max_size=30)))


def run_a_day(env, s, look):
    """Lives through one day with min_daily_cap 5, posting as the bot would. `look(done, owed)` sees every reading."""
    DRAWS.seed(s["draws"])
    caps = {"min_daily_cap": 5} | ({} if s["gap"] is None else {"min_gap_minutes": s["gap"]})
    acct = make(env, platform=s["platform"], hours=s["hours"], caps=caps)
    history(env, acct, 6)
    start, end = window(s["hours"])
    now = start + timedelta(minutes=s["first"])
    done: list[datetime] = []
    for step, try_post in s["steps"]:
        plan = pacing.day_plan(env.conn, env.cfg, acct, DAY, now, list(done))
        assert len(plan) <= 5, plan
        look(done, plan[len(done):])
        if try_post and pacing.plan_allows(env.conn, env.cfg, "a", now.replace(tzinfo=UTC)):
            slot = pacing.next_slot(env.conn, env.cfg, "a", now.replace(tzinfo=UTC))
            if slot is not None and slot <= now.replace(tzinfo=UTC):
                assert not done or now - done[-1] >= THREE_HOURS, (done, now)
                post(env, acct, now)
                done.append(now)
                assert len(done) <= 5
        now = now + timedelta(minutes=step)
        if now >= end:
            break


def test_dc5_4_property_posts_and_planned_slots_keep_three_hours(make_env):
    env = make_env()

    @seed(SEED + 3)
    @settings(max_examples=400, **HYP)
    @given(days())
    def check(s):
        def look(done, owed):
            for x, y in zip(owed, owed[1:]):
                assert y - x >= THREE_HOURS, f"planned less than 3 hours apart: {owed}"

        run_a_day(env, s, look)

    check()


def test_dc5_4_property_planned_slots_stay_inside_the_active_hours(make_env):
    env = make_env()

    @seed(SEED + 5)
    @settings(max_examples=400, **HYP)
    @given(days())
    def check(s):
        start, end = window(s["hours"])

        def look(done, owed):
            for x in owed:
                assert start <= x <= end, f"slot {x} outside the active hours {s['hours']}: {done} then {owed}"

        run_a_day(env, s, look)

    check()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_dc5_4_fifteen_minutes_between_any_two_accounts(make_env, platform):
    env = make_env()
    make(env, platform=platform, caps={"min_daily_cap": 5})
    last = datetime.combine(DAY, time(12), tzinfo=UTC)
    env.seed.post("other", last, platform="youtube")
    slot = pacing.next_slot(env.conn, env.cfg, "a", last + timedelta(minutes=1))
    assert slot is not None and slot - last >= FIFTEEN, slot


@seed(SEED + 4)
@settings(max_examples=300, **HYP)
@given(own=st.one_of(st.none(), st.integers(0, 600)), other=st.integers(0, 600), ask=st.integers(0, 599),
       platform=st.sampled_from(PLATFORMS))
def _spacing_example(env, own, other, ask, platform):
    acct = make(env, platform=platform, caps={"min_daily_cap": 5, "min_gap_minutes": 0})
    base = datetime.combine(DAY, time(6))
    theirs = base + timedelta(minutes=other)
    env.seed.post("other", theirs.replace(tzinfo=UTC), platform="youtube")
    mine = None
    if own is not None:
        mine = base + timedelta(minutes=own)
        post(env, acct, mine)
    now = max(x for x in (theirs, mine) if x is not None) + timedelta(minutes=ask)
    slot = pacing.next_slot(env.conn, env.cfg, "a", now.replace(tzinfo=UTC))
    if slot is None:
        return
    assert slot - theirs.replace(tzinfo=UTC) >= FIFTEEN
    if mine is not None:
        assert slot - mine.replace(tzinfo=UTC) >= THREE_HOURS


def test_dc5_4_property_next_slot_keeps_both_spacings(make_env):
    env = make_env()
    _spacing_example(env)
