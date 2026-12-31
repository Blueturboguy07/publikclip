"""Remote tick and loop hardening (spec: harden-spec.md). Written from the spec and the public names only.

What is under test, by name:
  A. autoclip.remote.tick(conn, cfg, now=None, git=..., runner=..., loop_alive=..., start_loop=..., publish=...,
                          budget_s=240, clock=...) -> dict
     autoclip.remote.publish_status(status, repo, git=None) -> (ok, text)
     autoclip.remote.cmd_remote_tick(cfg, args) -> int       (prints the console summary line)
     autoclip.selfupdate.default_git(args, cwd) -> (rc, out, err)   (the git runner used when none is injected)
  B. autoclip.loop.tick(conn, cfg, st, wait_heavy=False, now=None, check_updates=True, perf=time.monotonic)

Conventions (same as test_remote.py and test_selfupdate.py, imported from there):
  * `desk` is the remote desk fixture: fake git, runner, loop_alive, start_loop and publish recorder, ops and
    engine repos in temp dirs. `desk.tick(**over)` calls remote.tick with those fakes.
  * `loop_env` plus `install_heavy` and `install_oracle` make loop.tick run without git, scout, clipping or a
    heavy job; the slow stage is a stand-in for `autoclip.scout.run` or `autoclip.track.run` that moves the
    injected perf clock forward.
  * `clock` handed to remote.tick is a plain callable returning float seconds (like time.monotonic). `perf`
    handed to loop.tick is the same kind of callable. Both only move when a test moves them.

Seams and what is NOT reachable:
  * The per-call git timeouts (HG4: 60 s fetch-like, 90 s push, 45 s local; PC2: 120 s pull) and the child environment are
    only observable on the DEFAULT git runner, i.e. when no `git=` is injected. There is no public hook for them,
    so those tests replace subprocess.run and subprocess.Popen with capturing fakes (the same boundary the
    default runner crosses) and read the `timeout` and `env` each git child was started with.
  * The text of the error for a timeout is "<step> timed out after <n> s" (spec A1); the step names pinned here
    are "pull", "rev-parse" and "publish" (or "push" for the publish step).
  * "stage_name" values pinned here are "scout" and "track" (the two loop stages that are called through
    `call_stage` and can be replaced from outside) and "post" for the stage-start debug event.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from conftest import MIDDAY
from test_remote import NOW, cmd, desk, leaves_under  # noqa: F401  (desk is a pytest fixture defined there)
from test_selfupdate import Oracle, install_heavy, install_oracle, loop_env, log_records  # noqa: F401


# ----------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------
def errors_text(status: dict) -> str:
    return " | ".join(str(v) for v in leaves_under(status, "error") if v)


def timed_out(cmd_, seconds):
    return subprocess.TimeoutExpired(cmd_, seconds)


def git_that_times_out_on(inner, word: str, seconds: float):
    """Delegate to `inner` (a desk FakeGit) except that any call whose args contain `word` raises TimeoutExpired."""
    def run(args, cwd):
        a = [str(x) for x in args]
        if word in a:
            raise timed_out(["git", *a], seconds)
        return inner(args, cwd)
    return run


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def git_that_moves_clock_on_pull(inner, clock: Clock, seconds: float):
    def run(args, cwd):
        a = [str(x) for x in args]
        out = inner(args, cwd)
        if "pull" in a:
            clock.t += seconds
        return out
    return run


def git_sub(argv) -> str:
    """The git subcommand of an argv like ["git", "-c", "k=v", "commit", ...]."""
    a = [str(x) for x in argv]
    if a and os.path.basename(a[0]).lower().startswith("git"):
        a = a[1:]
    i = 0
    while i < len(a):
        if a[i] in ("-c", "-C"):
            i += 2
            continue
        if a[i].startswith("-"):
            i += 1
            continue
        return a[i]
    return ""


class _Capture:
    """Replaces subprocess.run and subprocess.Popen; records (argv, env, timeout) of every git child."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def _record(self, argv, kw, timeout):
        argv = [argv] if isinstance(argv, (str, os.PathLike)) else [str(x) for x in argv]
        self.calls.append({"argv": argv, "env": kw.get("env"), "timeout": timeout, "cwd": kw.get("cwd")})
        return self.calls[-1]

    @staticmethod
    def _write_stream(handle, text: str) -> None:
        if handle is None or isinstance(handle, int) or not hasattr(handle, "write"):
            return
        try:
            handle.write(text.encode("utf-8"))
        except TypeError:
            handle.write(text)
        if hasattr(handle, "flush"):
            handle.flush()

    def run(self, argv, *a, **k):
        self._record(argv, k, k.get("timeout"))
        self._write_stream(k.get("stdout"), "https://example.invalid/ops.git\n")
        self._write_stream(k.get("stderr"), "")
        return subprocess.CompletedProcess(argv, 0, stdout="https://example.invalid/ops.git\n", stderr="")

    def popen(self, argv, *a, **k):
        rec = self._record(argv, k, None)
        self._write_stream(k.get("stdout"), "https://example.invalid/ops.git\n")
        self._write_stream(k.get("stderr"), "")

        class Proc:
            returncode = 0
            stdout = None
            stderr = None
            pid = 1

            def communicate(self_inner, input=None, timeout=None):
                rec["timeout"] = timeout if timeout is not None else rec["timeout"]
                return "https://example.invalid/ops.git\n", ""

            def wait(self_inner, timeout=None):
                rec["timeout"] = timeout if timeout is not None else rec["timeout"]
                return 0

            def poll(self_inner):
                return 0

            def kill(self_inner):
                pass

            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *exc):
                return False

        return Proc()

    def git_calls(self) -> list[dict]:
        return [c for c in self.calls if c["argv"] and os.path.basename(c["argv"][0]).lower().startswith("git")]


