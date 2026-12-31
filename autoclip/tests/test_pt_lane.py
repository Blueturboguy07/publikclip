"""Rules PT2, PT3 and the post lane sentences of HG2 and HG3 (docs/INVARIANTS.md).

Real `loop.run` with real threads; stages are replaced or held. A stage of the pass is made slow either at its
progress note (HG3: the note names the running stage) or inside its own function. Waits are for events, with
generous limits. No network, no real browser.
"""
from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

import autoclip
from autoclip import db, fleet, janitor, loop, research, selfupdate, winprocess
from loopkit import (install_post_spy, loop_accounts, neutralize_stages, pick_campaign, seed_ready_clip,
                     utcnow)

# Taken at import: loopkit.neutralize_stages replaces time.sleep, the suite guard replaces Popen.
_SLEEP = time.sleep
_POPEN = subprocess.Popen
LIMIT = 30.0
POSTING = ("warmup_check", "post", "submit", "recheck")


def wait_for(cond, what, limit=LIMIT):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if cond():
            return
        _SLEEP(0.01)
    pytest.fail(f"never happened within {limit:.0f} s: {what}")


class Bot:
    """`loop.run` in a thread, with every progress note and every posting stage call recorded."""

    def __init__(self, env, monkeypatch):
        self.env = env
        self.mp = monkeypatch
        neutralize_stages(monkeypatch)
        monkeypatch.setattr(time, "sleep", _SLEEP)
        env.cfg.ensure_dirs()
        env.cfg.tick_seconds = 0.05
        monkeypatch.setattr(loop, "heavy_job", lambda *a, **k: "idle")
        monkeypatch.setattr(research, "run", lambda *a, **k: {})  # it only tries the blocked network
        self.lock = threading.Lock()
        self.notes: list[tuple[str, str, int]] = []  # (stage, lane, thread)
        self.calls: list[tuple[str, int, object, float]] = []  # (stage, thread, conn, start)
        self.ends: list[tuple[str, float]] = []
        self.inside = 0
        self.overlaps: list[str] = []
        self.hold: str | None = None  # a stage of the pass to hold at its note
        self.entered = threading.Event()
        self.release = threading.Event()
        self.delays: dict[str, float] = {}
        self.quit = threading.Event()
        self.thread: threading.Thread | None = None
        self.box: dict = {}
        real_note = selfupdate.note_progress

        def note(cfg, stage, now=None, lane=""):
            with self.lock:
                self.notes.append((stage, lane, threading.get_ident()))
            real_note(cfg, stage, now, lane=lane)
            if not lane:
                if stage in self.delays:
                    _SLEEP(self.delays[stage])
                if stage == self.hold:
                    self.entered.set()
                    self.release.wait(90)

        monkeypatch.setattr(selfupdate, "note_progress", note)
        pick_campaign(env)

    def fake(self, name, body=None):
        """Replace `loop.<name>_stage` with a recording stand-in running `body(conn)`."""
        def stage(conn, cfg, *a, **k):
            with self.lock:
                if self.inside:
                    self.overlaps.append(name)
                self.inside += 1
                self.calls.append((name, threading.get_ident(), conn, time.monotonic()))
            try:
                if body:
                    body(conn)
                return []
            finally:
                with self.lock:
                    self.inside -= 1
                    self.ends.append((name, time.monotonic()))

        self.mp.setattr(loop, f"{name}_stage", stage)

    def fake_all(self, **bodies):
        for name in ("post", "submit", "recheck"):
            self.fake(name, bodies.get(name))

    def count(self, name):
        with self.lock:
            return sum(1 for c in self.calls if c[0] == name)

    def noted(self, stage, lane=""):
        with self.lock:
            return sum(1 for s, ln, _ in self.notes if s == stage and ln == lane)

    def _sleep(self, seconds):
        if self.quit.wait(min(seconds, 0.02)):
            raise KeyboardInterrupt

    def start(self):
        def target():
            try:
                self.box["code"] = loop.run(self.env.cfg, sleep=self._sleep)
            except KeyboardInterrupt:
                self.box["code"] = "interrupted"
            except BaseException as exc:  # noqa: BLE001
                self.box["exc"] = repr(exc)

        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()
        return self

    def returned(self):
        return self.thread is not None and not self.thread.is_alive()

    def stop(self):
        self.quit.set()
        self.release.set()
        if self.thread:
            self.thread.join(60)
            assert not self.thread.is_alive(), "the bot did not stop"
        assert "exc" not in self.box, self.box.get("exc")


