"""The restart guard (rule W4 of ROUND-SPEC.md, round 3). Written from the spec only.

W4: sync-restart.ps1 writes <AUTOCLIP_HOME>/sync-restart.guard holding its own process id, its start time (ISO) and an
expiry 15 minutes ahead, and removes it as its last step. While a guard exists whose expiry is in the future AND whose
process (same id and start time) is alive, `autoclip remote tick` does nothing that touches the environment or the
tasks and returns at once with the info event "remote tick skipped, dependency restart in progress". A guard that is
expired or whose process is gone is ignored and deleted.

    guard_active  <=>  guard exists and now < expiry and alive(pid, start)
    remote tick acts  <=>  not guard_active

Public names: selfupdate.restart_guard_active(cfg, now=None, alive=None) -> bool (alive(pid, start_iso) -> bool is
injectable), the guard path cfg.home / "sync-restart.guard", remote.tick, remote.cmd_remote_tick.

GAP IN THE SPEC: the layout of the guard file's text is not given (only that it holds the process id, the start time and
the expiry). The script and the reader agree on it, so the tests do not guess one: `encoder(env)` offers the reader a
list of plausible layouts (JSON with several key spellings, key=value lines, bare separated fields) and keeps the first
one that makes `restart_guard_active(cfg, now, alive=lambda *_: True)` answer True for a guard that expires in the
future. Only that choice depends on the layout; every assertion after it is about the W4 formula. If no layout is
accepted the first test says so.

The tick is driven through the remote desk of test_remote.py (fake git, runner, loop_alive, start_loop, publish) and
through cmd_remote_tick with subprocess blocked. The "guard is active" side of the tick uses the public predicate
replaced by a constant, so the tick tests do not need a real process behind a guard.
"""
from __future__ import annotations

import argparse
import itertools
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from loopkit import _patch_everywhere
from test_remote import cmd, desk  # noqa: F401  (desk is a pytest fixture defined there)
from test_selfupdate import log_records

