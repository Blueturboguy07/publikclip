"""Instagram pacing ramp: 1 post/day for the first 4 posting days, then 2/day (ROUND-SPEC.md).

Written against ROUND-SPEC.md and the public contract (autoclip.post.pacing, autoclip.config,
autoclip.db, account_events, posts, kv pacing:plan:*). Nothing here reads autoclip/src.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from autoclip import config, db
from autoclip.post import pacing
from conftest import Env, Seeder
from loopclock import FakeClock

UTC = timezone.utc
JITTER = timedelta(minutes=45)

NON_COUNTED_STATUSES = ("failed_safe", "failed", "blocked", "posting", "pending", "pending_verify")
COUNTED_STATUSES = ("published", "unknown", "lost")


def dt_utc(year: int, month: int, day: int, hour: int = 10, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def build_env(
    tmp_path: Path,
    monkeypatch,
    accounts: list[dict],
    *,
    tz: str | None = None,
    subdir: str = "home",
) -> Env:
    home = tmp_path / subdir
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    monkeypatch.setenv("PUBLIKCLIP_REPO", str(tmp_path / "publikclip"))
    rendered = []
    for a in accounts:
        entry = dict(a)
        entry.setdefault("niche", "podcasts")
        entry.setdefault("active_hours", "00:00-23:00")
        entry.setdefault("profile_dir", str(home / "profiles" / entry["id"]))
        (home / "profiles" / entry["id"]).mkdir(parents=True, exist_ok=True)
        rendered.append(entry)
    payload: dict = {"accounts": rendered}
    if tz is not None:
        payload["settings"] = {"timezone": tz}
    (home / "accounts.yaml").write_text(json.dumps(payload, indent=2))
    cfg = config.load()
    conn = db.connect(cfg)
    return Env(home=home, cfg=cfg, conn=conn, seed=Seeder(conn))


def local_day_of(cfg, when: datetime) -> date:
    tz = pacing.zone(cfg)
    return (when.astimezone(tz) if tz is not None else when).date()


def read_plan(env: Env, account_id: str, d: date) -> dict | None:
    rows = env.rows("SELECT value FROM kv WHERE key=?", (f"pacing:plan:{account_id}:{d.isoformat()}",))
    if not rows:
        return None
    return json.loads(rows[0][0])


def plan_count_at(env: Env, account_id: str, clock: FakeClock, when: datetime) -> int:
    """Drive the day's plan at `when` through the public pacing contract and return the planned count (0 if forbidden)."""
    clock.set(when)
    slot = pacing.next_slot(env.conn, env.cfg, account_id, when)
    if slot is None:
        return 0
    pacing.plan_allows(env.conn, env.cfg, account_id, when)
    plan = read_plan(env, account_id, local_day_of(env.cfg, when))
    if plan is None:
        return 0
    assert len(plan["slots"]) == plan["n"], f"plan slot count mismatch: {plan}"
    return int(plan["n"])


def assert_allowed_now(s: datetime | None, now: datetime) -> None:
    assert s is not None, f"expected account to be allowed near {now}, got None"
    assert s <= now + JITTER, f"expected slot within {JITTER} of {now}, got {s}"


def assert_blocked_until(s: datetime | None, bound: datetime) -> None:
    assert s is None or s >= bound, f"expected blocked until at least {bound}, got {s}"


def default_ig(
    *,
    account_id: str = "ig1",
    created_at: str = "2026-11-01",
    daily_cap: int | None = None,
    warmup_until: str | None = None,
    active: bool = True,
    active_hours: str = "00:00-23:00",
) -> dict:
    d: dict = {
        "id": account_id,
        "platform": "instagram",
        "created_at": created_at,
        "active": active,
        "active_hours": active_hours,
    }
    if daily_cap is not None:
        d["daily_cap"] = daily_cap
    if warmup_until is not None:
        d["warmup_until"] = warmup_until
    return d