@pytest.fixture
def capture(monkeypatch):
    cap = _Capture()
    monkeypatch.setattr(subprocess, "run", cap.run)
    monkeypatch.setattr(subprocess, "Popen", cap.popen)
    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)  # a child that merely inherits must not look compliant
    monkeypatch.delenv("GCM_INTERACTIVE", raising=False)
    return cap


# ================================================================================================================
# A1. a git call that times out is a failed step, never a hang or a crash
# ================================================================================================================
def test_a_pull_that_raises_a_timeout_is_reported_and_the_tick_still_runs_commands_and_writes_status(desk):
    desk.send(cmd("after-timeout", "clean"))
    git = git_that_times_out_on(desk.git, "pull", 120)
    status = desk.tick(git=git)
    assert isinstance(status, dict), "the tick must return its status"
    assert desk.runner.actions == ["clean"], "commands already on disk still run when the pull times out"
    assert desk.status_file.exists(), "remote-status.json must still be written"
    assert re.search(r"pull timed out after 120 ?s", errors_text(status)), errors_text(status)
    assert len(desk.publish.calls) == 1, "the status is still published after a pull timeout"


def test_a_pull_that_reports_a_timeout_through_the_runner_result_is_reported_the_same_way(desk):
    # the default runner answers a timeout as (124, "", "timed out after 60s"); the tick must not treat it as ok
    desk.git.repo(desk.ops, "1" * 40, pull=(124, "", "timed out after 60s"))
    desk.send(cmd("after-reported-timeout", "clean"))
    status = desk.tick()
    assert desk.runner.actions == ["clean"]
    assert desk.status_file.exists()
    assert "timed out after" in errors_text(status), errors_text(status)
    assert len(desk.publish.calls) == 1


def test_a_local_git_call_that_times_out_is_reported_with_its_step_and_the_tick_continues(desk):
    desk.send(cmd("after-revparse-timeout", "clean"))
    git = git_that_times_out_on(desk.git, "rev-parse", 45)
    status = desk.tick(git=git)
    assert isinstance(status, dict)
    assert desk.runner.actions == ["clean"]
    assert desk.status_file.exists()
    assert re.search(r"rev-parse timed out after 45 ?s", errors_text(status)), errors_text(status)


def test_a_publish_that_times_out_is_reported_and_the_tick_returns_with_status_on_disk(desk):
    desk.publish.error = timed_out(["git", "push"], 90)
    desk.send(cmd("after-publish-timeout", "clean"))
    status = desk.tick()
    assert isinstance(status, dict), "a publish timeout must not escape the tick"
    assert desk.runner.actions == ["clean"], "commands still run when the publish times out"
    assert desk.status_file.exists(), "the status file is written before any network publish"
    assert re.search(r"(publish|push)\b.*timed out after 90 ?s", errors_text(status)), errors_text(status)
    on_disk = json.loads(desk.status_file.read_text(encoding="utf-8"))
    assert isinstance(on_disk, dict) and on_disk