_SETTINGS = dict(derandomize=True, deadline=None, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

NOW = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
PID = 4242
START = "2026-12-16T09:58:00+00:00"
SKIP_EVENT = "remote tick skipped, dependency restart in progress"
DEAD_PID = 999_999  # above every pid macOS and Linux hand out by default


@pytest.fixture
def env(make_env):
    return make_env()


def guard_path(env) -> Path:
    return env.cfg.home / "sync-restart.guard"


def iso(when: datetime) -> str:
    return when.isoformat()


# ----------------------------------------------------------------------------------------------------------------
# finding the layout the reader accepts (see the module docstring)
# ----------------------------------------------------------------------------------------------------------------
_PID_KEYS = ("pid", "id", "process_id", "processId", "ProcessId", "Pid")
_START_KEYS = ("start", "started", "start_time", "started_at", "start_iso", "StartTime", "startTime", "Start", "Started")
_EXP_KEYS = ("expiry", "expires", "expires_at", "expire", "until", "expiry_time", "expiresAt", "Expiry", "Expires",
             "expiry_iso", "expires_iso")


def _layouts():
    for kp, ks, ke in itertools.product(_PID_KEYS, _START_KEYS, _EXP_KEYS):
        yield lambda pid, start, exp, kp=kp, ks=ks, ke=ke: json.dumps({kp: pid, ks: start, ke: exp})
    for kp, ks, ke in itertools.product(_PID_KEYS, _START_KEYS, _EXP_KEYS):
        yield lambda pid, start, exp, kp=kp, ks=ks, ke=ke: f"{kp}={pid}\n{ks}={start}\n{ke}={exp}\n"
    for kp, ks, ke in itertools.product(_PID_KEYS, _START_KEYS, _EXP_KEYS):
        yield lambda pid, start, exp, kp=kp, ks=ks, ke=ke: f"{kp}: {pid}\n{ks}: {start}\n{ke}: {exp}\n"
    for sep in ("\n", " ", ",", ";", "|", "\t"):
        yield lambda pid, start, exp, sep=sep: sep.join([str(pid), start, exp])
        yield lambda pid, start, exp, sep=sep: sep.join([str(pid), start, exp]) + "\n"


_FOUND: list = []


def encoder(env):
    """The first layout that the reader accepts for a live, unexpired guard (cached for the whole run)."""
    from autoclip import selfupdate

    if _FOUND:
        return _FOUND[0]
    p = guard_path(env)
    for enc in _layouts():
        p.write_text(enc(PID, START, iso(NOW + timedelta(minutes=10))))
        try:
            if selfupdate.restart_guard_active(env.cfg, now=NOW, alive=lambda *_a, **_k: True) is True:
                p.unlink(missing_ok=True)
                _FOUND.append(enc)
                return enc
        except Exception:
            pass
    p.unlink(missing_ok=True)
    pytest.fail("restart_guard_active accepted none of the guard layouts tried (JSON, key=value lines, bare separated "
                "fields): the layout of the guard text is not in the spec")


def write_guard(env, *, expiry: datetime, pid: int = PID, start: str = START, expiry_text: str | None = None) -> Path:
    p = guard_path(env)
    p.write_text(encoder(env)(pid, start, expiry_text if expiry_text is not None else iso(expiry)))
    return p


def active(env, **kw) -> bool:
    from autoclip import selfupdate

    return selfupdate.restart_guard_active(env.cfg, **kw)


def always(*_a, **_k) -> bool:
    return True


def never(*_a, **_k) -> bool:
    return False


# ================================================================================================================
# restart_guard_active
# ================================================================================================================
def test_W4_the_reader_accepts_a_guard_with_a_pid_a_start_time_and_a_future_expiry(env):
    encoder(env)  # fails with the explanation when the layout cannot be found


def test_W4_no_guard_file_means_no_guard(env):
    guard_path(env).unlink(missing_ok=True)
    encoder(env)
    guard_path(env).unlink(missing_ok=True)
    assert active(env, now=NOW, alive=always) is False


def test_W4_a_future_expiry_and_a_live_process_is_an_active_guard_and_the_file_stays(env):
    p = write_guard(env, expiry=NOW + timedelta(minutes=14))
    assert active(env, now=NOW, alive=always) is True
    assert p.exists(), "an active guard is left alone"


def test_W4_the_liveness_check_gets_the_process_id_and_the_start_time_from_the_guard(env):
    write_guard(env, expiry=NOW + timedelta(minutes=14), pid=PID, start=START)
    seen: list[tuple] = []

    def alive(pid, start_iso):
        seen.append((pid, start_iso))
        return True

    assert active(env, now=NOW, alive=alive) is True
    assert seen, "a guard that has not expired must ask whether its process is alive"
    pid, start = seen[0]
    assert int(pid) == PID
    assert str(start) == START or datetime.fromisoformat(str(start)) == datetime.fromisoformat(START), start


def test_W4_a_process_that_is_gone_makes_the_guard_stale_and_it_is_deleted(env):
    p = write_guard(env, expiry=NOW + timedelta(minutes=14))
    assert active(env, now=NOW, alive=never) is False
    assert not p.exists(), "a guard whose process is gone is ignored and deleted"


@pytest.mark.parametrize("past", [timedelta(0), timedelta(seconds=1), timedelta(minutes=5), timedelta(hours=3)])
def test_W4_an_expired_guard_is_ignored_and_deleted_even_when_the_process_is_alive(env, past):
    """now < expiry is strict: at the exact expiry the guard is over."""
    p = write_guard(env, expiry=NOW - past)
    assert active(env, now=NOW, alive=always) is False
    assert not p.exists()


def test_W4_one_second_before_the_expiry_is_still_active(env):
    p = write_guard(env, expiry=NOW + timedelta(seconds=1))
    assert active(env, now=NOW, alive=always) is True
    assert p.exists()


def test_W4_the_expiry_is_compared_as_an_instant_not_as_text(env):
    """The script writes local time with an offset; 12:00+02:00 is 10:00Z."""
    plus_two = timezone(timedelta(hours=2))
    p = write_guard(env, expiry=NOW, expiry_text=iso(datetime(2026, 12, 16, 12, 1, 0, tzinfo=plus_two)))
    assert active(env, now=NOW, alive=always) is True, "12:01+02:00 is 10:01Z, after now (10:00Z)"
    write_guard(env, expiry=NOW, expiry_text=iso(datetime(2026, 12, 16, 11, 59, 0, tzinfo=plus_two)))
    assert active(env, now=NOW, alive=always) is False, "11:59+02:00 is 09:59Z, before now"
    assert not p.exists()


def test_W4_without_now_the_clock_is_the_real_one(env):
    real = datetime.now(timezone.utc)
    write_guard(env, expiry=real + timedelta(hours=1))
    assert active(env, alive=always) is True
    write_guard(env, expiry=real - timedelta(hours=1))
    assert active(env, alive=always) is False


def test_W4_the_default_liveness_check_finds_no_process_with_an_unused_id(env):
    p = write_guard(env, expiry=NOW + timedelta(minutes=14), pid=DEAD_PID)
    assert active(env, now=NOW) is False
    assert not p.exists()


_OFFSETS = st.one_of(st.integers(-1200, 1200), st.sampled_from([-1, 0, 1]))


@settings(max_examples=60, **_SETTINGS)
@given(exists=st.booleans(), offset_s=_OFFSETS, process_alive=st.booleans())
def test_W4_property_active_iff_the_guard_exists_is_unexpired_and_its_process_is_alive(make_env, exists, offset_s, process_alive):
    """guard_active <=> exists and now < expiry and alive(pid, start); a guard that is not active is deleted."""
    env = make_env()
    p = guard_path(env)
    p.unlink(missing_ok=True)
    if exists:
        write_guard(env, expiry=NOW + timedelta(seconds=offset_s))
    want = exists and offset_s > 0 and process_alive
    got = active(env, now=NOW, alive=(always if process_alive else never))
    assert got is want, f"exists={exists} offset={offset_s}s alive={process_alive}"
    assert p.exists() == (exists and want), "a guard is kept exactly while it is active"


# ================================================================================================================
# the remote tick
# ================================================================================================================
def guard_predicate(monkeypatch, value: bool):
    from autoclip import selfupdate

    calls: list = []

    def fake(cfg, now=None, alive=None):
        calls.append(1)
        return value

    _patch_everywhere(monkeypatch, selfupdate.restart_guard_active, fake)
    return calls


def skip_events(env) -> list[dict]:
    return [r for r in log_records(env) if SKIP_EVENT in str(r.get("msg", "")).lower()]


def idle(desk) -> dict:
    """What a tick that touched nothing looks like: no command, no git, no loop start, no publish."""
    return dict(runner=list(desk.runner.calls), git=list(desk.git.calls), starts=desk.starter.calls,
                publish=list(desk.publish.calls))


def test_W4_control_without_a_guard_the_tick_pulls_runs_commands_and_starts_a_dead_loop(desk, monkeypatch):
    guard_predicate(monkeypatch, False)
    desk.alive.pids = []  # the loop is dead: the watchdog wants to start it
    desk.send(cmd("g1", "clean"))
    desk.tick()
    assert desk.runner.actions == ["clean"]
    assert desk.git.calls, "the tick pulls"
    assert desk.starter.calls == 1, "the watchdog starts the dead loop"
    assert skip_events(desk.env) == []


def test_W4_an_active_guard_makes_the_tick_do_nothing_and_log_the_info_event(desk, monkeypatch):
    guard_predicate(monkeypatch, True)
    desk.alive.pids = []
    desk.send(cmd("g1", "clean"), cmd("g2", "restart_loop"))
    desk.tick()
    got = idle(desk)
    assert got["runner"] == [], "no command is executed while the environment is being replaced"
    assert got["git"] == [], "no pull"
    assert got["starts"] == 0, "no watchdog start of autoclip-loop"
    assert got["publish"] == []
    ev = skip_events(desk.env)
    assert len(ev) == 1, ev
    assert str(ev[0].get("level", "")).lower() == "info" and not ev[0].get("notify_owner")


def test_W4_every_tick_during_the_guard_logs_one_skip_and_after_it_ends_the_next_tick_acts(desk, monkeypatch):
    from autoclip import selfupdate

    state = {"on": True}

    def fake(cfg, now=None, alive=None):
        return state["on"]

    _patch_everywhere(monkeypatch, selfupdate.restart_guard_active, fake)
    desk.send(cmd("g1", "clean"))
    for n in (1, 2, 3):
        desk.tick()
        assert len(skip_events(desk.env)) == n
    assert desk.runner.calls == []
    state["on"] = False
    desk.tick()
    assert desk.runner.actions == ["clean"], "the command that waited is run once the guard is gone"
    assert len(skip_events(desk.env)) == 3


def test_W4_the_cli_entry_returns_at_once_without_starting_any_process_while_the_guard_is_active(desk, monkeypatch):
    from autoclip import remote

    guard_predicate(monkeypatch, True)
    started: list = []

    def block(*a, **k):
        started.append((a, k))
        raise AssertionError(f"a process was started during the restart guard: {a!r}")

    monkeypatch.setattr(subprocess, "run", block)
    monkeypatch.setattr(subprocess, "Popen", block)
    rc = remote.cmd_remote_tick(desk.env.cfg, argparse.Namespace())
    assert rc == 0, "a skipped tick is not a failure"
    assert started == []
    assert len(skip_events(desk.env)) == 1


def test_W4_an_expired_guard_file_does_not_stop_the_tick_and_is_deleted(desk):
    p = write_guard(desk.env, expiry=datetime.now(timezone.utc) - timedelta(minutes=1))
    desk.send(cmd("g1", "clean"))
    desk.tick()
    assert desk.runner.actions == ["clean"]
    assert not p.exists()
    assert skip_events(desk.env) == []


def test_W4_a_guard_whose_process_is_gone_does_not_stop_the_tick_and_is_deleted(desk):
    p = write_guard(desk.env, expiry=datetime.now(timezone.utc) + timedelta(minutes=10), pid=DEAD_PID)
    desk.send(cmd("g1", "clean"))
    desk.tick()
    assert desk.runner.actions == ["clean"], "a stale guard must not block the remote desk for 15 minutes"
    assert not p.exists()
    assert skip_events(desk.env) == []


@settings(max_examples=20, **_SETTINGS)
@given(guard=st.booleans(), n_commands=st.integers(0, 3), loop_dead=st.booleans())
def test_W4_property_the_tick_acts_iff_the_guard_is_not_active(make_env, tmp_path_factory, monkeypatch, guard, n_commands, loop_dead):
    from test_remote import Desk

    env = make_env()
    desk_ = Desk(env, tmp_path_factory.mktemp("w4"), monkeypatch)
    guard_predicate(monkeypatch, guard)
    desk_.alive.pids = [] if loop_dead else [4242]
    desk_.send(*[cmd(f"p{i}", "clean") for i in range(n_commands)])
    before = len(skip_events(env))
    desk_.tick()
    acted = bool(desk_.runner.calls) or bool(desk_.git.calls) or desk_.starter.calls > 0
    assert acted is (not guard), f"guard={guard} commands={n_commands} loop_dead={loop_dead}"
    assert len(skip_events(env)) - before == (1 if guard else 0)
    if guard:
        assert not desk_.runner.calls and not desk_.git.calls and desk_.starter.calls == 0