def default_yt(
    *,
    account_id: str = "yt1",
    created_at: str = "2026-11-01",
    daily_cap: int | None = None,
    warmup_until: str | None = None,
    active: bool = True,
) -> dict:
    d: dict = {
        "id": account_id,
        "platform": "youtube",
        "created_at": created_at,
        "active": active,
    }
    if daily_cap is not None:
        d["daily_cap"] = daily_cap
    if warmup_until is not None:
        d["warmup_until"] = warmup_until
    return d


# ---------------------------------------------------------------------------
# Rules 3 & 4 constants
# ---------------------------------------------------------------------------
def test_rule3_and_rule4_constants_are_4_and_2():
    assert pacing.IG_SINGLE_POST_DAYS == 4
    assert pacing.IG_STEADY_PER_DAY == 2


# ---------------------------------------------------------------------------
# Expected 1: resumed 12-12, posts 12-12, 12-13, 12-14 -> 1 on 12-15, then 2 on 12-16
# ---------------------------------------------------------------------------
def test_expected1_resumed_12_12_posts_12_12_to_12_14_gives_1_on_12_15_then_2_on_12_16(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 15, 10)).install(monkeypatch)
    env.seed.event("ig1", dt_utc(2026, 12, 11, 20), "challenge", "checkpoint")
    env.seed.event("ig1", dt_utc(2026, 12, 12, 8), "resumed", "owner cleared")
    for day in (12, 13, 14):
        env.seed.post("ig1", dt_utc(2026, 12, day, 14))

    # 12-15: 3 posting days so far -> count is 1, cap is 1
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 15, 10)) == 1
    assert_allowed_now(pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 15, 10)), dt_utc(2026, 12, 15, 10))
    env.seed.post("ig1", dt_utc(2026, 12, 15, 10, 5))
    clock.set(dt_utc(2026, 12, 15, 15))
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 15, 15)),
        dt_utc(2026, 12, 16, 0),
    )

    # 12-16: 4 posting days (12-12, 12-13, 12-14, 12-15) -> count is 2, cap is 2 (never 3)
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 16, 10)) == 2
    env.seed.post("ig1", dt_utc(2026, 12, 16, 10, 5))
    clock.set(dt_utc(2026, 12, 16, 14, 30))
    assert_allowed_now(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 16, 14, 30)),
        dt_utc(2026, 12, 16, 14, 30),
    )
    env.seed.post("ig1", dt_utc(2026, 12, 16, 14, 35))
    clock.set(dt_utc(2026, 12, 16, 19))
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 16, 19)),
        dt_utc(2026, 12, 17, 0),
    )


def test_expected1_standalone_resumed_without_challenge_sets_start_point_and_ignores_older_posts(
    tmp_path, monkeypatch
):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 15, 10)).install(monkeypatch)
    # 5 posting days BEFORE the resumed event on 12-12 must not count after resume
    for day in (5, 6, 7, 8, 9):
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))
    env.seed.event("ig1", dt_utc(2026, 12, 12, 8), "resumed", "manual reset")
    for day in (12, 13, 14):
        env.seed.post("ig1", dt_utc(2026, 12, day, 14))

    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 15, 10)) == 1
    env.seed.post("ig1", dt_utc(2026, 12, 15, 11))
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 16, 10)) == 2