def test_publish_status_returns_a_failure_instead_of_raising_when_a_git_step_times_out(tmp_path):
    from autoclip import remote

    def git(args, cwd):
        a = [str(x) for x in args]
        if "push" in a:
            raise timed_out(["git", *a], 90)
        return 0, "https://example.invalid/ops.git\n", ""

    ok, text = remote.publish_status({"time": "x"}, tmp_path, git=git)
    assert ok is False
    assert re.search(r"push timed out after 90 ?s", text), text


# ================================================================================================================
# A1 and A2. the default git runner: per call timeouts and a child that never prompts
# ================================================================================================================
def test_the_default_git_child_never_prompts_for_credentials(capture, tmp_path):
    from autoclip import selfupdate

    selfupdate.default_git(["status"], tmp_path)
    calls = capture.git_calls()
    assert calls, "the default runner started no git child (or not through subprocess.run or Popen)"
    for c in calls:
        env = c["env"]
        assert env is not None, f"git child started without an explicit env: {c}"
        assert env.get("GIT_TERMINAL_PROMPT") == "0", c
        assert env.get("GCM_INTERACTIVE") == "never", c


def test_every_git_child_of_a_tick_is_non_interactive_and_has_the_spec_timeout(desk, capture):
    from autoclip import remote

    desk.send(cmd("t1", "status"))
    remote.tick(desk.env.conn, desk.env.cfg, now=NOW, runner=desk.runner, loop_alive=desk.alive,
                start_loop=desk.starter)  # no git= and no publish=: the real runner and the real publish
    calls = capture.git_calls()
    assert calls, "the tick started no git child through the default runner"
    for c in calls:
        assert c["env"] is not None and c["env"].get("GIT_TERMINAL_PROMPT") == "0", c
        assert c["env"].get("GCM_INTERACTIVE") == "never", c
        assert c["timeout"] is not None, f"a git call without a timeout: {c['argv']}"
    by_sub: dict[str, set] = {}
    for c in calls:
        by_sub.setdefault(git_sub(c["argv"]), set()).add(c["timeout"])
    assert by_sub.get("pull") == {120}, f"pull timeouts: {by_sub}"
    assert by_sub.get("push") == {90}, f"push timeouts: {by_sub}"
    assert by_sub.get("rev-parse") == {45}, f"rev-parse timeouts: {by_sub}"
    network = {"pull": 120, "fetch": 60, "clone": 60, "ls-remote": 60, "push": 90}
    for sub, seen in by_sub.items():  # HG4: every other step is a local one
        assert seen == {network.get(sub, 45)}, f"{sub} timeouts: {seen}"


# ================================================================================================================
# A3. the whole tick has a budget of 240 s
# ================================================================================================================
def test_when_the_budget_is_used_up_before_publish_publish_is_skipped_and_the_error_says_so(desk):
    clock = Clock()
    desk.send(cmd("b1", "clean"))
    status = desk.tick(git=git_that_moves_clock_on_pull(desk.git, clock, 241), clock=clock)
    assert desk.publish.calls == [], "publish must not run once the tick budget is gone"
    assert "tick budget exhausted before publish" in errors_text(status), errors_text(status)
    assert desk.status_file.exists(), "the status is written locally even when the budget is gone"


def test_a_tick_inside_the_budget_publishes_and_reports_no_budget_error(desk):
    clock = Clock()
    status = desk.tick(git=git_that_moves_clock_on_pull(desk.git, clock, 239), clock=clock)
    assert len(desk.publish.calls) == 1
    assert "budget" not in errors_text(status).lower()


def test_the_budget_is_a_parameter_and_a_smaller_one_is_honoured(desk):
    clock = Clock()
    status = desk.tick(git=git_that_moves_clock_on_pull(desk.git, clock, 31), clock=clock, budget_s=30)
    assert desk.publish.calls == []
    assert "tick budget exhausted before publish" in errors_text(status)


def test_the_budget_is_measured_from_the_start_of_the_tick_not_from_the_clock_origin(desk):
    clock = Clock(t=10_000_000.0)  # a monotonic clock is large; only the elapsed time counts
    status = desk.tick(git=git_that_moves_clock_on_pull(desk.git, clock, 5), clock=clock)
    assert len(desk.publish.calls) == 1
    assert "budget" not in errors_text(status).lower()


# ================================================================================================================
# A4. the console summary line starts with an ISO UTC timestamp
# ================================================================================================================
ISO_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:\+00:00|Z)) remote tick: ")