@pytest.fixture
def bot(make_env, monkeypatch):
    b = Bot(make_env(loop_accounts()), monkeypatch)
    yield b
    b.quit.set()
    b.release.set()
    if b.thread:
        b.thread.join(30)


def published(env):
    return env.rows("SELECT COUNT(*) FROM posts WHERE status='published'")[0][0]


# --------------------------------------------------------------------------- PT2: a slow stage delays no post

NOTED_STAGES = ("disk_guard", "update_check", "scout", "research_scheduling", "rule_links", "campaign_logos",
                "member_rules", "keepalive", "captions", "janitor", "track", "appeal", "rsi", "fleet_health")


def _due_post_goes_out(bot, tmp_path, entered, release):
    """The pass is held; only now a clip becomes ready. It must be posted while the pass is still held."""
    env = bot.env
    spy = install_post_spy(bot.mp)
    bot.start()
    assert entered.wait(LIMIT), "the slow stage never ran, so the test proves nothing"
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42pt2")
    seed_ready_clip(env, path=video)
    wait_for(lambda: published(env) >= 1, "the due post went out while the stage was still running")
    assert not release.is_set()
    assert len(spy.uploads_of(video)) == 1


@pytest.mark.parametrize("stage", NOTED_STAGES)
def test_PT2_a_due_post_goes_out_while_the_pass_is_held_at_a_stage(bot, tmp_path, stage):
    bot.hold = stage
    _due_post_goes_out(bot, tmp_path, bot.entered, bot.release)
    bot.stop()


def _scout():
    from autoclip import scout
    return scout


def _track():
    from autoclip import track
    return track


SLOW_FUNCTIONS = {
    "scout": (_scout, "run", []),
    "track": (_track, "run", []),
    "sweep": (lambda: janitor, "sweep", {"deleted": [], "freed_bytes": 0, "errors": []}),
    "report": (lambda: fleet, "write_fleet_health", {"ok": True}),
    "update_check": (lambda: selfupdate, "check_for_update", []),
    "rule_pages": (lambda: loop, "refresh_rule_links", 0),
    "member_pages": (lambda: loop, "refresh_member_rules", 0),
    "rendering": (lambda: loop, "heavy_job", "idle"),
}


@pytest.mark.parametrize("kind", sorted(SLOW_FUNCTIONS))
def test_PT2_a_due_post_goes_out_while_slow_work_runs(bot, tmp_path, kind):
    module, name, result = SLOW_FUNCTIONS[kind]

    def slow(*a, **k):
        bot.entered.set()
        bot.release.wait(90)
        return result

    bot.mp.setattr(module(), name, slow)
    _due_post_goes_out(bot, tmp_path, bot.entered, bot.release)
    bot.stop()


@pytest.mark.parametrize("length", [0.0, 0.4])
def test_PT2_the_next_lane_pass_starts_in_time(bot, length):
    bot.hold = "scout"
    bot.fake_all(post=lambda conn: _SLEEP(length))
    bot.start()
    assert bot.entered.wait(LIMIT)
    have = bot.count("post")
    wait_for(lambda: bot.count("post") >= have + 4, "four more lane passes while the pass is held")
    bot.stop()
    starts = [c[3] for c in bot.calls if c[0] == "post"]
    ends = [t for n, t in bot.ends if n == "post"]
    gaps = [s - e for e, s in zip(ends, starts[1:])]
    allowed = max(bot.env.cfg.tick_seconds, min(300.0, 3 * (length + 0.5)))
    assert max(gaps) <= allowed + 5.0, gaps  # 5 s of slack for a busy machine


