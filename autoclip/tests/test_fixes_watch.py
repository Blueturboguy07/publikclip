"""`autoclip fixes watch [--interval S] [--once] [--max-attempts-per-hour N]`.

Written from the contract only (never from the watch implementation).

Real git on temp repos and a temp bare remote; the coding agent and the test suite are the fakes from
selfimprovekit. The CLI is driven through `autoclip.cli.main`. Sleeping goes through `cli_fixes._sleep` and the
rate-limit clock through `cli_fixes._now`; both are replaced here so no test really waits, and a watch that would
run forever is stopped by a fake sleep that raises KeyboardInterrupt after N calls.
"""
from __future__ import annotations

import importlib
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from selfimprovekit import (AGENT_EDIT, EM_DASH, GREEN, NOW, RED, FakeAgent, FakeTests, FixWorld, needs_you_text,
                            sig_row)

T0 = NOW + timedelta(hours=1)
DEFAULT_INTERVAL = 300
MESSAGES = [f"could not find the {w} button on the inbox" for w in ("Reply", "Share", "Next", "Send", "Post")]

# `<sig> <status> branch=<b> tests="<summary>" pushed=<0 or 1>`
RESULT = re.compile(r'^(?P<sig>[0-9a-f]+) (?P<status>\S+) branch=(?P<branch>\S+) tests="(?P<tests>[^"]*)" '
                    r'pushed=(?P<pushed>[01])$')


# ---------------------------------------------------------------------------------------------------------
# harness
# ---------------------------------------------------------------------------------------------------------
class Clock:
    """The fake `_now`: a zero-arg function returning an aware datetime that only moves when told to."""

    def __init__(self, start: datetime = T0):
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


class Sleeper:
    """The fake `_sleep`. Records every duration, moves the fake clock (by `steps[i]` seconds when given, else by the
    duration slept), runs `hooks[i]` (1-based sleep number), and raises KeyboardInterrupt on sleep number
    `stop_after` (the way the owner stops an endless watch)."""

    def __init__(self, clock: Clock, *, stop_after: int = 50, steps=None, hooks=None):
        self.clock, self.stop_after = clock, stop_after
        self.steps, self.hooks = list(steps or []), dict(hooks or {})
        self.calls: list[float] = []

    def __call__(self, seconds) -> None:
        self.calls.append(seconds)
        n = len(self.calls)
        self.clock.advance(self.steps[n - 1] if n <= len(self.steps) else seconds)
        if n in self.hooks:
            self.hooks[n]()
        if n >= self.stop_after:
            raise KeyboardInterrupt


class PerSigTests:
    """TestRunner. For a signature in `bad` (None means every signature) the first test run of each attempt, the one on
    the patched tree, is red and the second, the baseline on the clean base, is green: the attempt ends `tests_failed`.
    Every other signature is green. The signature is read from the work directory (`fixes/work/<sig>`, `<sig>-base`)."""

    __test__ = False

    def __init__(self, bad=None):
        self.bad = None if bad is None else set(bad)
        self.n: dict[str, int] = {}

    def run(self, cmd, cwd, timeout_s):
        parts = Path(cwd).parts  # .../fixes/work/<sig>[-base]/<test_cwd>
        sig = parts[parts.index("work") + 1].removesuffix("-base")
        self.n[sig] = self.n.get(sig, 0) + 1
        if (self.bad is None or sig in self.bad) and self.n[sig] % 2 == 1:
            return RED
        return GREEN


def cli(env, capsys, *args):
    from autoclip import cli as climod

    try:
        code = climod.main(["--home", str(env.home), *args])
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr()
    return (0 if code is None else code), out.out, out.err


@pytest.fixture(autouse=True)
def not_in_loop(monkeypatch):
    monkeypatch.delenv("AUTOCLIP_IN_LOOP", raising=False)


@pytest.fixture
def fixer():
    return importlib.import_module("autoclip.fixer")