def _print_tick_line(desk, monkeypatch, capsys, status=None):
    from autoclip import remote

    fake = status if status is not None else {"commands": [{"id": "x"}], "loop": {"alive": True}, "errors": []}
    monkeypatch.setattr(remote, "tick", lambda conn, cfg, *a, **k: fake)
    rc = remote.cmd_remote_tick(desk.env.cfg, argparse.Namespace())
    assert rc == 0
    lines = [l for l in capsys.readouterr().out.splitlines() if l.strip()]
    assert lines, "remote tick printed nothing"
    return lines


def test_the_console_summary_line_starts_with_an_iso_utc_timestamp(desk, monkeypatch, capsys):
    lines = _print_tick_line(desk, monkeypatch, capsys)
    m = ISO_PREFIX.match(lines[0])
    assert m, f"the summary line must start with 'YYYY-MM-DDTHH:MM:SS+00:00 remote tick: ', got {lines[0]!r}"
    when = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
    assert when.utcoffset() == timedelta(0), "the timestamp must be UTC"
    assert abs((datetime.now(timezone.utc) - when).total_seconds()) < 300, "the timestamp must be the time of the tick"


def test_the_console_summary_line_keeps_its_counts_after_the_timestamp(desk, monkeypatch, capsys):
    st = {"commands": [{"id": "a"}, {"id": "b"}], "loop": {"alive": False}, "errors": ["x timed out after 60 s"]}
    line = _print_tick_line(desk, monkeypatch, capsys, st)[0]
    assert ISO_PREFIX.match(line), line
    assert "loop not running" in line and "2 command(s) run" in line and "1 error(s)" in line, line


# ================================================================================================================
# B. loop stage timing
# ================================================================================================================
class Perf:
    def __init__(self) -> None:
        self.t = 5000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def lenv(loop_env, monkeypatch):
    install_heavy(monkeypatch, lambda cfg, *a, **k: "idle")
    install_oracle(monkeypatch, Oracle(when=lambda: False))
    return loop_env


@pytest.fixture
def state():
    from autoclip import loop

    st = loop.State()
    yield st
    for pool in (getattr(st, "research_pool", None), getattr(st, "pool", None)):
        if pool is not None:
            pool.shutdown(wait=True)


def slow(monkeypatch, module: str, perf: Perf, seconds: float) -> None:
    import importlib

    mod = importlib.import_module(module)

    def run(*a, **k):
        perf.t += seconds
        return []

    monkeypatch.setattr(mod, "run", run)


def slow_events(env) -> list[dict]:
    return [r for r in log_records(env) if str(r.get("msg", "")) == "slow stage"]


def start_events(env, stage: str | None = None) -> list[dict]:
    return [r for r in log_records(env) if str(r.get("msg", "")) == "stage start"
            and (stage is None or r.get("stage_name") == stage)]


def tick(env, st, perf, now):
    from autoclip import loop

    return loop.tick(env.conn, env.cfg, st, now=now, perf=perf)


def test_a_stage_that_takes_75_seconds_logs_exactly_one_slow_stage_warning(lenv, state, monkeypatch):
    perf = Perf()
    slow(monkeypatch, "autoclip.scout", perf, 75)
    tick(lenv, state, perf, MIDDAY)
    events = slow_events(lenv)
    assert len(events) == 1, f"expected exactly one 'slow stage' event, got {events}"
    ev = events[0]
    assert ev.get("level") == "warn"
    assert ev.get("stage_name") == "scout"
    assert ev.get("seconds") == 75.0


def test_a_stage_that_takes_10_seconds_logs_no_slow_stage_event(lenv, state, monkeypatch):
    perf = Perf()
    slow(monkeypatch, "autoclip.scout", perf, 10)
    tick(lenv, state, perf, MIDDAY)
    assert slow_events(lenv) == []


@pytest.mark.parametrize("seconds, expect", [(59.9, False), (60.0, True)])
def test_the_slow_stage_threshold_is_60_seconds_inclusive(lenv, state, monkeypatch, seconds, expect):
    perf = Perf()
    slow(monkeypatch, "autoclip.scout", perf, seconds)
    tick(lenv, state, perf, MIDDAY)
    assert bool(slow_events(lenv)) is expect, slow_events(lenv)


def test_the_slow_stage_seconds_are_rounded_to_one_decimal(lenv, state, monkeypatch):
    perf = Perf()
    slow(monkeypatch, "autoclip.scout", perf, 61.26)
    tick(lenv, state, perf, MIDDAY)
    (ev,) = slow_events(lenv)
    assert ev.get("seconds") == 61.3