# ---------------------------------------------------------------------------
# Expected 2: resumed 12-12, posts on 12-14 and 12-15 only -> 1 on 12-16 and 12-17, then 2 from 12-18
# ---------------------------------------------------------------------------
def test_expected2_resumed_12_12_posts_12_14_12_15_gives_1_on_12_16_12_17_then_2_from_12_18(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 16, 10)).install(monkeypatch)
    env.seed.event("ig1", dt_utc(2026, 12, 12, 8), "resumed")
    env.seed.post("ig1", dt_utc(2026, 12, 14, 12))
    env.seed.post("ig1", dt_utc(2026, 12, 15, 12))

    # 12-16: 2 posting days so far -> count 1, posts once, 2nd blocked
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 16, 10)) == 1
    env.seed.post("ig1", dt_utc(2026, 12, 16, 10, 5))
    clock.set(dt_utc(2026, 12, 16, 15))
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 16, 15)),
        dt_utc(2026, 12, 17, 0),
    )

    # 12-17: 3 posting days so far -> count 1, posts once, 2nd blocked
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 17, 10)) == 1
    env.seed.post("ig1", dt_utc(2026, 12, 17, 10, 5))
    clock.set(dt_utc(2026, 12, 17, 15))
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 17, 15)),
        dt_utc(2026, 12, 18, 0),
    )

    # 12-18: 4 posting days (12-14, 12-15, 12-16, 12-17) -> count 2, allows 2nd, blocks 3rd
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 18, 10)) == 2
    env.seed.post("ig1", dt_utc(2026, 12, 18, 10, 5))
    clock.set(dt_utc(2026, 12, 18, 14, 30))
    assert_allowed_now(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 18, 14, 30)),
        dt_utc(2026, 12, 18, 14, 30),
    )
    env.seed.post("ig1", dt_utc(2026, 12, 18, 14, 35))
    clock.set(dt_utc(2026, 12, 18, 19))
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 18, 19)),
        dt_utc(2026, 12, 19, 0),
    )

    # 12-19: stays 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 19, 10)) == 2


# ---------------------------------------------------------------------------
# Expected 3: a day with no post does not count toward the 4
# ---------------------------------------------------------------------------
def test_expected3_days_without_posts_do_not_count_toward_the_four(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig(created_at="2026-11-01")])
    clock = FakeClock(dt_utc(2026, 12, 15, 10)).install(monkeypatch)

    # 44+ days old, 0 posts across 6 simulated days -> count stays 1 every day
    for day in range(15, 21):
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, day, 10)) == 1

    # Post on 3 scattered days with silent days in between -> still 1 after silent days
    env.seed.post("ig1", dt_utc(2026, 12, 21, 12))
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 22, 10)) == 1
    # Silent on 12-22, post on 12-23
    env.seed.post("ig1", dt_utc(2026, 12, 23, 12))
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 24, 10)) == 1
    # Silent on 12-24, post on 12-25 (3rd posting day)
    env.seed.post("ig1", dt_utc(2026, 12, 25, 12))
    # Silent on 12-26 and 12-27 -> on 12-28 still only 3 posting days -> count 1
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 28, 10)) == 1
    # Post on 12-28 (4th posting day) -> on 12-29 count becomes 2
    env.seed.post("ig1", dt_utc(2026, 12, 28, 12))
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 29, 10)) == 2


# ---------------------------------------------------------------------------
# Expected 4: a new resumed event restarts the count
# ---------------------------------------------------------------------------
def test_expected4_new_resumed_event_restarts_the_four_posting_days(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 12, 10)).install(monkeypatch)
    # Already reached steady state (4 posting days: 12-08..12-11)
    for day in (8, 9, 10, 11):
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 12, 10)) == 2

    # New challenge + resumed on 12-13 restarts the count
    env.seed.event("ig1", dt_utc(2026, 12, 13, 6), "challenge")
    env.seed.event("ig1", dt_utc(2026, 12, 13, 8), "resumed")

    # Next 4 posting days (12-13, 12-14, 12-15, 12-16) are each count 1
    for day in (13, 14, 15, 16):
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, day, 10)) == 1, f"expected 1 on 12-{day}"
        env.seed.post("ig1", dt_utc(2026, 12, day, 11))
        clock.set(dt_utc(2026, 12, day, 16))
        assert_blocked_until(
            pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, day, 16)),
            dt_utc(2026, 12, day + 1, 0),
        )

    # 12-17: 4 posting days since 12-13 resumed -> count is 2 again
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 17, 10)) == 2


