"""The fleet's outcome must not depend on when the suite runs (DISPUTES.md item 10).

The loop posts only inside an account's active window (default 00:00 to 23:00 in the pacing zone, UTC here).
Outside it every account is skipped ("outside active hours"). Inside it the day's plan is drawn once per day:
drawn at the very start of the window it spreads the first post over the whole day, drawn well after the
start it makes the first post due at once. Whatever the start instant, a fleet with one ready clip per
account must end up posting each account's own clip exactly once, in its own niche lane, and only inside
the window. The same scenario runs from a fixed midday start (the reference every other loop suite uses),
from 00:10 UTC (window just opened) and from 23:30 UTC (window just closed).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from conftest import MIDDAY, iso
from fleetkit import ClockedSpy, LANES, TWO, fleet_accounts, pick_fleet, ready
from loopclock import FakeClock
from loopkit import _patch_everywhere, neutralize_stages, run_loop_once

UTC = timezone.utc
CREATED = datetime(2026, 11, 19, 0, 0, tzinfo=UTC)  # 12 days before 2026-12-01: past the warm-up, same age in every case
DAY = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
START_0010 = DAY + timedelta(minutes=10)
START_2330 = DAY - timedelta(minutes=30)
STEP = timedelta(minutes=10)
LAST_PLANNED_HOUR = 23  # the default window closes at 23:00


class TimedSpy(ClockedSpy):
    """ClockedSpy that also remembers the movable clock time of every call."""

    def __init__(self, real):
        super().__init__(real)
        self.times: list[datetime] = []

    def _fresh_published(self, args):
        self.times.append(self.clock.now())
        return super()._fresh_published(args)


def _install_spy(monkeypatch, start: datetime) -> TimedSpy:
    clock = FakeClock(start).install(monkeypatch)
    import autoclip.post as postmod

    spy = TimedSpy(postmod.post)
    spy.clock = clock
    _patch_everywhere(monkeypatch, postmod.post, spy)
    return spy


def _scenario(make_env, public, monkeypatch, tmp_path, start: datetime, until: datetime):
    public.result = False
    env = make_env(fleet_accounts(created=CREATED))
    neutralize_stages(monkeypatch)
    pick_fleet(env)
    clips = {a: ready(env, tmp_path, "only", a, 80, TWO, tags=[f"#{t}" for t in LANES[a]["vocab"][:5]])
             for a in LANES}
    spy = _install_spy(monkeypatch, start)
    while spy.clock.now() < until:
        run_loop_once(env)
        spy.clock.advance(STEP)
    return spy, clips


def _outcome(spy) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for c in spy.calls:
        out.setdefault(c["account_id"], []).append(str(c["video_path"]))
    return out


@pytest.mark.parametrize("start, until", [
    pytest.param(MIDDAY, MIDDAY + timedelta(hours=2), id="midday-reference"),
    pytest.param(START_0010, DAY + timedelta(hours=LAST_PLANNED_HOUR), id="0010-utc-window-just-opened"),
    pytest.param(START_2330, DAY + timedelta(hours=LAST_PLANNED_HOUR), id="2330-utc-window-closed"),
])
def test_every_account_posts_its_own_clip_once_whatever_the_start_time(
        make_env, public, monkeypatch, tmp_path, start, until):
    spy, clips = _scenario(make_env, public, monkeypatch, tmp_path, start, until)
    got = _outcome(spy)
    assert set(got) == set(LANES), f"every account has a ready clip in its lane and must post (posted: {sorted(got)})"
    for account, paths in got.items():
        assert paths == [str(clips[account])], f"{account} must post exactly its own clip once, got {paths}"


def test_a_start_at_0010_utc_only_posts_inside_the_window(make_env, public, monkeypatch, tmp_path):
    """The window opened ten minutes ago: nothing may be skipped for good, and every post is inside 00:00 to 23:00."""
    spy, _clips = _scenario(make_env, public, monkeypatch, tmp_path, START_0010, DAY + timedelta(hours=23))
    assert len(spy.calls) == len(LANES)
    for when in spy.times:
        assert DAY <= when <= DAY + timedelta(hours=LAST_PLANNED_HOUR), f"post at {iso(when)} is outside the window"


def test_a_start_at_2330_utc_skips_until_the_window_reopens_then_posts_the_same_outcome(
        make_env, public, monkeypatch, tmp_path):
    """23:30 is after the 23:00 close: the skips are expected, no post before midnight, and the next day's
    window posts exactly what a midday start posts."""
    spy, clips = _scenario(make_env, public, monkeypatch, tmp_path, START_2330, DAY + timedelta(hours=23))
    assert spy.times, "after midnight the window reopens and the fleet posts"
    assert min(spy.times) >= DAY, f"posted at {iso(min(spy.times))}, before the window reopened at 00:00"
    assert max(spy.times) <= DAY + timedelta(hours=LAST_PLANNED_HOUR)
    assert {a: [str(clips[a])] for a in LANES} == _outcome(spy)
