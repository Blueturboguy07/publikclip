"""A week of the real fleet (4 accounts, 8 days old at the start, active hours 8 to 22 UTC).

Driven on a movable clock (loopclock.py) every 2 minutes. Daily volume must vary within the caps
(SPEC: days 8 to 21, 2 to 3 per day, hard max 4), post times must spread across the active hours rather
than repeat the same bursts, and the spacing rules (3 h per account, 15 min machine-wide) still hold.
"""
from __future__ import annotations

import json
import os
import random
import types
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import pytest

from conftest import at, install_accepting_campaign_status
from fleetkit import LANES, ONE, ClockedSpy, fleet_accounts, pick_fleet, ready
from loopclock import FakeClock
from loopkit import _patch_everywhere, neutralize_stages, run_loop_once

DAYS = 7
START = at(8, 0)
TICK = timedelta(minutes=2)
CLIPS_PER_LANE = 24
FIRST_HOUR, LAST_HOUR = 8, 22
# pacing.day_plan and the spacing jitter draw from random.SystemRandom(), so the week would differ on every run and the
# statistical spread assertions below would fail now and then. The draws are fed from one seeded generator instead
# (FLEET_WEEK_SEED overrides it, for sweeping seeds by hand). The test still checks the same things.
SEED = int(os.environ.get("FLEET_WEEK_SEED", "20261203"))


@pytest.fixture(scope="module")
def week(tmp_path_factory):
    import socket
    import subprocess

    mp = pytest.MonkeyPatch()
    try:
        def _blocked(*_a, **_k):
            raise OSError("network and subprocesses are blocked in the autoclip test suite")

        for target, name in ((socket.socket, "connect"), (socket, "create_connection"), (socket, "getaddrinfo"),
                             (subprocess, "Popen"), (subprocess, "run")):
            mp.setattr(target, name, _blocked)
        tmp = tmp_path_factory.mktemp("fleet-week")
        home = tmp / "home"
        home.mkdir()
        mp.setenv("AUTOCLIP_HOME", str(home))
        mp.setenv("PUBLIKCLIP_REPO", str(tmp / "publikclip"))
        from conftest import Env, Seeder, _account_ids, _layouts
        from autoclip import config, db

        accounts = fleet_accounts(created=at(0), active_hours=[FIRST_HOUR, LAST_HOUR])
        for a in accounts:
            (home / "profiles" / a["id"]).mkdir(parents=True)
        for layout in _layouts(accounts, home):
            (home / "accounts.yaml").write_text(json.dumps(layout))
            cfg = config.load()
            if {a["id"] for a in accounts} <= _account_ids(cfg):
                break
        conn = db.connect(cfg)
        env = Env(home=home, cfg=cfg, conn=conn, seed=Seeder(conn))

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
        import autoclip.post.pacing as pacing

        rng = random.Random(SEED)
        draws = {"n": 0}

        class SeededSystemRandom:
            """Stands in for random.SystemRandom(): every instance shares one seeded stream."""

            def __getattr__(self, name):
                draws["n"] += 1
                return getattr(rng, name)

        mp.setattr(pacing, "random", types.SimpleNamespace(
            Random=random.Random, SystemRandom=SeededSystemRandom, SystemRandomInstance=rng))
        install_accepting_campaign_status(mp)
        neutralize_stages(mp)
        pick_fleet(env)
        for account in LANES:
            for i in range(CLIPS_PER_LANE):
                ready(env, tmp, f"c{i:02d}", account, 60 + (i * 7) % 35, ONE)

        clock = FakeClock(START).install(mp)
        import autoclip.post as postmod  # noqa: F811

        spy = ClockedSpy(postmod.post)
        spy.clock = clock
        _patch_everywhere(mp, postmod.post, spy)
        end = START + timedelta(days=DAYS)
        while clock.now() < end:
            run_loop_once(env)
            clock.advance(TICK)

        by_account: dict[str, list[datetime]] = defaultdict(list)
        for account, when in env.rows(
                "SELECT account_id, posted_at FROM posts WHERE status='published' ORDER BY posted_at"):
            by_account[account].append(datetime.fromisoformat(when))
        lanes = env.rows("SELECT p.account_id, c.campaign_id FROM posts p JOIN clips c ON c.id=p.clip_id "
                         "WHERE p.status='published'")
        assert draws["n"] > 0, "pacing no longer draws from random.SystemRandom: the seeding seam is gone"
        yield dict(times=dict(by_account), lanes=lanes)
    finally:
        mp.undo()