def test_rule2_latest_resumed_event_wins_regardless_of_insert_order(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 15, 10)).install(monkeypatch)
    # Insert newer resumed BEFORE older resumed in SQLite
    env.seed.event("ig1", dt_utc(2026, 12, 13, 8), "resumed", "later resume")
    env.seed.event("ig1", dt_utc(2026, 12, 5, 8), "resumed", "earlier resume")
    # Posts on 12-06..12-14 (9 days since 12-05, but only 2 days: 12-13 and 12-14 since 12-13!)
    for day in range(6, 15):
        env.seed.post("ig1", dt_utc(2026, 12, day, 14))

    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 15, 10)) == 1
    env.seed.post("ig1", dt_utc(2026, 12, 15, 14))
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 16, 10)) == 1
    env.seed.post("ig1", dt_utc(2026, 12, 16, 14))
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 17, 10)) == 2


# ---------------------------------------------------------------------------
# Expected 5 & Rule 5: per-account daily_cap override lowers but never raises
# ---------------------------------------------------------------------------
def test_expected5_daily_cap_1_keeps_count_at_1_after_four_posting_days(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig(daily_cap=1)])
    clock = FakeClock(dt_utc(2026, 12, 16, 10)).install(monkeypatch)
    for day in (12, 13, 14, 15):
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))

    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 16, 10)) == 1
    env.seed.post("ig1", dt_utc(2026, 12, 16, 10, 5))
    clock.set(dt_utc(2026, 12, 16, 15))
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 16, 15)),
        dt_utc(2026, 12, 17, 0),
    )
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 17, 10)) == 1


@pytest.mark.parametrize("override", [2, 3])
def test_rule5_daily_cap_override_never_raises_during_ramp_or_steady_state(tmp_path, monkeypatch, override):
    env = build_env(tmp_path, monkeypatch, [default_ig(daily_cap=override)])
    clock = FakeClock(dt_utc(2026, 12, 12, 10)).install(monkeypatch)

    # Ramp days 12-12..12-15: override 2 or 3 must NOT raise count above 1
    for day in (12, 13, 14, 15):
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, day, 10)) == 1
        env.seed.post("ig1", dt_utc(2026, 12, day, 10, 5))
        clock.set(dt_utc(2026, 12, day, 15))
        assert_blocked_until(
            pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, day, 15)),
            dt_utc(2026, 12, day + 1, 0),
        )

    # Steady state 12-16: override 3 must NOT raise count above 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 16, 10)) == 2
    env.seed.post("ig1", dt_utc(2026, 12, 16, 10, 5))
    env.seed.post("ig1", dt_utc(2026, 12, 16, 14, 5))
    clock.set(dt_utc(2026, 12, 16, 18, 30))
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 16, 18, 30)),
        dt_utc(2026, 12, 17, 0),
    )


# ---------------------------------------------------------------------------
# Expected 6: YouTube account of same age and events is unchanged
# ---------------------------------------------------------------------------
def test_expected6_youtube_same_age_keeps_cap_3_and_count_2_or_3(tmp_path, monkeypatch):
    seen: set[int] = set()
    for i in range(25):
        env = build_env(tmp_path, monkeypatch, [default_yt()], subdir=f"yt-run-{i}")
        clock = FakeClock(dt_utc(2026, 12, 15, 10)).install(monkeypatch)
        n = plan_count_at(env, "yt1", clock, dt_utc(2026, 12, 15, 10))
        assert n in (2, 3), f"YouTube age 44 with 0 posts expected 2 or 3, got {n}"
        seen.add(n)
    assert seen == {2, 3}, f"YouTube count should draw from 2 and 3, only saw {sorted(seen)}"

    # Cap 3 check via next_slot: 2 posts today still allows a 3rd, 3rd stops for today
    env = build_env(tmp_path, monkeypatch, [default_yt()], subdir="yt-cap3")
    clock = FakeClock(dt_utc(2026, 12, 15, 15)).install(monkeypatch)
    env.seed.post("yt1", dt_utc(2026, 12, 15, 6), platform="youtube")
    env.seed.post("yt1", dt_utc(2026, 12, 15, 10), platform="youtube")
    assert_allowed_now(pacing.next_slot(env.conn, env.cfg, "yt1", dt_utc(2026, 12, 15, 15)), dt_utc(2026, 12, 15, 15))
    env.seed.post("yt1", dt_utc(2026, 12, 15, 15, 5), platform="youtube")
    clock.set(dt_utc(2026, 12, 15, 19))
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "yt1", dt_utc(2026, 12, 15, 19)),
        dt_utc(2026, 12, 16, 0),
    )