@pytest.fixture
def world(tmp_path, make_env, monkeypatch, fixer):
    """Factory: world(tests=None, **selfheal_settings) -> a FixWorld whose settings are also written into
    accounts.yaml (the CLI loads its own config from the home) and whose `fixer.run` is wrapped so the real fixer runs
    with the fake agent, the real-git runner and the fake test suite. `fw.probe` counts the fixer calls."""

    def _make(tests=None, agent=None, raise_on=(), **settings):
        fw = FixWorld(tmp_path, make_env(), **settings)
        path = fw.env.home / "accounts.yaml"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["settings"] = {**(data.get("settings") or {}), **fw.cfg.settings}
        path.write_text(json.dumps(data), encoding="utf-8")
        probe = SimpleNamespace(calls=0, agent=agent or FakeAgent(AGENT_EDIT),
                                tests=tests if tests is not None else FakeTests(GREEN))
        real = fixer.run

        def wrapped(conn, cfg, **kw):
            probe.calls += 1
            if probe.calls > 200:  # a runaway watch must not hang the suite
                raise KeyboardInterrupt
            if probe.calls in raise_on:
                raise RuntimeError("boom from the fixer")
            kw.update(agent=probe.agent, git=fw.git, tests=probe.tests)
            return real(conn, cfg, **kw)

        monkeypatch.setattr(fixer, "run", wrapped)
        fw.probe = probe
        return fw

    return _make


@pytest.fixture
def watch(capsys, monkeypatch):
    """watch(env, *args, stop_after=50, steps=None, hooks=None, clock=None) -> Result(code, out, err, sleeps, clock)."""
    from autoclip import cli_fixes

    def _watch(env, *args, stop_after=50, steps=None, hooks=None, clock=None):
        clock = clock or Clock()
        sleeper = Sleeper(clock, stop_after=stop_after, steps=steps, hooks=hooks)
        monkeypatch.setattr(cli_fixes, "_sleep", sleeper)
        monkeypatch.setattr(cli_fixes, "_now", clock)
        code, out, err = cli(env, capsys, "fixes", "watch", *args)
        return SimpleNamespace(code=code, out=out, err=err, sleeps=sleeper.calls, clock=clock)

    return _watch


def result_lines(out: str) -> list[dict]:
    return [m.groupdict() for m in (RESULT.match(l.strip()) for l in out.splitlines()) if m]


def ready_notices(fw, sig: str) -> list[str]:
    return [l for l in needs_you_text(fw.cfg).splitlines() if f"self-fix ready for {sig}" in l]


def attempt_count(fw) -> int:
    return fw.conn.execute("SELECT COUNT(*) FROM fix_attempts").fetchone()[0]


def selfheal_errors(cfg) -> list[dict]:
    p = cfg.logs_dir / "selfheal.jsonl"
    if not p.exists():
        return []
    recs = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
    return [r for r in recs if r.get("level") == "error" and r.get("stage", "selfheal") == "selfheal"]


# ---------------------------------------------------------------------------------------------------------
# no candidates, interval, once, interrupt
# ---------------------------------------------------------------------------------------------------------
def test_with_nothing_to_fix_each_cycle_says_no_candidates_and_sleeps_the_default_300_seconds(make_env, watch):
    env = make_env()
    res = watch(env, stop_after=3)
    assert res.code == 0
    assert res.out.count("no candidates") == 3
    assert res.sleeps == [DEFAULT_INTERVAL] * 3


@pytest.mark.parametrize("given", [0, 1, 10, 29])
def test_an_interval_under_30_is_raised_to_30(make_env, watch, given):
    res = watch(make_env(), "--interval", str(given), stop_after=2)
    assert res.code == 0 and res.sleeps == [30, 30]


@pytest.mark.parametrize("given", [30, 31, 45, 900])
def test_an_interval_of_30_or_more_is_used_as_given(make_env, watch, given):
    res = watch(make_env(), "--interval", str(given), stop_after=2)
    assert res.code == 0 and res.sleeps == [given, given]


def test_once_runs_exactly_one_cycle_without_sleeping_and_exits_zero(make_env, watch):
    res = watch(make_env(), "--once")
    assert res.code == 0 and res.sleeps == []
    assert res.out.count("no candidates") == 1


