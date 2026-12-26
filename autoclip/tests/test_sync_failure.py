"""Dependency sync failure on self-update (rules S1, S2, S3 of the round spec). Written from the spec only.

Public surface used (same as test_selfupdate.py):
  selfupdate.pull_all(cfg, git=..., run_cmd=...)  -> [(path, ok, text), ...]
  selfupdate.supervise(argv, spawn=..., pull=..., sleep=..., clock=...)
  owner notices and events are read back from the structured log (cfg.logs_dir/*.jsonl) and needs-you.md.

What the tests assume about the log (the only guesses, kept in one place, see sync_events / event_error):
  * the dependency sync failure is an event whose msg contains "uv sync failed" (spec wording);
  * a notice is such an event with notify_owner true (and a line in needs-you.md); its level is warn/warning;
  * the S1 error text is the event's "error" field (spec: 'logged only "uv sync failed" with error "..."').

The dependency runner is `run_cmd(*a, **k)` returning something with returncode, stdout, stderr (as in
test_selfupdate: a namedtuple CP). Real git only inside tmp_path; fake git where only a head value matters.
"""
from __future__ import annotations

import itertools
import json
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from test_selfupdate import CP, Harness, log_records, needs_you_lines
from test_sync_handoff import Ops

_SETTINGS = dict(derandomize=True, deadline=None, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

_UNIQUE = itertools.count(1)  # a fresh head base per example so notices from earlier examples never collide

WARN = ("warn", "warning")  # the log writes the level name "warn"; the spec word is "warning"

HEALTH_OK = lambda: (True, "")  # noqa: E731  (the V4 health seam: a healthy environment)

# Since round 3 (rule W2) a sync only runs when dep(H), the digest of autoclip/pyproject.toml and autoclip/uv.lock at the
# current ops head, differs from the applied-dependency record. Ops(..., env=env) starts with a record that matches the
# clone's first head, and every pull in this file really changes autoclip/uv.lock in a real git commit, runs as a
# non-Windows system (is_windows=False) and gets a health seam that says "healthy". A FAILED sync never updates the
# record (W2), so pulling the same head again retries the sync, which is what the "same head" tests rely on; a
# HEALTHY sync does update it, so a repeat at the same head after a success syncs nothing (see the S2 property).


@pytest.fixture
def env(make_env):
    return make_env()


# ----------------------------------------------------------------------------------------------------------------
# readers
# ----------------------------------------------------------------------------------------------------------------
def sync_events(env) -> list[dict]:
    """Every log event about the dependency sync (failed or ok), in order."""
    return [r for r in log_records(env) if "uv sync" in str(r.get("msg", "")).lower()]


def failed_events(env) -> list[dict]:
    return [r for r in sync_events(env) if "uv sync failed" in str(r.get("msg", "")).lower()]


def notice_count(env) -> int:
    """Owner notices about a failed sync. The same event goes to the log and to needs-you.md: take the larger."""
    logged = [r for r in failed_events(env) if r.get("notify_owner")]
    lines = [ln for ln in needs_you_lines(env) if "uv sync failed" in ln.lower()]
    return max(len(logged), len(lines))


def event_error(rec: dict) -> str:
    for key in ("error", "err", "detail", "text"):
        if key in rec:
            return str(rec[key])
    msg = str(rec.get("msg", ""))
    low = msg.lower()
    i = low.find("uv sync failed")
    assert i >= 0, rec
    rest = msg[i + len("uv sync failed"):].lstrip(" :-")
    assert rest, f"the failed-sync event carries no error text at all: {rec!r}"
    return rest


def new_failed(env, before: int) -> list[dict]:
    return failed_events(env)[before:]


# ----------------------------------------------------------------------------------------------------------------
# drivers
# ----------------------------------------------------------------------------------------------------------------
def runner(rc: int = 1, out: str = "", err: str = "", calls: list | None = None):
    def run(*a, **k):
        if calls is not None:
            calls.append((a, k))
        return CP(rc, out, err)
    return run


def raising(exc: BaseException):
    def run(*a, **k):
        raise exc
    return run


def pull_dep(env, ops: Ops, run):
    """One self-update pull of the ops repo with the sync run by `run` (non-Windows, healthy environment)."""
    from autoclip import selfupdate

    return selfupdate.pull_all(env.cfg, git=ops.git, git_bytes=ops.git_bytes, run_cmd=run, is_windows=False, health=HEALTH_OK)


def pull_new_head(env, ops: Ops, run):
    """Publish a commit that changes uv.lock, then pull it: a new ops head with changed dependency files."""
    ops.change("lock")
    return pull_dep(env, ops, run)


def pull_same_head_again(env, ops: Ops, run):
    """Put the clone one commit back and pull the same ops head again. The record still differs from dep(H) when the
    earlier sync at this head failed (a failed or unhealthy sync never updates it), so the sync is tried again."""
    ops.rewind_one_commit()
    return pull_dep(env, ops, run)


def fail_once(env, monkeypatch, tmp_path, *, rc=1, out="", err="", head=None, exc=None):
    ops = Ops(tmp_path, monkeypatch, env=env)
    calls: list = []
    run = raising(exc) if exc is not None else runner(rc, out, err, calls)
    before = len(failed_events(env))
    results = pull_new_head(env, ops, run)
    return results, new_failed(env, before), calls


def expected_error(out: str, err: str, code: int) -> str:
    """Mathematical form of S1 (without the 300 cut)."""
    lines = err.splitlines() + out.splitlines()
    errs = [ln for ln in lines if ln.lstrip().lower().startswith("error:")]
    nonempty = [ln for ln in lines if ln.strip() != ""]
    if errs:
        return errs[0]
    if nonempty:
        return nonempty[0]
    return f"exit {code}"


# ================================================================================================================
# S1 error line
# ================================================================================================================
UV_ERR = ("Resolved 30 packages in 3ms\n"
          "error: failed to remove file `C:\\ops\\autoclip\\.venv\\Scripts\\autoclip.exe`: Access is denied. (os error 5)\n")


def test_S1_the_live_failure_logs_the_error_line_not_uvs_first_output_line(env, monkeypatch, tmp_path):
    _r, events, calls = fail_once(env, monkeypatch, tmp_path, rc=2, err=UV_ERR)
    assert calls, "the dependency sync was never run"
    assert events, "no 'uv sync failed' event was logged"
    err = event_error(events[-1])
    assert err.lstrip().lower().startswith("error: failed to remove file"), err
    assert "Resolved 30 packages" not in err


def test_S1_error_line_is_found_when_it_is_in_stdout_and_stderr_has_only_other_lines(env, monkeypatch, tmp_path):
    _r, events, _c = fail_once(env, monkeypatch, tmp_path, rc=2, out="Error: lockfile is stale\n",
                               err="Resolved 30 packages in 3ms\n")
    assert event_error(events[-1]).lstrip().lower().startswith("error: lockfile is stale")


def test_S1_stderr_error_line_beats_a_stdout_error_line(env, monkeypatch, tmp_path):
    _r, events, _c = fail_once(env, monkeypatch, tmp_path, rc=1, out="error: from stdout\n", err="error: from stderr\n")
    assert event_error(events[-1]).lstrip().lower().startswith("error: from stderr")


def test_S1_error_prefix_is_case_insensitive_and_leading_spaces_are_ignored(env, monkeypatch, tmp_path):
    _r, events, _c = fail_once(env, monkeypatch, tmp_path, rc=1, err="note: hello\n   ERROR: indented loud failure\nerror: later\n")
    assert event_error(events[-1]).strip().lower().startswith("error: indented loud failure")


def test_S1_windows_line_endings_do_not_leak_into_the_logged_error(env, monkeypatch, tmp_path):
    _r, events, _c = fail_once(env, monkeypatch, tmp_path, rc=2,
                               err="Resolved 30 packages in 3ms\r\nerror: failed to remove file `x.exe`: Access is denied. (os error 5)\r\n")
    err = event_error(events[-1])
    assert err.lstrip().lower().startswith("error: failed to remove file")
    assert "\r" not in err and "\n" not in err


def test_S1_without_an_error_line_the_first_nonempty_stderr_line_is_used(env, monkeypatch, tmp_path):
    _r, events, _c = fail_once(env, monkeypatch, tmp_path, rc=1, out="stdout first line\n",
                               err="\n   \nfirst stderr line\nsecond stderr line\n")
    assert event_error(events[-1]).strip() == "first stderr line"


def test_S1_without_an_error_line_or_stderr_the_first_nonempty_stdout_line_is_used(env, monkeypatch, tmp_path):
    _r, events, _c = fail_once(env, monkeypatch, tmp_path, rc=1, out="\n\nResolved 30 packages in 3ms\nmore\n", err="  \n")
    assert event_error(events[-1]).strip() == "Resolved 30 packages in 3ms"


def test_S1_no_output_at_all_logs_exit_code_text(env, monkeypatch, tmp_path):
    _r, events, _c = fail_once(env, monkeypatch, tmp_path, rc=7, out="", err="")
    assert event_error(events[-1]).strip() == "exit 7"


def test_S1_a_word_error_without_the_colon_is_not_an_error_line(env, monkeypatch, tmp_path):
    _r, events, _c = fail_once(env, monkeypatch, tmp_path, rc=1, err="plain first line\nerror without colon\nerrors: not it\n")
    assert event_error(events[-1]).strip() == "plain first line"


def test_S1_a_very_long_error_line_is_cut_to_300_characters_and_still_starts_with_error(env, monkeypatch, tmp_path):
    _r, events, _c = fail_once(env, monkeypatch, tmp_path, rc=1, err="error: " + "x" * 1000 + "\n")
    err = event_error(events[-1])
    assert len(err) <= 300
    assert err.lstrip().lower().startswith("error: xxxx")
    assert len(err.strip()) >= 297, "the text is cut at 300, not shortened further"


def test_S1_a_very_long_plain_line_is_cut_to_300_characters(env, monkeypatch, tmp_path):
    _r, events, _c = fail_once(env, monkeypatch, tmp_path, rc=1, err="y" * 900 + "\n")
    err = event_error(events[-1])
    assert len(err) <= 300 and err.strip().startswith("yyyy") and len(err.strip()) >= 297


def test_S1_a_runner_exception_is_logged_as_its_repr(env, monkeypatch, tmp_path):
    exc = RuntimeError("uv is not installed")
    _r, events, _c = fail_once(env, monkeypatch, tmp_path, exc=exc)
    assert events, "a runner exception is a failed sync"
    assert event_error(events[-1]).strip() == repr(exc)


_BODIES = st.one_of(
    st.text(alphabet=st.characters(min_codepoint=33, max_codepoint=126), min_size=1, max_size=12),
    st.sampled_from(["error: boom", "ERROR: loud", "Error:mixed", "error:", "error", "errors: nope", "warning: error: inner",
                     "Resolved 30 packages in 3ms", "x error: late", "failed to remove file"]),
    st.text(alphabet="abcdef :", min_size=1, max_size=400).filter(lambda s: s.strip() == s and s != ""),
)
_LINES = st.one_of(
    st.builds(lambda n, b: " " * n + b, st.integers(0, 3), _BODIES),
    st.just(""), st.just("   "), st.just("\t "),
)
_STREAM = st.lists(_LINES, max_size=6).map(lambda xs: "\n".join(xs) + ("\n" if xs else ""))


@settings(max_examples=60, **_SETTINGS)
@given(out=_STREAM, err=_STREAM, code=st.integers(1, 255))
def test_S1_property_logged_error_is_the_first_error_line_else_first_nonempty_line_else_exit_code(
        make_env, monkeypatch, tmp_path_factory, out, err, code):
    """S1: line(out, code) = E[0] if E else N[0] if N else 'exit <code>'; logged = line[:300]."""
    env = make_env()
    tmp = tmp_path_factory.mktemp("s1")
    head = f"{next(_UNIQUE):040x}"
    _r, events, calls = fail_once(env, monkeypatch, tmp, rc=code, out=out, err=err, head=head)
    assert calls and events, "a failed sync must be run and logged"
    logged = event_error(events[-1])
    want = expected_error(out, err, code)
    assert len(logged) <= 300
    errs_exist = any(ln.lstrip().lower().startswith("error:") for ln in err.splitlines() + out.splitlines())
    if errs_exist:
        assert logged.lstrip().lower().startswith("error:"), (logged, out, err)
    if len(want) <= 300:
        assert logged.strip() == want.strip(), (logged, want)
    else:
        assert logged.strip() and want.strip().startswith(logged.strip()) and len(logged.strip()) >= 297


# ================================================================================================================
# S2 owner notice, once per ops head
# ================================================================================================================
def test_S2_a_failed_sync_is_a_warning_that_notifies_the_owner_and_carries_the_error_text(env, monkeypatch, tmp_path):
    _r, events, _c = fail_once(env, monkeypatch, tmp_path, rc=2, err=UV_ERR)
    assert len(events) >= 1
    notifying = [r for r in events if r.get("notify_owner")]
    assert len(notifying) == 1, f"exactly one notifying 'uv sync failed' event, got {events!r}"
    rec = notifying[0]
    assert str(rec.get("level", "")).lower() in WARN, rec
    assert "error: failed to remove file" in json.dumps(rec).lower(), "the notice carries the S1 error text"
    assert notice_count(env) == 1


def test_S2_a_sync_that_raises_also_notifies_the_owner(env, monkeypatch, tmp_path):
    _r, events, _c = fail_once(env, monkeypatch, tmp_path, exc=RuntimeError("uv is not installed"))
    notifying = [r for r in events if r.get("notify_owner")]
    assert len(notifying) == 1
    assert str(notifying[0].get("level", "")).lower() in WARN
    assert "uv is not installed" in json.dumps(notifying[0])
    assert notice_count(env) == 1


def test_S2_three_failed_syncs_at_the_same_head_send_one_notice(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    calls: list = []
    pull_new_head(env, ops, runner(2, err=UV_ERR, calls=calls))
    for _ in range(2):
        pull_same_head_again(env, ops, runner(2, err=UV_ERR, calls=calls))
    assert len(calls) == 3, "each pull really ran the sync (the test is not vacuous)"
    assert notice_count(env) == 1, "same head, same failure: the owner hears it once"


def test_S2_a_failure_at_a_new_head_notifies_again(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    pull_new_head(env, ops, runner(2, err=UV_ERR))
    for _ in range(2):
        pull_same_head_again(env, ops, runner(2, err=UV_ERR))
    assert notice_count(env) == 1
    pull_new_head(env, ops, runner(2, err=UV_ERR))
    assert notice_count(env) == 2


def test_S2_a_successful_sync_sends_no_notice_and_is_logged_as_uv_sync_ok(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    results = pull_new_head(env, ops, runner(0, out="Resolved 30 packages in 3ms\n"))
    assert [ok for _p, ok, _t in results] == [True]
    assert notice_count(env) == 0
    assert not failed_events(env)
    assert any("uv sync ok" in str(r.get("msg", "")).lower() for r in sync_events(env)), sync_events(env)
    assert not [r for r in sync_events(env) if r.get("notify_owner")]


def test_S2_real_git_two_pushes_two_failed_syncs_two_notices(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    calls: list = []
    pull_new_head(env, ops, runner(2, err=UV_ERR, calls=calls))
    assert calls, "the sync ran after a pull that brought new dependencies"
    assert notice_count(env) == 1
    pull_new_head(env, ops, runner(2, err=UV_ERR))
    assert notice_count(env) == 2, "a failure at a new head notifies again"


def test_S2_real_git_a_good_sync_after_a_pull_sends_nothing(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    pull_new_head(env, ops, runner(0, out="Resolved 30 packages\n"))
    assert notice_count(env) == 0


_STEPS = st.lists(st.tuples(st.integers(0, 2), st.booleans()), min_size=1, max_size=10).map(
    lambda xs: _monotone(xs))


def _monotone(xs):
    """Heads only move forward (that is what a fast-forward pull does): keep the head index non-decreasing."""
    out, cur = [], 0
    for step, ok in xs:
        cur += step
        out.append((cur, ok))
    return out


@settings(max_examples=60, **_SETTINGS)
@given(steps=_STEPS)
def test_S2_property_a_notice_is_sent_at_step_i_iff_it_failed_and_no_earlier_failed_step_had_the_same_head(
        make_env, monkeypatch, tmp_path_factory, steps):
    """S2: notice at step i iff the sync ran, it failed, and no earlier failed step j < i has h_j = h_i.
    W2: the sync runs at step i iff the head is new, or it is the same head and the step before did not succeed (a
    healthy sync is recorded, so the repeat at the same head does nothing; a failed one leaves the record)."""
    env = make_env()
    ops = Ops(tmp_path_factory.mktemp("s2"), monkeypatch, env=env)
    failed_heads: set[int] = set()
    prev = None
    prev_ok = False
    for i, (h, ok) in enumerate(steps):
        before = notice_count(env)
        calls: list = []
        run = runner(0, out="Resolved 30 packages in 3ms\n", calls=calls) if ok else runner(2, err=UV_ERR, calls=calls)
        repeat = prev is not None and h == prev
        if repeat:
            pull_same_head_again(env, ops, run)
        else:
            pull_new_head(env, ops, run)
        ran = not (repeat and prev_ok)
        assert bool(calls) == ran, f"step {i} head {h}: sync ran={bool(calls)}, want {ran}; steps={steps}"
        sent = notice_count(env) - before
        want = 1 if (ran and not ok and h not in failed_heads) else 0
        assert sent == want, f"step {i} head {h} ok={ok}: {sent} notices, want {want}; steps={steps}"
        if ran and not ok:
            failed_heads.add(h)
        prev, prev_ok = h, (ok if ran else True)


# ================================================================================================================
# S3 unchanged: a failed sync never fails the pull and the supervisor still restarts the worker
# ================================================================================================================
def test_S3_a_nonzero_sync_exit_never_turns_a_good_pull_into_a_failure(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    new_sha = ops.world.head(ops.world.pusher)
    results = pull_dep(env, ops, runner(2, err=UV_ERR))
    assert [ok for _p, ok, _t in results] == [True]
    assert Path(results[0][0]).resolve() == ops.repo.resolve()
    assert ops.world.head() == new_sha


def test_S3_a_sync_that_raises_never_turns_a_good_pull_into_a_failure_and_still_reports_the_failed_sync(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    new_sha = ops.world.head(ops.world.pusher)
    results = pull_dep(env, ops, raising(OSError("[WinError 2] cannot find uv")))
    assert [ok for _p, ok, _t in results] == [True]
    assert ops.world.head() == new_sha
    assert notice_count(env) == 1


def test_S3_the_supervisor_restarts_the_worker_after_a_failed_sync(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)

    def pull(*a, **k):
        return pull_new_head(env, ops, runner(2, err=UV_ERR))

    h = Harness([75, 0], pull_result=pull)
    assert h.go() == 0
    assert len(h.spawns) == 2, "the worker is started again even though the dependency sync failed"
    assert h.kinds.count("pull") == 1
    assert notice_count(env) == 1


def test_S3_repeated_updates_with_failed_syncs_keep_restarting_the_worker_and_notify_once(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    n = {"pulls": 0}

    def pull(*a, **k):
        n["pulls"] += 1
        if n["pulls"] == 1:
            return pull_new_head(env, ops, runner(2, err=UV_ERR))
        return pull_same_head_again(env, ops, runner(2, err=UV_ERR))  # the same ops head, failing the same way

    h = Harness([75, 75, 75, 0], pull_result=pull, run_s=1500.0)
    assert h.go() == 0
    assert len(h.spawns) == 4
    assert n["pulls"] == 3
    assert notice_count(env) == 1
