"""Rule LT1 (docs/INVARIANTS.md): housekeeping never delays a post.

Real `loop.tick` calls with a controlled clock. The posting layer is the loopkit spy; the disk sweep,
the hand-in and the fleet report are recording stand-ins. No network, no real browser.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import db, fleet, janitor, loop
from loopclock import active_clock
from loopkit import (install_post_spy, loop_accounts, neutralize_stages, pick_campaign, seed_ready_clip,
                     utcnow)


class World:
    def __init__(self, env, monkeypatch, tmp_path):
        self.env = env
        self.events: list[tuple[str, object]] = []
        self.sweep_slow = timedelta(0)
        self.sweep_crash = False
        self.fleet_crash = False
        neutralize_stages(monkeypatch)
        monkeypatch.setattr(loop, "heavy_job", lambda *a, **k: self.mark("heavy"))

        self.spy = install_post_spy(monkeypatch)
        real_fresh = self.spy._fresh_published

        def fresh(args):
            self.mark("post")
            return real_fresh(args)

        self.spy._fresh_published = fresh

        def sweep(conn, cfg, now=None, dry_run=False):
            self.mark("sweep")
            active_clock().advance(self.sweep_slow)
            if self.sweep_crash:
                raise RuntimeError("sweep broke")
            return {"deleted": [], "freed_bytes": 0, "errors": []}

        def submit(conn, cfg, now=None):
            self.mark("submit")
            return {}

        def report(conn, cfg, now=None, **_k):
            self.mark("fleet")
            if self.fleet_crash:
                raise RuntimeError("report broke")
            return {"ok": True}

        monkeypatch.setattr(janitor, "sweep", sweep)
        monkeypatch.setattr(loop, "submit_stage", submit)
        monkeypatch.setattr(fleet, "write_fleet_health", report)
        pick_campaign(env)
        video = tmp_path / "clip.mp4"
        video.write_bytes(b"\x00\x00\x00\x18ftypmp42lt1")
        seed_ready_clip(env, path=video)
        self.st = loop.State()

    def mark(self, name):
        self.events.append((name, utcnow()))

    def names(self):
        return [n for n, _ in self.events]

    def times(self, name):
        return [t for n, t in self.events if n == name]

    def tick(self, conn=None, st_=None):
        return loop.tick(conn or self.env.conn, self.env.cfg, st_ or self.st, wait_heavy=True,
                         now=utcnow(), check_updates=False)

    def published(self):
        return self.env.rows("SELECT COUNT(*) FROM posts WHERE status='published'")[0][0]


@pytest.fixture
def world(make_env, monkeypatch, tmp_path):
    return World(make_env(loop_accounts()), monkeypatch, tmp_path)


def test_lt1_post_and_hand_in_come_before_the_sweep_and_the_report(world):
    world.tick()
    names = world.names()
    assert [n for n in names if n != "heavy"] == ["post", "submit", "sweep", "fleet"], names
    assert world.published() == 1


def test_lt1_a_slow_sweep_delays_neither_the_post_nor_the_hand_in(world):
    start = utcnow()
    world.sweep_slow = timedelta(minutes=20)
    world.tick()
    assert world.times("sweep"), "the sweep still runs"
    assert world.times("post") == [start]
    assert world.times("submit") == [start]
    assert world.published() == 1


def test_lt1_a_crashing_sweep_loses_no_post_and_no_later_stage(world):
    world.sweep_crash = True
    world.tick()
    names = world.names()
    assert names.index("post") < names.index("submit") < names.index("sweep"), names
    assert "fleet" in names, names
    assert world.published() == 1


def test_lt1_low_disk_guard_runs_first_and_stops_clip_work(world, monkeypatch):
    monkeypatch.setattr(janitor, "disk_ok", lambda *a, **k: False)
    monkeypatch.setattr(janitor, "free_gb", lambda *a, **k: 0.5)
    world.tick()
    names = world.names()
    assert names[0] == "sweep", names  # the guard tries to free space before anything else
    assert "heavy" not in names, names
    assert names.index("post") < names.index("submit"), names
    assert world.published() == 1


def test_lt1_report_at_most_every_six_hours(world):
    start = utcnow()
    for offset in (timedelta(0), timedelta(minutes=1), timedelta(hours=3),
                   timedelta(hours=5, minutes=59), timedelta(hours=6), timedelta(hours=6, minutes=1),
                   timedelta(hours=12)):
        active_clock().set(start + offset)
        world.tick()
    assert [t - start for t in world.times("fleet")] == [timedelta(0), timedelta(hours=6), timedelta(hours=12)]


def test_lt1_report_interval_survives_a_restart(world):
    world.tick()
    assert len(world.times("fleet")) == 1
    for hours, total in ((1, 1), (5, 1), (6, 2)):
        active_clock().set(world.times("fleet")[0] + timedelta(hours=hours))
        conn = db.connect(world.env.cfg)  # a restarted bot: new connection, new in-memory state
        try:
            world.tick(conn, loop.State())
        finally:
            conn.close()
        assert len(world.times("fleet")) == total, hours


def test_lt1_a_crashing_report_does_not_cost_the_post(world):
    world.fleet_crash = True
    world.tick()
    assert world.published() == 1
    assert world.names().index("post") < world.names().index("fleet")


@seed(20261229)
@settings(max_examples=12, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(gaps=st.lists(st.integers(min_value=0, max_value=500), min_size=2, max_size=8),
       restarts=st.lists(st.booleans(), min_size=8, max_size=8))
def test_lt1_property_successful_reports_are_six_hours_apart(world, gaps, restarts):
    world.env.conn.execute("DELETE FROM kv WHERE key='last:fleet_health'")
    world.env.conn.commit()
    world.events.clear()
    state = loop.State()
    ticks = []
    for gap, restart in zip(gaps, restarts):
        active_clock().advance(timedelta(minutes=gap))
        ticks.append(utcnow())
        if restart:
            state = loop.State()
        world.tick(st_=state)
    expected = [ticks[0]]
    for t in ticks[1:]:
        if t - expected[-1] >= timedelta(hours=6):
            expected.append(t)
    assert world.times("fleet") == expected