def test_the_owner_stopping_the_watch_with_ctrl_c_exits_zero_without_a_traceback(make_env, watch):
    res = watch(make_env(), stop_after=1)
    assert res.code == 0
    assert "Traceback" not in res.err and "KeyboardInterrupt" not in res.err + res.out


# ---------------------------------------------------------------------------------------------------------
# one cycle with a candidate: result line, notification, never promotes
# ---------------------------------------------------------------------------------------------------------
def test_a_ready_candidate_prints_one_result_line_in_the_fixes_run_format(world, watch):
    fw = world()
    sig = fw.mute()
    res = watch(fw.env, "--once")
    assert res.code == 0
    (line,) = result_lines(res.out)
    assert line["sig"] == sig and line["status"] == "ready" and line["branch"] == f"fix/{sig}"
    assert line["tests"] == "412 passed in 91.3s" and line["pushed"] == "1"
    assert "no candidates" not in res.out and EM_DASH not in res.out
    assert sig_row(fw.conn, sig)["status"] == "ready"


def test_the_watch_line_has_the_same_shape_as_the_line_fixes_run_prints(world, watch, capsys):
    fw = world()
    a = fw.mute()
    b = fw.mute(message=MESSAGES[0], start=NOW + timedelta(hours=2))
    code, out, _ = cli(fw.env, capsys, "fixes", "run", "--sig", a)
    assert code == 0
    (run_line,) = result_lines(out)
    res = watch(fw.env, "--once")
    (watch_line,) = result_lines(res.out)
    assert run_line["sig"] == a and watch_line["sig"] == b
    assert {k: v for k, v in watch_line.items() if k not in ("sig", "branch")} == \
           {k: v for k, v in run_line.items() if k not in ("sig", "branch")}


def test_a_ready_candidate_gives_exactly_one_owner_notification_with_the_promote_command(world, watch):
    fw = world()
    sig = fw.mute()
    watch(fw.env, "--once")
    notices = ready_notices(fw, sig)
    assert len(notices) == 1
    assert f"autoclip fixes promote {sig}" in notices[0]
    assert EM_DASH not in notices[0]


def test_later_cycles_do_not_repeat_the_notification_for_the_same_fix(world, watch):
    fw = world()
    first = fw.mute()
    second_box = {}

    def second_failure_arrives():
        second_box["sig"] = fw.mute(message=MESSAGES[1], start=NOW + timedelta(hours=2))

    res = watch(fw.env, stop_after=4, hooks={1: second_failure_arrives})
    second = second_box["sig"]
    assert res.code == 0 and res.sleeps == [DEFAULT_INTERVAL] * 4
    assert [l["sig"] for l in result_lines(res.out)] == [first, second], "each fix is worked on once"
    assert len(ready_notices(fw, first)) == 1
    assert len(ready_notices(fw, second)) == 1


def test_watch_never_promotes_the_base_branch_and_the_live_checkout_stay_untouched(world, watch):
    fw = world()
    sig = fw.mute()
    before = fw.gw.snapshot()
    watch(fw.env, stop_after=3)
    assert sig_row(fw.conn, sig)["status"] == "ready", "left for the owner to promote"
    assert fw.promotions() == [] and fw.promotions(sig) == []
    assert fw.gw.snapshot() == before and fw.gw.rev("deploy") == fw.gw.base_sha
    assert fw.gw.remote_ref("deploy") == fw.gw.base_sha
    assert fw.gw.remote_ref(f"fix/{sig}"), "only the fix branch is on the remote"


def test_one_cycle_prints_one_line_per_candidate_and_notifies_each_ready_one_once(world, watch):
    fw = world()
    sigs = [fw.mute(message=m, start=NOW + timedelta(hours=i)) for i, m in enumerate(MESSAGES[:2])]
    res = watch(fw.env, "--once")
    lines = result_lines(res.out)
    assert sorted(l["sig"] for l in lines) == sorted(sigs)
    assert all(l["status"] == "ready" for l in lines)
    assert [len(ready_notices(fw, s)) for s in sigs] == [1, 1]
    assert res.sleeps == []