def test_expected6_youtube_keeps_calendar_half_volume_after_challenge_and_resumed(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_yt()])
    clock = FakeClock(dt_utc(2026, 12, 16, 10)).install(monkeypatch)
    env.seed.event("yt1", dt_utc(2026, 12, 12, 6), "challenge")
    env.seed.event("yt1", dt_utc(2026, 12, 12, 8), "resumed")
    # Even with 4 posting days (12-12..12-15), 12-16 is inside YouTube's 7-day half-volume window -> count 1
    for day in (12, 13, 14, 15):
        env.seed.post("yt1", dt_utc(2026, 12, day, 12), platform="youtube")
    assert plan_count_at(env, "yt1", clock, dt_utc(2026, 12, 16, 10)) == 1

    # After the 7-day calendar window (12-20), YouTube returns to cap 3 / count 2 or 3 even with no posts since 12-12
    env2 = build_env(tmp_path, monkeypatch, [default_yt()], subdir="yt-after-half")
    env2.seed.event("yt1", dt_utc(2026, 12, 12, 6), "challenge")
    env2.seed.event("yt1", dt_utc(2026, 12, 12, 8), "resumed")
    assert plan_count_at(env2, "yt1", clock, dt_utc(2026, 12, 20, 10)) in (2, 3)


# ---------------------------------------------------------------------------
# Expected 7 & Rule 1: post statuses, same-day dedup, per-account isolation, pacing zone
# ---------------------------------------------------------------------------
def test_expected7_failed_safe_posts_do_not_make_a_posting_day(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 16, 10)).install(monkeypatch)
    env.seed.event("ig1", dt_utc(2026, 12, 12, 8), "resumed")
    for day in (12, 13, 14):
        env.seed.post("ig1", dt_utc(2026, 12, day, 14), status="published")
    env.seed.post("ig1", dt_utc(2026, 12, 15, 14), status="failed_safe")

    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 16, 10)) == 1


@pytest.mark.parametrize("status", NON_COUNTED_STATUSES)
def test_rule1_non_counted_statuses_do_not_make_a_posting_day(tmp_path, monkeypatch, status):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 16, 10)).install(monkeypatch)
    for day in (12, 13, 14, 15):
        env.seed.post("ig1", dt_utc(2026, 12, day, 12), status=status)

    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 16, 10)) == 1


def test_rule1_counted_statuses_published_unknown_lost_all_make_posting_days(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 15, 10)).install(monkeypatch)
    env.seed.event("ig1", dt_utc(2026, 12, 12, 8), "resumed")
    env.seed.post("ig1", dt_utc(2026, 12, 12, 14), status="published")
    env.seed.post("ig1", dt_utc(2026, 12, 13, 14), status="unknown")
    env.seed.post("ig1", dt_utc(2026, 12, 14, 14), status="lost")

    # 3 counted posting days (published, unknown, lost) -> count is 1 on 12-15
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 15, 10)) == 1
    # 4th counted posting day (unknown) -> count becomes 2 on 12-16 and caps at 2
    env.seed.post("ig1", dt_utc(2026, 12, 15, 14), status="unknown")
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 16, 10)) == 2
    env.seed.post("ig1", dt_utc(2026, 12, 16, 10, 5), status="published")
    env.seed.post("ig1", dt_utc(2026, 12, 16, 14, 5), status="published")
    clock.set(dt_utc(2026, 12, 16, 18, 30))
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 16, 18, 30)),
        dt_utc(2026, 12, 17, 0),
    )