def test_two_slow_stages_in_one_tick_log_one_warning_each_with_their_own_name(lenv, state, monkeypatch):
    perf = Perf()
    slow(monkeypatch, "autoclip.scout", perf, 70)
    slow(monkeypatch, "autoclip.track", perf, 80)
    tick(lenv, state, perf, MIDDAY)
    got = sorted((r.get("stage_name"), r.get("seconds")) for r in slow_events(lenv))
    assert got == [("scout", 70.0), ("track", 80.0)], got


def test_a_slow_stage_does_not_stop_the_tick_or_change_what_it_returns(lenv, state, monkeypatch):
    perf = Perf()
    slow(monkeypatch, "autoclip.scout", perf, 75)
    out = tick(lenv, state, perf, MIDDAY)
    assert isinstance(out, dict) and "scout" in out and "post" in out and "submit" in out


def test_a_tick_without_a_perf_argument_still_works_with_the_default_clock(lenv, state):
    from autoclip import loop

    out = loop.tick(lenv.conn, lenv.cfg, state, now=MIDDAY)
    assert isinstance(out, dict)
    assert slow_events(lenv) == [], "a fast tick on the real monotonic clock logs no slow stage"


def test_stage_start_debug_appears_at_most_once_per_stage_per_five_minutes_across_ticks(lenv, state):
    perf = Perf()
    for i in range(6):  # six ticks, 30 s apart: 2.5 minutes
        tick(lenv, state, perf, MIDDAY + timedelta(seconds=30 * i))
        perf.t += 30
    first_window = start_events(lenv, "post")
    assert len(first_window) == 1, f"expected one 'stage start' for post in 5 minutes, got {first_window}"
    assert first_window[0].get("level") == "debug"
    for stage in ("post", "submit", "recheck"):
        assert len(start_events(lenv, stage)) <= 1, f"{stage} logged 'stage start' more than once in 5 minutes"


def test_stage_start_is_logged_again_after_five_minutes(lenv, state):
    perf = Perf()
    tick(lenv, state, perf, MIDDAY)
    perf.t += 60
    tick(lenv, state, perf, MIDDAY + timedelta(minutes=1))
    assert len(start_events(lenv, "post")) == 1
    perf.t += 360
    tick(lenv, state, perf, MIDDAY + timedelta(minutes=7))
    assert len(start_events(lenv, "post")) == 2, "after more than 5 minutes the next start is logged again"


def test_stage_start_names_each_blocking_stage_once_in_the_first_tick(lenv, state, monkeypatch):
    perf = Perf()
    slow(monkeypatch, "autoclip.scout", perf, 1)
    slow(monkeypatch, "autoclip.track", perf, 1)
    tick(lenv, state, perf, MIDDAY)
    names = sorted(r.get("stage_name") for r in start_events(lenv))
    for stage in ("scout", "post", "submit", "track"):
        assert names.count(stage) == 1, f"'stage start' for {stage} should be logged once, got {names}"


@pytest.mark.parametrize("step, seconds", [("pull", 120), ("push", 90), ("rev-parse", 45), ("add", 45), ("commit", 45)])
def test_HG4_a_step_of_the_real_runner_that_reaches_its_limit_is_named_with_it(desk, capture, step, seconds):
    from autoclip import remote

    hit = []

    real_popen, real_run = subprocess.Popen, subprocess.run

    def stuck_popen(argv, *a, **k):
        proc = real_popen(argv, *a, **k)
        if git_sub(argv) == step:
            answer, waited = proc.communicate, []

            def communicate(input=None, timeout=None):
                if not waited:
                    waited.append(timeout)
                    hit.append(timeout)
                    raise subprocess.TimeoutExpired(argv, timeout)
                return answer(input, timeout)

            proc.communicate = communicate
            proc.wait = lambda timeout=None: communicate(timeout=timeout) and 0
        return proc

    def stuck_run(argv, *a, **k):
        if git_sub(argv) == step:
            hit.append(k.get("timeout"))
            raise subprocess.TimeoutExpired(argv, k.get("timeout"))
        return real_run(argv, *a, **k)

    subprocess.Popen, subprocess.run = stuck_popen, stuck_run
    try:
        desk.send(cmd("hg4", "status"))
        status = remote.tick(desk.env.conn, desk.env.cfg, now=NOW, runner=desk.runner, loop_alive=desk.alive,
                             start_loop=desk.starter)
    finally:
        subprocess.Popen, subprocess.run = real_popen, real_run
    assert hit, f"the tick never ran git {step}"
    assert hit[0] == seconds, (step, hit)
    assert re.search(rf"{step}\b.*timed out after {seconds} ?s", errors_text(status)), errors_text(status)