def test_a_candidate_that_fails_is_reported_but_never_announced_as_ready(world, watch):
    fw = world(tests=PerSigTests(bad=None))
    sig = fw.mute()
    res = watch(fw.env, "--once")
    (line,) = result_lines(res.out)
    assert line["sig"] == sig and line["status"] == "tests_failed" and line["pushed"] == "0"
    assert sig_row(fw.conn, sig)["status"] == "fix_failed"
    assert "self-fix ready" not in needs_you_text(fw.cfg)


def test_with_one_ready_and_one_failed_candidate_only_the_ready_one_is_announced(world, watch):
    fw = world(tests=None)
    good = fw.mute()
    bad = fw.mute(message=MESSAGES[2], start=NOW + timedelta(hours=1))
    fw.probe.tests = PerSigTests(bad={bad})
    res = watch(fw.env, "--once")
    by_sig = {l["sig"]: l["status"] for l in result_lines(res.out)}
    assert by_sig == {good: "ready", bad: "tests_failed"}
    assert len(ready_notices(fw, good)) == 1 and ready_notices(fw, bad) == []


# ---------------------------------------------------------------------------------------------------------
# --once versus the endless loop, using a signature that stays a candidate after a failed attempt
# ---------------------------------------------------------------------------------------------------------
def test_once_runs_the_fixer_exactly_one_time_even_when_the_candidate_stays_a_candidate(world, watch):
    fw = world(tests=PerSigTests(bad=None), max_fix_attempts=10)
    sig = fw.mute()
    res = watch(fw.env, "--once")
    assert res.code == 0 and res.sleeps == []
    assert len(fw.attempts(sig)) == 1 and len(result_lines(res.out)) == 1


def test_without_once_every_cycle_runs_the_fixer_again_and_then_sleeps(world, watch):
    fw = world(tests=PerSigTests(bad=None), max_fix_attempts=10)
    sig = fw.mute()
    res = watch(fw.env, "--interval", "60", stop_after=3)
    assert res.code == 0 and res.sleeps == [60, 60, 60]
    assert len(fw.attempts(sig)) == 3
    assert [l["status"] for l in result_lines(res.out)] == ["tests_failed"] * 3
    assert "self-fix ready" not in needs_you_text(fw.cfg)


# ---------------------------------------------------------------------------------------------------------
# --max-attempts-per-hour
# ---------------------------------------------------------------------------------------------------------
def test_the_default_limit_is_six_fixer_attempts_in_an_hour(world, watch):
    fw = world(tests=PerSigTests(bad=None), max_fix_attempts=50)
    sig = fw.mute()
    res = watch(fw.env, "--interval", "30", stop_after=8)  # 8 cycles inside four minutes
    assert res.code == 0 and res.sleeps == [30] * 8
    assert len(fw.attempts(sig)) == 6
    assert res.out.count("rate limit reached") == 2
    assert len(result_lines(res.out)) == 6


def test_when_the_limit_is_reached_the_cycle_runs_nothing_and_attempts_resume_after_an_hour(world, watch):
    fw = world(tests=PerSigTests(bad=None), max_fix_attempts=50)
    sig = fw.mute()
    # cycle 1 at +0 attempts; cycle 2 at +5 min and cycle 3 at +10 min are blocked; cycle 4 at +72 min runs again
    res = watch(fw.env, "--max-attempts-per-hour", "1", "--interval", "300", stop_after=4,
                steps=[300, 300, 3720, 300])
    assert res.code == 0
    assert res.out.count("rate limit reached") == 2
    assert len(fw.attempts(sig)) == 2
    assert len(result_lines(res.out)) == 2
    # the blocked cycles started no fixer attempt at all: the agent saw exactly two runs
    assert len(fw.probe.agent.calls) == 2
    assert res.sleeps == [300] * 4, "a blocked cycle still sleeps"