def test_rule1_multiple_posts_on_same_local_day_count_as_one_posting_day(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 15, 10)).install(monkeypatch)
    for hour in (6, 10, 14, 18):
        env.seed.post("ig1", dt_utc(2026, 12, 12, hour))

    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 15, 10)) == 1


def test_rule1_other_accounts_posts_do_not_count_for_this_account(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig(account_id="ig1"), default_ig(account_id="ig2"), default_yt()])
    clock = FakeClock(dt_utc(2026, 12, 16, 10)).install(monkeypatch)
    for day in (12, 13, 14, 15):
        env.seed.post("ig2", dt_utc(2026, 12, day, 12), platform="instagram")
        env.seed.post("yt1", dt_utc(2026, 12, day, 13), platform="youtube")

    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 16, 10)) == 1
    assert plan_count_at(env, "ig2", clock, dt_utc(2026, 12, 16, 10)) == 2


def test_rule1_posting_days_use_pacing_timezone_local_dates(tmp_path, monkeypatch):
    # America/Los_Angeles is UTC-8 in December.
    # Case A: 4 distinct LA local dates (12-12, 12-13, 12-14, 12-15) that span only 3 UTC dates (12-13..12-15).
    env_a = build_env(tmp_path, monkeypatch, [default_ig()], tz="America/Los_Angeles", subdir="tz-a")
    clock = FakeClock(dt_utc(2026, 12, 16, 18)).install(monkeypatch)  # 2026-12-16 10:00 LA
    env_a.seed.event("ig1", dt_utc(2026, 12, 12, 16), "resumed")  # 2026-12-12 08:00 LA
    env_a.seed.post("ig1", dt_utc(2026, 12, 13, 4))   # 2026-12-12 20:00 LA (UTC 12-13, LA 12-12)
    env_a.seed.post("ig1", dt_utc(2026, 12, 13, 18))  # 2026-12-13 10:00 LA
    env_a.seed.post("ig1", dt_utc(2026, 12, 14, 18))  # 2026-12-14 10:00 LA
    env_a.seed.post("ig1", dt_utc(2026, 12, 15, 18))  # 2026-12-15 10:00 LA
    assert plan_count_at(env_a, "ig1", clock, dt_utc(2026, 12, 16, 18)) == 2

    # Case B: 4 distinct UTC dates (12-12, 12-13, 12-14, 12-15) that collapse to only 3 LA local dates (12-12, 12-13, 12-14).
    env_b = build_env(tmp_path, monkeypatch, [default_ig()], tz="America/Los_Angeles", subdir="tz-b")
    env_b.seed.event("ig1", dt_utc(2026, 12, 12, 16), "resumed")  # 2026-12-12 08:00 LA
    env_b.seed.post("ig1", dt_utc(2026, 12, 12, 18))  # 2026-12-12 10:00 LA
    env_b.seed.post("ig1", dt_utc(2026, 12, 13, 4))   # 2026-12-12 20:00 LA (same LA day as above!)
    env_b.seed.post("ig1", dt_utc(2026, 12, 13, 18))  # 2026-12-13 10:00 LA
    env_b.seed.post("ig1", dt_utc(2026, 12, 14, 18))  # 2026-12-14 10:00 LA
    # On 12-15 10:00 LA (= 12-15 18:00 UTC), only 3 LA posting days -> count must still be 1
    assert plan_count_at(env_b, "ig1", clock, dt_utc(2026, 12, 15, 18)) == 1