def test_PT2_posting_runs_only_on_one_lane_thread_with_its_own_connection(bot):
    tick_conns = []
    real_tick = loop.tick

    def spy_tick(conn, *a, **k):
        tick_conns.append((conn, threading.get_ident()))
        return real_tick(conn, *a, **k)

    bot.mp.setattr(loop, "tick", spy_tick)
    bot.fake_all()
    bot.start()
    wait_for(lambda: len(tick_conns) >= 4 and bot.count("recheck") >= 4, "several passes of both")
    bot.stop()
    tick_threads = {t for _, t in tick_conns}
    lane_threads = {c[1] for c in bot.calls}
    assert len(lane_threads) == 1 and not lane_threads & tick_threads, (lane_threads, tick_threads)
    assert not {id(c[2]) for c in bot.calls} & {id(c) for c, _ in tick_conns}, "the lane shares the pass's connection"
    in_pass = sorted({s for s, lane, _ in bot.notes if not lane} & set(POSTING))
    assert not in_pass, f"the pass ran posting stages itself: {in_pass}"
    for stage in POSTING:
        assert bot.noted(stage, "post") >= 1, f"the lane never ran {stage}"


def test_HG3_the_lane_note_names_its_stage_while_it_runs_and_is_idle_after(bot):
    seen = []

    def look(name, crash):
        def body(conn):
            mine = threading.get_ident()
            with bot.lock:
                last = [s for s, lane, t in bot.notes if lane == "post" and t == mine][-1:]
            seen.append((name, last))
            if crash:
                raise RuntimeError(f"{name} broke")
        return body

    bot.fake_all(post=look("post", True), submit=look("submit", False), recheck=look("recheck", False))
    bot.start()
    wait_for(lambda: len(seen) >= 9, "three lane passes")
    bot.stop()
    assert all(last == [name] for name, last in seen), seen
    lane = [s for s, ln, _ in bot.notes if ln == "post"]
    for i, stage in enumerate(lane[:-1]):
        if stage != "idle":
            assert lane[i + 1] == "idle", lane[max(0, i - 2):i + 3]
    assert lane[-1] == "idle", lane[-4:]


@pytest.fixture
def lane_env(make_env):
    return make_env(loop_accounts())