def test_a_blocked_cycle_leaves_the_signature_exactly_as_it_was(world, watch):
    fw = world(tests=PerSigTests(bad=None), max_fix_attempts=50)
    sig = fw.mute()
    snap = {}

    def remember():
        snap["row"], snap["n"] = sig_row(fw.conn, sig), len(fw.attempts(sig))

    # stop right after the second cycle (blocked): the row and the attempts are as after cycle 1
    res = watch(fw.env, "--max-attempts-per-hour", "1", stop_after=2, hooks={1: remember})
    assert res.out.count("rate limit reached") == 1
    assert len(fw.attempts(sig)) == snap["n"] == 1
    assert sig_row(fw.conn, sig) == snap["row"]


def test_the_limit_is_a_rolling_window_measured_by_the_clock_function(world, watch):
    fw = world(tests=PerSigTests(bad=None), max_fix_attempts=50)
    sig = fw.mute()
    # clock at the start of each cycle: +0, +50 min, +55 min, +61 min, +62 min; limit 2 per rolling hour
    # +0 run, +50 run, +55 blocked, +61 run (the +0 attempt has aged out, +50 has not), +62 blocked
    res = watch(fw.env, "--max-attempts-per-hour", "2", "--interval", "300", stop_after=5,
                steps=[3000, 300, 360, 60, 60])
    assert res.code == 0
    assert len(fw.attempts(sig)) == 3
    assert res.out.count("rate limit reached") == 2


def test_a_single_cycle_never_starts_more_attempts_than_the_limit_allows(world, watch):
    fw = world()
    sigs = [fw.mute(message=m, start=NOW + timedelta(hours=i)) for i, m in enumerate(MESSAGES[:3])]
    res = watch(fw.env, "--max-attempts-per-hour", "2", "--once")
    assert res.code == 0
    assert attempt_count(fw) == 2 and len(fw.probe.agent.calls) == 2
    assert len(result_lines(res.out)) == 2
    assert sum(1 for s in sigs if sig_row(fw.conn, s)["status"] == "ready") == 2


# ---------------------------------------------------------------------------------------------------------
# refusing inside the loop
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("extra", [[], ["--once"]])
def test_inside_the_loop_watch_refuses_with_exit_two_and_runs_nothing(world, watch, monkeypatch, extra):
    fw = world()
    sig = fw.mute()
    monkeypatch.setenv("AUTOCLIP_IN_LOOP", "1")
    res = watch(fw.env, *extra, stop_after=3)
    assert res.code == 2
    assert res.sleeps == [] and fw.probe.calls == 0 and fw.probe.agent.calls == []
    assert attempt_count(fw) == 0 and sig_row(fw.conn, sig)["status"] == "muted"
    assert result_lines(res.out) == [] and ready_notices(fw, sig) == []


# ---------------------------------------------------------------------------------------------------------
# a crash in one cycle
# ---------------------------------------------------------------------------------------------------------
def test_an_exception_in_one_cycle_is_logged_as_a_selfheal_error_and_the_next_cycle_still_runs(world, watch):
    fw = world(raise_on={1})
    sig = fw.mute()
    before = len(selfheal_errors(fw.cfg))
    res = watch(fw.env, stop_after=2)
    assert res.code == 0, "the watch survives the crash"
    assert len(selfheal_errors(fw.cfg)) == before + 1
    assert fw.probe.calls == 2
    assert res.sleeps == [DEFAULT_INTERVAL] * 2, "the crashed cycle is followed by a sleep, then another cycle"
    (line,) = result_lines(res.out)
    assert line["sig"] == sig and line["status"] == "ready"
    assert len(ready_notices(fw, sig)) == 1


def test_a_crash_in_every_cycle_never_stops_the_watch(world, watch):
    fw = world(raise_on={1, 2, 3})
    fw.mute()
    before = len(selfheal_errors(fw.cfg))
    res = watch(fw.env, stop_after=3)
    assert res.code == 0 and res.sleeps == [DEFAULT_INTERVAL] * 3
    assert len(selfheal_errors(fw.cfg)) == before + 3


def test_healthy_cycles_log_no_selfheal_error(world, watch):
    fw = world()
    fw.mute()
    before = len(selfheal_errors(fw.cfg))
    res = watch(fw.env, stop_after=3)
    assert res.code == 0
    assert len(selfheal_errors(fw.cfg)) == before