def daily_counts(week) -> dict[str, list[int]]:
    days = [(START + timedelta(days=i)).date() for i in range(DAYS)]
    return {acc: [sum(1 for t in week["times"].get(acc, []) if t.date() == d) for d in days] for acc in LANES}


def test_every_day_stays_within_two_to_three_posts_per_account(week):
    for acc, counts in daily_counts(week).items():
        if LANES[acc]["platform"] == "instagram":
            assert counts == [1, 1, 1, 1, 2, 2, 2], (
                f"{acc}: Instagram posts per day over the week {counts}, expected 4 days at 1 then 2/day"
            )
        else:
            assert all(2 <= c <= 3 for c in counts), f"{acc}: posts per day over the week {counts}, caps are 2 to 3"


def test_daily_volume_varies_over_the_week_it_is_not_always_the_max(week):
    counts = daily_counts(week)
    yt_counts = {acc: v for acc, v in counts.items() if LANES[acc]["platform"] == "youtube"}
    yt_flat = [c for v in yt_counts.values() for c in v]
    assert len(set(yt_flat)) >= 2, f"every YouTube account-day has {yt_flat[0]} posts: volume does not vary"
    assert sum(c < 3 for c in yt_flat) >= 2, f"only {sum(c < 3 for c in yt_flat)} YouTube days below cap 3: {yt_counts}"
    assert sum(1 for v in counts.values() if len(set(v)) >= 2) >= 2, f"accounts keep one fixed daily count: {counts}"


def test_posts_stay_inside_the_active_hours(week):
    for acc, times in week["times"].items():
        bad = [t for t in times if not FIRST_HOUR <= t.hour <= LAST_HOUR]
        assert not bad, f"{acc} posted outside active hours {FIRST_HOUR} to {LAST_HOUR}: {bad[:3]}"


def test_post_times_spread_across_the_active_hours(week):
    for acc, times in week["times"].items():
        hours = Counter(t.hour for t in times)
        top_two = sum(n for _h, n in hours.most_common(2))
        min_hours = 5 if LANES[acc]["platform"] == "instagram" else 6
        assert len(hours) >= min_hours, f"{acc}: {len(times)} posts use only the hours {sorted(hours)} of the day"
        assert top_two <= 0.5 * len(times), f"{acc}: two hours hold {top_two} of {len(times)} posts (bursts)"


def test_the_day_plan_changes_from_one_day_to_the_next(week):
    for acc, times in week["times"].items():
        plans = {tuple(sorted(t.hour for t in times if t.date() == (START + timedelta(days=i)).date()))
                 for i in range(DAYS)}
        assert len(plans) >= 5, f"{acc}: only {len(plans)} different day plans in {DAYS} days: {sorted(plans)}"


def test_spacing_rules_hold_and_every_post_stays_in_its_niche_lane(week):
    everyone = sorted(t for v in week["times"].values() for t in v)
    for acc, times in week["times"].items():
        assert all(b - a >= timedelta(hours=3) for a, b in zip(times, times[1:])), f"{acc} posted twice within 3 h"
    assert all(b - a >= timedelta(minutes=15) for a, b in zip(everyone, everyone[1:])), "two posts within 15 min"
    for acc, campaign in week["lanes"]:
        assert campaign == LANES[acc]["campaign"], f"{acc} posted a clip of {campaign}"