@seed(20261230)
@settings(max_examples=8, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(post=st.sampled_from([0.0, 0.01, 0.08]), submit=st.sampled_from([0.0, 0.03]),
       recheck=st.sampled_from([0.0, 0.03]),
       delays=st.dictionaries(st.sampled_from(["scout", "captions", "janitor", "track", "rsi"]),
                              st.sampled_from([0.01, 0.05, 0.15]), max_size=3),
       tick_seconds=st.sampled_from([0.01, 0.05]))
def test_PT2_property_never_two_posting_stages_at_once(lane_env, monkeypatch, post, submit, recheck, delays,
                                                       tick_seconds):
    with monkeypatch.context() as mp:
        bot = Bot(lane_env, mp)
        bot.env.cfg.tick_seconds = tick_seconds
        bot.delays = delays
        bot.fake_all(post=lambda c: _SLEEP(post), submit=lambda c: _SLEEP(submit),
                     recheck=lambda c: _SLEEP(recheck))
        bot.start()
        try:
            wait_for(lambda: bot.count("submit") >= 4 and bot.noted("janitor") >= 2, "both sides ran")
        finally:
            bot.stop()
        assert not bot.overlaps, bot.overlaps
        assert len({c[1] for c in bot.calls}) == 1, "posting stages ran on more than one thread"
        assert not [s for s, lane, _ in bot.notes if not lane and s in POSTING], "the pass ran a posting stage"


# --------------------------------------------------------------------------- PT2: a crash does not end posting

@pytest.mark.parametrize("broken", ["post", "submit", "recheck"])
def test_PT2_a_crash_in_one_lane_pass_does_not_end_posting(bot, broken):
    state = {"n": 0, "usable": 0}

    def crash(conn):
        state["n"] += 1
        if state["n"] <= 2:
            raise RuntimeError(f"{broken} broke")

    def post(conn):
        if broken == "post":
            crash(conn)
        conn.execute("SELECT COUNT(*) FROM kv").fetchone()  # the next pass needs a working connection
        state["usable"] += 1

    bot.fake_all(**{"post": post, **({} if broken == "post" else {broken: crash})})
    bot.start()
    wait_for(lambda: state["usable"] >= 6, f"posting goes on with a working connection after {broken} raised")
    assert not bot.returned(), bot.box
    bot.stop()


def _database_error_run(bot):
    state = {"n": 0, "outside": None, "after": None}
    env = bot.env

    def post(conn):
        state["n"] += 1
        if state["n"] == 1:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('pt:half', '1')")  # never committed
            raise sqlite3.OperationalError("disk I/O error")
        if state["n"] == 2:
            other = db.connect(env.cfg, timeout_s=5)
            try:
                other.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('pt:outside', '1')")
                other.commit()
                state["outside"] = "ok"
            except sqlite3.Error as exc:
                state["outside"] = repr(exc)
            finally:
                other.close()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('pt:after', '1')")
                conn.commit()
                state["after"] = "ok"
            except sqlite3.Error as exc:
                state["after"] = repr(exc)

    bot.fake_all(post=post)
    bot.start()
    wait_for(lambda: state["n"] >= 3, "two more lane passes after the database error")
    bot.stop()
    return (state["outside"], state["after"]), {r[0] for r in env.rows("SELECT key FROM kv WHERE key LIKE 'pt:%'")}


def test_PT2_a_database_error_does_not_leave_the_next_pass_broken(bot):
    state, keys = _database_error_run(bot)
    assert state == ("ok", "ok"), state
    assert {"pt:outside", "pt:after"} <= keys, keys


def test_PT2_a_failed_pass_keeps_rows_already_written(bot):
    _, keys = _database_error_run(bot)
    assert "pt:half" in keys, keys


# --------------------------------------------------------------------------- PT2: updates

def _update_when(bot, flag):
    """New code appears when `flag` is set. Returns the event set once the bot has been told."""
    told = threading.Event()

    def check(*a, **k):
        if not flag.is_set():
            return []
        told.set()
        return ["repo"]

    bot.mp.setattr(selfupdate, "check_for_update", check)
    return told


@pytest.mark.parametrize("busy", ["post", "submit"])
def test_PT2_an_update_waits_for_a_running_upload_and_leaves_soon_after(bot, busy):
    uploading, done, new_code = threading.Event(), threading.Event(), threading.Event()
    state = {"n": 0, "finished": False}

    def upload(conn):
        state["n"] += 1
        if state["n"] == 1:
            uploading.set()
            done.wait(90)
            state["finished"] = True

    bot.fake_all(**{busy: upload})
    told = _update_when(bot, new_code)
    bot.start()
    try:
        assert uploading.wait(LIMIT)
        new_code.set()
        assert told.wait(LIMIT), "the update was never seen"
        bot.thread.join(2.0)
        assert not bot.returned(), f"the worker left during an upload: {bot.box}"
    finally:
        done.set()
    bot.thread.join(LIMIT)
    assert bot.returned(), "the worker did not leave after the upload"
    assert bot.box.get("code") == selfupdate.UPDATE_EXIT and state["finished"], (bot.box, state)
    calls = len(bot.calls)
    _SLEEP(0.5)
    assert len(bot.calls) == calls, "the lane went on posting after the worker left"


def test_PT2_posting_goes_on_while_an_update_waits_for_a_long_job(bot):
    job, finish, new_code = threading.Event(), threading.Event(), threading.Event()

    def render(*a, **k):
        job.set()
        finish.wait(90)
        return "clip"

    bot.mp.setattr(loop, "heavy_job", render)
    bot.fake_all()
    told = _update_when(bot, new_code)
    bot.start()
    try:
        assert job.wait(LIMIT), "the long job never started"
        new_code.set()
        assert told.wait(LIMIT), "the update was never seen"
        posts = bot.count("post")
        wait_for(lambda: bot.count("post") >= posts + 5, "posting goes on while the update waits")
        assert not bot.returned(), bot.box
    finally:
        finish.set()
    bot.thread.join(LIMIT)
    assert bot.returned() and bot.box.get("code") == selfupdate.UPDATE_EXIT, bot.box


# --------------------------------------------------------------------------- PT2: stop

def test_PT2_stopping_ends_the_lane_and_leaves_no_half_written_row(bot):
    mid = threading.Event()
    lane = []

    def post(conn):
        lane.append(threading.current_thread())
        n = len(lane)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES (?, '1')", (f"pt:a:{n}",))
        mid.set()
        _SLEEP(1.0)
        conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES (?, '1')", (f"pt:b:{n}",))
        conn.commit()

    bot.fake_all(post=post)
    bot.start()
    assert mid.wait(LIMIT)
    bot.stop()
    assert lane[0] is not bot.thread
    lane[0].join(0.2)  # the bot has returned: a one second pass must have been waited for
    assert not lane[0].is_alive(), "the posting thread outlived the bot"
    posts = bot.count("post")
    _SLEEP(0.5)
    assert bot.count("post") == posts
    keys = {r[0] for r in bot.env.rows("SELECT key FROM kv WHERE key LIKE 'pt:%'")}
    a = {k.split(":")[2] for k in keys if k.startswith("pt:a:")}
    b = {k.split(":")[2] for k in keys if k.startswith("pt:b:")}
    assert a == b and "1" in a, f"a pass was cut in half: {sorted(keys)}"


# --------------------------------------------------------------------------- LT1 / PT2: single and bounded runs

@pytest.mark.parametrize("kw", [{"once": True}, {"max_ticks": 3}], ids=["once", "bounded"])
def test_PT2_a_single_or_bounded_run_does_everything_in_turn(bot, kw):
    bot.fake_all(post=lambda c: _SLEEP(0.05), submit=lambda c: _SLEEP(0.05))
    assert loop.run(bot.env.cfg, sleep=lambda _s: None, **kw) == 0
    me = threading.get_ident()
    ticks = 1 if kw.get("once") else 3
    assert bot.count("post") == ticks and bot.count("submit") == ticks, bot.calls
    assert {c[1] for c in bot.calls} == {me}, "a posting stage ran off the calling thread"
    assert not [n for n in bot.notes if n[1] == "post"], "a post lane ran in a single or bounded run"
    order = [s for s, lane, _ in bot.notes if s != "idle"]
    assert order.index("post") < order.index("submit") < order.index("janitor"), order
    assert order.index("submit") < order.index("fleet_health"), order
    assert set(POSTING) <= set(order), order
    calls = len(bot.calls)
    _SLEEP(0.3)
    assert len(bot.calls) == calls


# --------------------------------------------------------------------------- HG2 with two notes

HOUR = 3600
LONG = ("post", "submit", "scout", "track", "janitor", "fleet_health")
STARTED = 1_000_000.0


def limit_of(stage):
    return 2 * HOUR if stage in LONG else HOUR


def _hung(cfg, tick, lane, now):
    for path in cfg.logs_dir.glob("loop-progress*"):
        path.unlink()
    if tick:
        selfupdate.note_progress(cfg, tick[0], now=tick[1])
    if lane:
        selfupdate.note_progress(cfg, lane[0], now=lane[1], lane="post")
    return selfupdate.hung_stage(cfg, STARTED, now)


@pytest.fixture
def cfg(make_env):
    env = make_env()
    env.cfg.ensure_dirs()
    return env.cfg


def test_HG2_a_moving_pass_never_hides_a_stuck_lane(cfg):
    now = STARTED + 10 * HOUR
    for stage in POSTING:
        got = _hung(cfg, ("scout", now - 1), (stage, now - limit_of(stage) - 1), now)
        assert got and stage in got, (stage, got)
        assert _hung(cfg, ("scout", now - 1), (stage, now - limit_of(stage)), now) is None, stage


def test_HG2_a_moving_lane_never_hides_a_stuck_pass(cfg):
    now = STARTED + 10 * HOUR
    for stage in ("scout", "captions", "janitor", "update_check"):
        got = _hung(cfg, (stage, now - limit_of(stage) - 1), ("post", now - 1), now)
        assert got and stage in got, (stage, got)


def test_HG2_no_lane_note_means_no_lane(cfg):
    now = STARTED + 10 * HOUR
    assert _hung(cfg, ("idle", now - 1), None, now) is None


def test_HG2_a_lane_note_from_before_a_wake_counts_from_the_wake(cfg):
    for stage in POSTING:
        then = STARTED + limit_of(stage)
        assert _hung(cfg, ("idle", then - 1), (stage, STARTED - 9 * HOUR), then) is None, stage
        now = STARTED + limit_of(stage) + 1
        got = _hung(cfg, ("idle", now - 1), (stage, STARTED - 9 * HOUR), now)
        assert got and stage in got, (stage, got)


CHILD = r'''
import sys, time
from autoclip import config, selfupdate
cfg = config.load()
mode = sys.argv[1]
if mode == "lane_stuck":
    selfupdate.note_progress(cfg, "track", lane="post")
end = time.time() + (60 if mode == "lane_stuck" else 5)
while time.time() < end:
    selfupdate.note_progress(cfg, "zz_tick")
    time.sleep(0.1)
sys.exit(7)
'''


@pytest.fixture
def supervised(cfg, monkeypatch, guards, tmp_path):
    """The real supervisor on a real child. The lane notes name long steps, whose limit is short here. The other
    limit covers the worker's start-up, which takes many seconds on a loaded computer."""
    monkeypatch.setattr(subprocess, "Popen", _POPEN)
    monkeypatch.setenv("PYTHONPATH", str(Path(autoclip.__file__).resolve().parents[1]))
    monkeypatch.setattr(selfupdate, "HANG_LIMIT_S", 60.0)
    monkeypatch.setattr(selfupdate, "HANG_LIMIT_LONG_S", 3.0)
    monkeypatch.setattr(selfupdate, "WATCH_EVERY_S", 0.2)
    script = tmp_path / "child.py"
    script.write_text(CHILD, encoding="utf-8")
    return lambda mode: selfupdate.watched_spawn(cfg)([sys.executable, str(script), mode])


def test_HG2_the_supervisor_ignores_the_lane_note_of_an_earlier_worker(cfg, supervised):
    selfupdate.note_progress(cfg, "post", now=time.time() - 10 * HOUR, lane="post")
    assert supervised("no_lane") == 7, "a worker with no lane was stopped for an earlier worker's lane note"


def test_HG2_the_supervisor_replaces_a_worker_whose_lane_is_stuck_while_the_pass_moves(cfg, supervised):
    assert supervised("lane_stuck") == selfupdate.UPDATE_EXIT


def note_of(stages):
    return st.one_of(st.none(), st.tuples(
        st.sampled_from(stages),
        st.sampled_from([-9 * HOUR, -1, 0, 1, HOUR, 3 * HOUR]),  # written this long after the worker's start
        st.sampled_from([0, HOUR, HOUR + 1, 2 * HOUR, 2 * HOUR + 1])))  # its age now


@seed(20261230)
@settings(max_examples=250, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(tick=note_of(["idle", "scout", "captions", "janitor"]), lane=note_of(["idle", *POSTING]),
       age=st.sampled_from([1, HOUR, HOUR + 1, 2 * HOUR + 1, 6 * HOUR]))
def test_HG2_property_each_note_is_judged_by_itself(cfg, tick, lane, age):
    now = STARTED + age + 3 * HOUR

    def placed(note):
        if not note:
            return None
        stage, offset, old = note
        # before the start (before a wake), or `old` seconds ago and never before the start
        at = STARTED + offset if offset < 0 else max(STARTED, now - old)
        return stage, at

    t, ln = placed(tick), placed(lane)
    # time before the start of the worker (or the last wake) never counts
    stage, at = t if t else ("startup", STARTED)
    stuck = {stage} if now - max(at, STARTED) > limit_of(stage) else set()
    if ln and now - max(ln[1], STARTED) > limit_of(ln[0]):
        stuck.add(ln[0])
    got = _hung(cfg, t, ln, now)
    if not stuck:
        assert got is None, (t, ln, now, got)
    else:
        assert got is not None and any(s in got for s in stuck), (t, ln, now, got, stuck)


# --------------------------------------------------------------------------- PT3

@pytest.mark.skipif(sys.platform == "win32", reason="off Windows")
def test_PT3_off_windows_normal_priority_does_nothing_and_does_not_raise(guards):
    nice = os.getpriority(os.PRIO_PROCESS, 0)
    assert winprocess.normal_priority() is None
    assert winprocess.normal_priority() is None
    assert os.getpriority(os.PRIO_PROCESS, 0) == nice


WIN_HELPER = r'''
import ctypes, json, subprocess, sys
from ctypes import wintypes
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
nt = ctypes.WinDLL("ntdll")
k32.GetCurrentProcess.restype = wintypes.HANDLE
k32.GetPriorityClass.argtypes = [wintypes.HANDLE]
k32.GetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
k32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
nt.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
                                         ctypes.c_void_p]
nt.NtSetInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG]

def read():
    h = k32.GetCurrentProcess()
    io, mem = wintypes.ULONG(99), wintypes.ULONG(99)
    nt.NtQueryInformationProcess(h, 33, ctypes.byref(io), 4, None)
    k32.GetProcessInformation(h, 0, ctypes.byref(mem), 4)
    return [k32.GetPriorityClass(h), io.value, mem.value]

if sys.argv[1] == "child":
    print(json.dumps(read()))
else:
    h = k32.GetCurrentProcess()
    low = wintypes.ULONG(1)
    nt.NtSetInformationProcess(h, 33, ctypes.byref(low), 4)
    k32.SetProcessInformation(h, 0, ctypes.byref(low), 4)
    before = read()
    from autoclip import winprocess
    winprocess.normal_priority()
    child = subprocess.run([sys.executable, __file__, "child"], capture_output=True, text=True, timeout=30)
    print(json.dumps({"before": before, "after": read(), "child": json.loads(child.stdout)}))
'''


@pytest.mark.skipif(sys.platform != "win32", reason="Windows priorities")
def test_PT3_a_low_priority_process_and_its_child_get_normal_priority(monkeypatch, guards, tmp_path):
    import json

    monkeypatch.setattr(subprocess, "Popen", _POPEN)
    helper = tmp_path / "prio.py"
    helper.write_text(WIN_HELPER, encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=str(Path(autoclip.__file__).resolve().parents[1]))
    proc = _POPEN([sys.executable, str(helper), "parent"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                  text=True, env=env, creationflags=subprocess.IDLE_PRIORITY_CLASS)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, err
    got = json.loads(out.strip().splitlines()[-1])
    assert got["before"] == [subprocess.IDLE_PRIORITY_CLASS, 1, 1], f"the process did not start low: {got}"
    normal = [subprocess.NORMAL_PRIORITY_CLASS, 2, 5]  # CPU class, I/O priority, memory priority
    assert got["after"] == normal and got["child"] == normal, got


@pytest.mark.parametrize("task,script", [("autoclip-loop", "setup.ps1"), ("autoclip-remote", "install-remote.ps1")])
def test_PT3_the_scheduled_task_is_registered_with_priority_5(task, script):
    path = Path(__file__).resolve().parents[1] / "scripts" / "windows" / script
    text = path.read_text(encoding="utf-8-sig")
    text = re.sub(r"<#.*?#>", "", text, flags=re.S)
    text = re.sub(r"`[ \t]*\r?\n", " ", text)  # join continued lines
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    registers = [i for i, ln in enumerate(lines)
                 if "Register-ScheduledTask" in ln and re.search(rf"-TaskName\s+[\"']?{task}[\"']?(\s|$)", ln)]
    assert registers, f"{script} no longer registers {task}"
    for i in registers:
        var = re.search(r"-Settings\s+(\$\w+)", lines[i])
        assert var, lines[i]
        made = [ln for ln in lines[:i] if re.match(rf"\s*{re.escape(var.group(1))}\s*=\s*New-ScheduledTaskSettingsSet\b", ln)]
        assert made and re.search(r"-Priority\s+5\b", made[-1]), made[-1:] or lines[i]
