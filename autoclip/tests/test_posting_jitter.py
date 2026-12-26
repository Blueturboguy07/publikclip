"""Posting times are jittered (SPEC section 4: random human pauses; research/posting.md).

The loop is polled every 30 seconds on a movable clock (loopclock.py) for several days with a long
queue of ready clips for two accounts (one Instagram, one YouTube). The spacing rules still hold
(at least 3 h between posts on one account, at least 15 min machine-wide), but the posts must not
sit on exact repeating clock times, and gaps on one account must not be exactly 3 h every time.
Assertions are on the distribution, not on exact values.
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import datetime, timedelta

import pytest

from conftest import at, install_accepting_campaign_status, make_campaign
from loopclock import FakeClock
from loopkit import (PostSpy, _patch_everywhere, loop_accounts, neutralize_stages, pick_campaign,
                     run_loop_once, seed_ready_clip)

TICK = timedelta(seconds=30)
DAYS = 4
CLIPS_PER_PLATFORM = 30
START = at(12, 0)  # accounts are 12 days old: the 2 to 3 posts a day band, active hours all day


class ClockedSpy(PostSpy):
    """The stock spy stamps posted_at with the real clock; here it must read the movable one."""

    clock: FakeClock

    def _fresh_published(self, args):
        result = super()._fresh_published(args)
        from autoclip import db

        conn = db.connect(args["cfg"])
        conn.execute("UPDATE posts SET posted_at=? WHERE idempotency_key=?",
                     (self.clock.now().isoformat(), args["idempotency_key"]))
        conn.commit()
        return result


@pytest.fixture(scope="module")
def schedule(tmp_path_factory):
    """Run the whole simulation once; every test reads the resulting schedule."""
    import socket
    import subprocess

    mp = pytest.MonkeyPatch()
    try:
        def _blocked(*_a, **_k):
            raise OSError("network and subprocesses are blocked in the autoclip test suite")

        for target, name in ((socket.socket, "connect"), (socket, "create_connection"), (socket, "getaddrinfo"),
                             (subprocess, "Popen"), (subprocess, "run")):
            mp.setattr(target, name, _blocked)
        tmp = tmp_path_factory.mktemp("jitter")
        home = tmp / "home"
        home.mkdir()
        mp.setenv("AUTOCLIP_HOME", str(home))
        mp.setenv("PUBLIKCLIP_REPO", str(tmp / "publikclip"))
        # Same environment builder the other tests use, driven by hand because this fixture is module scoped.
        from conftest import Env, Seeder, _account_ids, _layouts
        from autoclip import config, db
        import json

        accounts = [dict(a, created_at=at(0).isoformat()) for a in loop_accounts()]
        for a in accounts:
            (home / "profiles" / a["id"]).mkdir(parents=True)
        for layout in _layouts(accounts, home):
            (home / "accounts.yaml").write_text(json.dumps(layout))
            cfg = config.load()
            if {a["id"] for a in accounts} <= _account_ids(cfg):
                break
        env = Env(home=home, cfg=cfg, conn=db.connect(cfg), seed=Seeder(db.connect(cfg)))
        env.conn = env.seed.conn

        class Public:
            def __call__(self, *a, **k):
                return False

        import autoclip.post as postmod

        mp.setattr(postmod, "public_check", Public(), raising=False)
        try:
            import autoclip.submit as submod

            mp.setattr(submod, "public_check", Public(), raising=False)
        except Exception:
            pass
        mp.setattr("time.sleep", lambda *_a, **_k: None)
        install_accepting_campaign_status(mp)
        neutralize_stages(mp)
        pick_campaign(env, make_campaign(platforms=["instagram", "youtube"],
                                         cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
                                         required_tags=["#acme"], required_mentions=["@acmepod"]))
        for platform in ("instagram", "youtube"):
            for i in range(CLIPS_PER_PLATFORM):
                path = tmp / f"{platform}-{i:02d}.mp4"
                path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
                seed_ready_clip(env, path=path, platform=platform)
        # Seed 4 prior posting days for ig1 before START so it enters the 4-day jitter window at 2/day.
        for prior_day in (4, 5, 6, 7):
            env.seed.post("ig1", at(prior_day, 12))

        clock = FakeClock(START).install(mp)
        import autoclip.post as postmod  # noqa: F811

        spy = ClockedSpy(postmod.post)
        spy.clock = clock
        _patch_everywhere(mp, postmod.post, spy)

        end = START + timedelta(days=DAYS)
        while clock.now() < end:
            run_loop_once(env)
            clock.advance(TICK)

        rows = env.rows(
            "SELECT account_id, posted_at FROM posts WHERE status='published' AND posted_at >= ? ORDER BY posted_at",
            (START.isoformat(),),
        )
        by_account: dict[str, list[datetime]] = defaultdict(list)
        for account, when in rows:
            by_account[account].append(datetime.fromisoformat(when))
        yield dict(by_account)
    finally:
        mp.undo()


def minute_of_day(when: datetime) -> int:
    return when.hour * 60 + when.minute


def test_both_accounts_keep_posting_through_the_days(schedule):
    for account in ("ig1", "yt1"):
        times = schedule.get(account, [])
        assert len(times) >= 2 * DAYS, f"{account} posted only {len(times)} times in {DAYS} days"


def test_the_spacing_rules_still_hold_under_jitter(schedule):
    everyone = sorted(t for times in schedule.values() for t in times)
    for account, times in schedule.items():
        for a, b in zip(times, times[1:]):
            assert b - a >= timedelta(hours=3), f"{account} posted twice within 3 h: {a} then {b}"
    for a, b in zip(everyone, everyone[1:]):
        assert b - a >= timedelta(minutes=15), f"two posts within 15 min machine-wide: {a} then {b}"


def test_posts_do_not_land_on_exact_repeating_clock_times(schedule):
    for account, times in schedule.items():
        minutes = [minute_of_day(t) for t in times]
        distinct = len(set(minutes))
        assert distinct >= 0.6 * len(minutes), (
            f"{account}: {len(minutes)} posts used only {distinct} distinct minutes of the day "
            f"({sorted(set(minutes))}), the schedule repeats")


def test_the_same_slot_of_the_day_moves_from_one_day_to_the_next(schedule):
    for account, times in schedule.items():
        by_day: dict = defaultdict(list)
        for t in times:
            by_day[t.date()].append(minute_of_day(t))
        firsts = [min(v) for v in by_day.values()]
        assert len(firsts) >= 3
        assert len(set(firsts)) >= 2 and max(firsts) - min(firsts) >= 3, (
            f"{account}: the first post of the day lands on {firsts} minutes of the day every day")


def test_gaps_between_posts_on_one_account_are_not_always_exactly_three_hours(schedule):
    for account, times in schedule.items():
        gaps = [(b - a) for a, b in zip(times, times[1:]) if b - a < timedelta(hours=8)]
        assert len(gaps) >= 3, f"{account}: too few same-day gaps ({len(gaps)}) to judge"
        near_three = [g for g in gaps if g - timedelta(hours=3) <= timedelta(minutes=1)]
        assert len(near_three) < len(gaps), f"{account}: every gap is 3 h, so posting is a metronome"
        minutes = [round(g.total_seconds() / 60) for g in gaps]
        assert len(set(minutes)) >= 3, f"{account}: gaps (minutes) {minutes} hardly vary"
        assert statistics.pstdev(minutes) >= 2, f"{account}: gap spread {statistics.pstdev(minutes):.1f} min is tiny"


def test_two_accounts_do_not_share_the_same_post_times(schedule):
    ig = {minute_of_day(t) for t in schedule["ig1"]}
    yt = {minute_of_day(t) for t in schedule["yt1"]}
    assert len(ig & yt) <= max(1, len(ig) // 4), "the two accounts post on the same minutes of the day"