# ---------------------------------------------------------------------------
# Rules 2, 3, 4, 5 boundary cases for Instagram
# ---------------------------------------------------------------------------
def test_rule2_no_resumed_event_starts_from_creation_date_and_replaces_age_band(tmp_path, monkeypatch):
    # Created 2026-12-08: days 3..7 are 12-11..12-15 (old first band allowed 2 on day 3).
    env = build_env(tmp_path, monkeypatch, [default_ig(created_at="2026-12-08")])
    clock = FakeClock(dt_utc(2026, 12, 11, 10)).install(monkeypatch)
    # Post predating created_at must not count
    env.seed.post("ig1", dt_utc(2026, 12, 7, 12))

    # Days 3..6 (12-11..12-14): 0, 1, 2, 3 posting days -> count is 1 each day
    for day in (11, 12, 13, 14):
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, day, 10)) == 1
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))

    # Day 7 (12-15): 4 posting days since created_at -> count becomes 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 15, 10)) == 2


def test_rule3_todays_post_does_not_count_toward_todays_four_days(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 15, 12)).install(monkeypatch)
    env.seed.event("ig1", dt_utc(2026, 12, 12, 8), "resumed")
    for day in (12, 13, 14):
        env.seed.post("ig1", dt_utc(2026, 12, day, 14))
    # One post already happened today (12-15 08:00), BEFORE any plan was written for 12-15.
    env.seed.post("ig1", dt_utc(2026, 12, 15, 8))

    # At 12-15 12:00 (4 h later), today does not count toward the 4, so cap is still 1!
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 15, 12)),
        dt_utc(2026, 12, 16, 0),
    )
    pacing.plan_allows(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 15, 12))
    plan = read_plan(env, "ig1", date(2026, 12, 15))
    assert plan is not None and plan["n"] == 1


def test_rule4_steady_state_is_always_exactly_2_never_random_never_3(tmp_path, monkeypatch):
    for i in range(25):
        env = build_env(tmp_path, monkeypatch, [default_ig()], subdir=f"ig-steady-{i}")
        clock = FakeClock(dt_utc(2026, 12, 16, 10)).install(monkeypatch)
        for day in (12, 13, 14, 15):
            env.seed.post("ig1", dt_utc(2026, 12, day, 12))
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 16, 10)) == 2


def test_rule5_half_volume_window_does_not_hold_ig_at_1_after_four_posting_days(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 16, 10)).install(monkeypatch)
    # Challenged and resumed on 12-12: old 7-day half-volume window ran until 12-19.
    env.seed.event("ig1", dt_utc(2026, 12, 12, 6), "challenge")
    env.seed.event("ig1", dt_utc(2026, 12, 12, 8), "resumed")
    for day in (12, 13, 14, 15):
        env.seed.post("ig1", dt_utc(2026, 12, day, 14))

    # On 12-16 (only 4 calendar days after resume, but 4 posting days done), IG rises to 2.
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 16, 10)) == 2


# ---------------------------------------------------------------------------
# Rule 5 unchanged rules still in force for Instagram (must pass on current code)
# ---------------------------------------------------------------------------
def test_rule5_unchanged_age_days_0_to_2_forbid_posting(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig(created_at="2026-12-15")])
    clock = FakeClock(dt_utc(2026, 12, 15, 10)).install(monkeypatch)
    for day in (15, 16, 17):
        now = dt_utc(2026, 12, day, 10)
        assert plan_count_at(env, "ig1", clock, now) == 0
        assert_blocked_until(pacing.next_slot(env.conn, env.cfg, "ig1", now), dt_utc(2026, 12, 18, 0))

    # Day 3 (12-18): allowed
    now = dt_utc(2026, 12, 18, 10)
    assert plan_count_at(env, "ig1", clock, now) >= 1
    assert_allowed_now(pacing.next_slot(env.conn, env.cfg, "ig1", now), now)


def test_rule5_unchanged_warmup_until_in_future_forbids_posting(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig(warmup_until="2026-12-18")])
    clock = FakeClock(dt_utc(2026, 12, 15, 10)).install(monkeypatch)
    for day in (10, 11, 12, 13, 14):
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))

    for day in (15, 16, 17):
        now = dt_utc(2026, 12, day, 10)
        assert plan_count_at(env, "ig1", clock, now) == 0
        assert_blocked_until(pacing.next_slot(env.conn, env.cfg, "ig1", now), dt_utc(2026, 12, 18, 0))

    now = dt_utc(2026, 12, 18, 10)
    assert plan_count_at(env, "ig1", clock, now) >= 1
    assert_allowed_now(pacing.next_slot(env.conn, env.cfg, "ig1", now), now)


def test_rule5_unchanged_inactive_account_forbids_posting(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig(active=False)])
    clock = FakeClock(dt_utc(2026, 12, 15, 10)).install(monkeypatch)
    for day in (10, 11, 12, 13, 14):
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))

    now = dt_utc(2026, 12, 15, 10)
    assert plan_count_at(env, "ig1", clock, now) == 0
    assert pacing.next_slot(env.conn, env.cfg, "ig1", now) is None
    slot, reason = pacing.explain_next_slot(env.conn, env.cfg, "ig1", now)
    assert slot is None and "inactive" in reason.lower()


def test_rule5_unchanged_challenge_block_stops_instagram_for_48h(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 16, 12)).install(monkeypatch)
    for day in (10, 11, 12, 13, 14):
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))
    env.seed.event("ig1", dt_utc(2026, 12, 15, 6), "challenge")

    now = dt_utc(2026, 12, 16, 12)
    assert_blocked_until(pacing.next_slot(env.conn, env.cfg, "ig1", now), dt_utc(2026, 12, 17, 6))
    assert plan_count_at(env, "ig1", clock, now) == 0


def test_rule5_unchanged_active_hours_and_gaps_still_apply(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig(active_hours="09:00-23:00"), default_yt()])
    clock = FakeClock(dt_utc(2026, 12, 16, 7)).install(monkeypatch)
    for day in (12, 13, 14, 15):
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))

    # Active hours: 07:00 is before 09:00
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 16, 7)),
        dt_utc(2026, 12, 16, 9),
    )

    # Machine-wide 15 min gap: yt1 posted 5 min ago
    env.seed.post("yt1", dt_utc(2026, 12, 16, 11, 55), platform="youtube")
    clock.set(dt_utc(2026, 12, 16, 12, 0))
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 16, 12, 0)),
        dt_utc(2026, 12, 16, 12, 10),
    )

    # Per-account 3 h gap: ig1 posted 1 h ago (cap is 2 because 4 prior posting days)
    env.seed.post("ig1", dt_utc(2026, 12, 16, 13, 0))
    clock.set(dt_utc(2026, 12, 16, 14, 0))
    s = pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 16, 14, 0))
    assert s is not None
    assert dt_utc(2026, 12, 16, 16, 0) <= s <= dt_utc(2026, 12, 16, 16, 0) + JITTER


# ---------------------------------------------------------------------------
# Rule 6 unchanged: once written, a day's plan is not rewritten later that day
# ---------------------------------------------------------------------------
def test_rule6_plan_once_written_is_not_rewritten_later_that_day(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 15, 9)).install(monkeypatch)
    for day in (11, 12, 13, 14):
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))

    # Write today's plan at 09:00
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 15, 9)) >= 1
    first_raw = env.rows("SELECT value FROM kv WHERE key='pacing:plan:ig1:2026-12-15'")[0][0]

    # Later on the same day, even after a post and a new resumed event, the stored plan stays identical
    env.seed.post("ig1", dt_utc(2026, 12, 15, 9, 5))
    env.seed.event("ig1", dt_utc(2026, 12, 15, 11, 0), "resumed")
    clock.set(dt_utc(2026, 12, 15, 14, 0))
    pacing.plan_allows(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 15, 14, 0))
    later_raw = env.rows("SELECT value FROM kv WHERE key='pacing:plan:ig1:2026-12-15'")[0][0]
    assert later_raw == first_raw
