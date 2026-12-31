"""Stale index.lock (docs/INVARIANTS.md, PC2). Written from the rule text and the public contract only.

PC2: let r be the result PC1 gives, L = <repo>/.git/index.lock and age(L) = now minus its modification time.
`selfupdate.pull_ff(call, repo)` returns r unchanged unless r failed, its text contains `index.lock`, `repo` was
given, L exists and age(L) >= 600 s. Then L is renamed to `index.lock.stale-<mtime in whole seconds>` beside it
(never deleted), and exactly one more call is made, whose result is returned as it is. A younger lock is never
touched. A failed rename returns r. `set_aside_stale_lock(repo, now_s=None)` returns the new path or None and never
raises. The remote desk tick and the self-update both pass their repo, and both give one pull 120 s.

The real git tests use a real clone that is behind its origin and a real leftover lock file.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path

import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st

from test_hardening import capture, errors_text, git_sub  # noqa: F401  (capture is a fixture)
from test_pull_clash import CLASH, OK, Script, pull_of
from test_remote import Desk, World as DeskWorld, cmd  # noqa: F401
from test_selfupdate import (World, env, guarded_git, run_cmd_ok, set_repos,  # noqa: F401
                             temp_repo_dirs)

LOCKED = (128, "", "fatal: Unable to create '/srv/r/.git/index.lock': File exists.\n\n"
                   "Another git process seems to be running in this repository.\n")
LEFTOVER = b"DIRC half written by a git that was killed\x00\x01"


def selfupdate_mod():
    from autoclip import selfupdate

    return selfupdate


def make_repo_dir(base: Path, name: str = "r") -> Path:
    repo = base / name
    (repo / ".git").mkdir(parents=True)
    return repo


def leave_lock(repo: Path, age_s: float, content: bytes = LEFTOVER) -> tuple[Path, int]:
    """A leftover .git/index.lock whose modification time is `age_s` seconds ago. Returns it and its whole mtime."""
    lock = repo / ".git" / "index.lock"
    lock.write_bytes(content)
    mtime = int(time.time() - age_s) + 0.25
    os.utime(lock, (mtime, mtime))
    return lock, int(mtime)


def lock_files(repo: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in (repo / ".git").glob("index.lock*")}


def set_aside_name(mtime: int) -> str:
    return f"index.lock.stale-{mtime}"


@pytest.fixture
def no_delete(monkeypatch):
    """Records every attempt to delete an index.lock or a set-aside copy of it, by any of the usual calls."""
    seen: list[str] = []

    def guard(real):
        def inner(path, *a, **k):
            if "index.lock" in str(path):
                seen.append(str(path))
            return real(path, *a, **k)

        return inner

    monkeypatch.setattr(os, "remove", guard(os.remove))
    monkeypatch.setattr(os, "unlink", guard(os.unlink))
    real_path_unlink = Path.unlink
    monkeypatch.setattr(Path, "unlink", lambda self, *a, **k: guard(real_path_unlink)(self, *a, **k))
    return seen


# ================================================================================================================
# the numbers
# ================================================================================================================
def test_the_lock_age_and_the_pull_timeouts():
    from autoclip import remote, selfupdate

    assert selfupdate.STALE_LOCK_S == 600
    assert remote.PULL_TIMEOUT_S == 120
    assert selfupdate.GIT_TIMEOUT_S == 120
    assert max(remote.PULL_TIMEOUT_S, selfupdate.GIT_TIMEOUT_S) < selfupdate.STALE_LOCK_S


def test_the_tick_really_gives_git_pull_120_seconds(desk_env, capture):
    desk_env.tick(git=None)
    seen = {c["timeout"] for c in capture.git_calls() if git_sub(c["argv"]) == "pull"}
    assert seen == {120}, capture.git_calls()


def test_the_self_update_really_gives_git_pull_120_seconds(env, monkeypatch, tmp_path, capture):
    (repo,) = temp_repo_dirs(tmp_path, "a")
    set_repos(monkeypatch, [repo])
    selfupdate_mod().pull_all(env.cfg, run_cmd=run_cmd_ok([]))
    seen = {c["timeout"] for c in capture.git_calls() if git_sub(c["argv"]) == "pull"}
    assert seen == {120}, capture.git_calls()


@pytest.fixture
def desk_env(make_env, tmp_path, monkeypatch):
    return Desk(make_env(), tmp_path, monkeypatch)


# ================================================================================================================
# set_aside_stale_lock
# ================================================================================================================
@pytest.mark.parametrize("age", [600, 601, 3600, 30 * 86400])
def test_an_old_lock_is_renamed_beside_itself_with_its_mtime_and_its_bytes(tmp_path, no_delete, age):
    repo = make_repo_dir(tmp_path)
    lock = repo / ".git" / "index.lock"
    lock.write_bytes(LEFTOVER)
    os.utime(lock, (1_700_000_000, 1_700_000_000))

    new = selfupdate_mod().set_aside_stale_lock(repo, now_s=1_700_000_000 + age)

    assert new == repo / ".git" / "index.lock.stale-1700000000"
    assert lock_files(repo) == {"index.lock.stale-1700000000": LEFTOVER}
    assert no_delete == []


def test_the_name_cuts_the_mtime_down_to_whole_seconds(tmp_path):
    repo = make_repo_dir(tmp_path)
    lock = repo / ".git" / "index.lock"
    lock.write_bytes(LEFTOVER)
    os.utime(lock, (1_700_000_000.75, 1_700_000_000.75))

    new = selfupdate_mod().set_aside_stale_lock(repo, now_s=1_700_000_000.75 + 3600)

    assert new == repo / ".git" / "index.lock.stale-1700000000"
    assert lock_files(repo) == {"index.lock.stale-1700000000": LEFTOVER}


@pytest.mark.parametrize("age", [-3600, 0, 1, 120, 599, 599.9])
def test_a_young_lock_is_never_touched(tmp_path, no_delete, age):
    repo = make_repo_dir(tmp_path)
    lock = repo / ".git" / "index.lock"
    lock.write_bytes(LEFTOVER)
    os.utime(lock, (1_700_000_000, 1_700_000_000))

    assert selfupdate_mod().set_aside_stale_lock(repo, now_s=1_700_000_000 + age) is None

    assert lock_files(repo) == {"index.lock": LEFTOVER}
    assert lock.stat().st_mtime == 1_700_000_000
    assert no_delete == []


def test_without_now_the_clock_is_used(tmp_path):
    old = make_repo_dir(tmp_path, "old")
    young = make_repo_dir(tmp_path, "young")
    _, mtime = leave_lock(old, 700)
    leave_lock(young, 500)
    assert selfupdate_mod().set_aside_stale_lock(old) == old / ".git" / set_aside_name(mtime)
    assert selfupdate_mod().set_aside_stale_lock(young) is None
    assert set(lock_files(young)) == {"index.lock"}


def test_nothing_to_do_returns_none_and_never_raises(tmp_path):
    set_aside = selfupdate_mod().set_aside_stale_lock
    no_lock = make_repo_dir(tmp_path, "no-lock")
    no_git = tmp_path / "plain-folder"
    no_git.mkdir()
    git_is_a_file = tmp_path / "linked-worktree"
    git_is_a_file.mkdir()
    (git_is_a_file / ".git").write_text("gitdir: /somewhere/else\n")
    for repo in (no_lock, no_git, git_is_a_file, tmp_path / "does-not-exist"):
        assert set_aside(repo) is None, repo
    assert lock_files(no_lock) == {}


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs a folder that refuses a rename")
def test_a_rename_that_fails_returns_none_keeps_the_lock_and_pulls_no_more(tmp_path, no_delete):
    repo = make_repo_dir(tmp_path)
    leave_lock(repo, 3600)
    (repo / ".git").chmod(0o500)
    try:
        assert selfupdate_mod().set_aside_stale_lock(repo) is None
        call = Script([LOCKED, OK])
        assert selfupdate_mod().pull_ff(call, repo) == LOCKED
        assert call.calls == 1
    finally:
        (repo / ".git").chmod(0o700)
    assert lock_files(repo) == {"index.lock": LEFTOVER}
    assert no_delete == []


# ================================================================================================================
# pull_ff
# ================================================================================================================
@pytest.mark.parametrize("stream", ["out", "err"])
@pytest.mark.parametrize("rc", [1, 128, -9])
def test_a_failure_that_names_the_lock_sets_it_aside_and_pulls_once_more(tmp_path, no_delete, rc, stream):
    repo = make_repo_dir(tmp_path)
    _, mtime = leave_lock(repo, 3600)
    failed = (rc, LOCKED[2], "") if stream == "out" else (rc, "", LOCKED[2])
    present_at_retry = []

    def call():
        call.n += 1
        present_at_retry.append((repo / ".git" / "index.lock").exists())
        return failed if call.n == 1 else OK

    call.n = 0
    assert selfupdate_mod().pull_ff(call, repo) == OK
    assert present_at_retry == [True, False]
    assert lock_files(repo) == {set_aside_name(mtime): LEFTOVER}
    assert no_delete == []


@pytest.mark.parametrize("second", [LOCKED, CLASH, (1, "", "fatal: Not possible to fast-forward, aborting.\n"),
                                    (124, "", "timed out after 120s")],
                         ids=["locked-again", "clash", "not-ff", "timeout"])
def test_the_extra_call_is_returned_as_it_is(tmp_path, second):
    repo = make_repo_dir(tmp_path)
    leave_lock(repo, 3600)

    def call():
        call.n += 1
        if call.n == 1:
            return LOCKED
        assert call.n == 2, "only one more call is allowed"
        leave_lock(repo, 3600, b"a new one")  # even a new old lock does not buy a third pull
        return second

    call.n = 0
    assert selfupdate_mod().pull_ff(call, repo) == second
    assert call.n == 2
    assert lock_files(repo)["index.lock"] == b"a new one"


@pytest.mark.parametrize("clashes", [1, 2])
def test_the_lock_is_looked_at_after_the_clash_retries(tmp_path, clashes):
    repo = make_repo_dir(tmp_path)
    leave_lock(repo, 3600)
    call = Script([CLASH] * clashes + [LOCKED, OK, OK])
    assert selfupdate_mod().pull_ff(call, repo) == OK
    assert call.calls == clashes + 2
    assert "index.lock" not in lock_files(repo)


@pytest.mark.parametrize("result", [
    (1, "", "fatal: Not possible to fast-forward, aborting.\n"),
    (128, "", "fatal: unable to access 'https://example.invalid/r.git/': Could not resolve host\n"),
    (128, "", "error: cannot lock ref 'refs/remotes/origin/main': main.lock exists\n"),
    (124, "", "timed out after 120s"),
    (0, "warning: removed stale index.lock\n", ""),
    (0, "Fast-forward\n", "note: index.lock\n"),
    OK,
], ids=["not-ff", "network", "other-lock", "timeout", "ok-out", "ok-err", "ok"])
def test_a_result_that_is_not_a_failure_naming_the_lock_leaves_an_old_lock_alone(tmp_path, result):
    repo = make_repo_dir(tmp_path)
    leave_lock(repo, 3600)
    call = Script([result, OK])
    assert selfupdate_mod().pull_ff(call, repo) == result
    assert call.calls == 1
    assert lock_files(repo) == {"index.lock": LEFTOVER}


def test_without_a_repo_nothing_is_touched_even_in_the_current_folder(tmp_path, monkeypatch):
    repo = make_repo_dir(tmp_path)
    leave_lock(repo, 3600)
    monkeypatch.chdir(repo)
    for args in ((), (None,)):
        call = Script([LOCKED, OK])
        assert selfupdate_mod().pull_ff(call, *args) == LOCKED
        assert call.calls == 1
    assert lock_files(repo) == {"index.lock": LEFTOVER}


def test_a_young_lock_gets_no_second_pull(tmp_path):
    repo = make_repo_dir(tmp_path)
    leave_lock(repo, 590)
    call = Script([LOCKED, OK])
    assert selfupdate_mod().pull_ff(call, repo) == LOCKED
    assert call.calls == 1
    assert lock_files(repo) == {"index.lock": LEFTOVER}


def test_no_lock_file_no_second_pull(tmp_path):
    repo = make_repo_dir(tmp_path)
    call = Script([LOCKED, OK])
    assert selfupdate_mod().pull_ff(call, repo) == LOCKED
    assert call.calls == 1


def test_an_exception_of_the_extra_call_passes_through(tmp_path):
    repo = make_repo_dir(tmp_path)
    leave_lock(repo, 3600)
    boom = OSError("git vanished")
    call = Script([LOCKED, boom])
    with pytest.raises(OSError) as caught:
        selfupdate_mod().pull_ff(call, repo)
    assert caught.value is boom


# ================================================================================================================
# PC2, generated
# ================================================================================================================
results = st.sampled_from([
    OK,
    (0, "Already up to date.\n", "note: index.lock\n"),
    LOCKED,
    (1, LOCKED[2], ""),
    CLASH,
    (1, "", "fatal: Not possible to fast-forward, aborting.\n"),
    (124, "", "timed out after 120s"),
])
ages = st.one_of(st.none(),  # no lock file at all
                 st.integers(min_value=-5000, max_value=590), st.integers(min_value=610, max_value=10**7))


@seed(20261230)
@settings(max_examples=300, deadline=None, database=None)
@given(seq=st.lists(results, min_size=5, max_size=5), age=ages, given_repo=st.booleans(),
       exact_age=st.one_of(st.integers(min_value=590, max_value=610), st.integers(min_value=-100, max_value=10**6)))
def test_PC2_property_a_stale_lock_is_set_aside_and_pulled_past_exactly_as_the_rule_says(seq, age, given_repo,
                                                                                        exact_age):
    selfupdate = selfupdate_mod()
    base = Path(tempfile.mkdtemp(prefix="pc2-"))
    try:
        repo = make_repo_dir(base)
        mtime = leave_lock(repo, age)[1] if age is not None else None

        # PC1: the result the rule starts from, and how many calls it took
        is_clash = [r == CLASH for r in seq]
        n = next((i for i in range(1, 4) if not is_clash[i - 1]), 3)
        r = seq[n - 1]
        stale = (r[0] != 0 and "index.lock" in r[1] + r[2] and given_repo and age is not None and age >= 600)

        call = Script(seq[: n + 1] if stale else seq[:n])  # one call more fails inside Script
        got = selfupdate.pull_ff(call, repo) if given_repo else selfupdate.pull_ff(call)

        assert got == (seq[n] if stale else r)
        assert call.calls == n + (1 if stale else 0)
        if age is None:
            assert lock_files(repo) == {}
        else:
            assert lock_files(repo) == {set_aside_name(mtime) if stale else "index.lock": LEFTOVER}

        # the age bound itself, with a given clock
        other = make_repo_dir(base, "exact")
        lock = other / ".git" / "index.lock"
        lock.write_bytes(LEFTOVER)
        os.utime(lock, (1_700_000_000, 1_700_000_000))
        new = selfupdate.set_aside_stale_lock(other, now_s=1_700_000_000 + exact_age)
        if exact_age >= 600:
            assert new == other / ".git" / "index.lock.stale-1700000000"
            assert lock_files(other) == {"index.lock.stale-1700000000": LEFTOVER}
        else:
            assert new is None
            assert lock_files(other) == {"index.lock": LEFTOVER}
    finally:
        shutil.rmtree(base, ignore_errors=True)


# ================================================================================================================
# real git, real leftover lock, both callers
# ================================================================================================================
def recording_git(root: Path, repo: Path):
    inner = guarded_git(root)
    pulls: list[tuple[int, str, str]] = []

    def run(args, cwd):
        result = inner(args, cwd)
        if "pull" in [str(a) for a in args] and Path(cwd).resolve() == repo.resolve():
            pulls.append(result)
        return result

    run.pulls = pulls
    return run


def test_real_git_really_fails_on_a_leftover_lock(tmp_path):
    w = World(tmp_path)
    w.push_commit()
    old = w.head()
    leave_lock(w.repo, 3600)
    rc, out, err = guarded_git(tmp_path)(["pull", "--ff-only"], w.repo)
    assert rc != 0 and "index.lock" in out + err
    assert w.head() == old


def test_real_git_self_update_pulls_past_an_old_lock(env, monkeypatch, tmp_path, no_delete):
    w = World(tmp_path)
    new = w.push_commit("feature.txt", "shipped\n")
    _, mtime = leave_lock(w.repo, 3600)
    set_repos(monkeypatch, [w.repo])
    git = recording_git(tmp_path, w.repo)

    ((_, ok, text),) = selfupdate_mod().pull_all(env.cfg, git=git, run_cmd=run_cmd_ok([]))

    assert ok is True, text
    assert w.head() == new
    assert (w.repo / "feature.txt").read_text() == "shipped\n"
    assert lock_files(w.repo) == {set_aside_name(mtime): LEFTOVER}
    assert [r[0] == 0 for r in git.pulls] == [False, True]
    assert no_delete == []


def test_real_git_self_update_leaves_a_young_lock_alone(env, monkeypatch, tmp_path):
    w = World(tmp_path)
    w.push_commit()
    old = w.head()
    lock, mtime = leave_lock(w.repo, 300)
    set_repos(monkeypatch, [w.repo])
    git = recording_git(tmp_path, w.repo)

    ((_, ok, text),) = selfupdate_mod().pull_all(env.cfg, git=git, run_cmd=run_cmd_ok([]))

    assert ok is False and "index.lock" in text, text
    assert w.head() == old
    assert lock_files(w.repo) == {"index.lock": LEFTOVER}
    assert int(lock.stat().st_mtime) == mtime
    assert len(git.pulls) == 1


def test_real_git_self_update_passes_each_repo_its_own_path(env, monkeypatch, tmp_path):
    a = World(tmp_path, "a")
    b = World(tmp_path, "b")
    new_a, new_b = a.push_commit(), b.push_commit()
    leave_lock(a.repo, 3600)
    leave_lock(b.repo, 3600)
    set_repos(monkeypatch, [a.repo, b.repo])

    found = selfupdate_mod().pull_all(env.cfg, git=guarded_git(tmp_path), run_cmd=run_cmd_ok([]))

    assert [ok for _, ok, _ in found] == [True, True], found
    assert a.head() == new_a and b.head() == new_b


def tick_world(make_env, tmp_path, monkeypatch):
    env_ = make_env()
    ops = DeskWorld(tmp_path, "ops")
    eng = DeskWorld(tmp_path, "eng")
    d = Desk(env_, tmp_path, monkeypatch)
    d.patch_repos(ops.repo, eng.repo)
    new = ops.push_commands([cmd("after-lock", "clean")])
    return d, ops, new


def test_real_git_tick_pulls_past_an_old_lock(make_env, tmp_path, monkeypatch, no_delete):
    d, ops, new = tick_world(make_env, tmp_path, monkeypatch)
    _, mtime = leave_lock(ops.repo, 3600)
    git = recording_git(tmp_path, ops.repo)

    status = d.tick(git=git)

    assert pull_of(status)["ok"] is True, status
    assert errors_text(status) == ""
    assert ops.head() == new
    assert d.runner.actions == ["clean"], "the command that arrived with the pull runs"
    assert lock_files(ops.repo) == {set_aside_name(mtime): LEFTOVER}
    assert [r[0] == 0 for r in git.pulls] == [False, True]
    assert no_delete == []


def test_real_git_tick_leaves_a_young_lock_alone_and_reports_it(make_env, tmp_path, monkeypatch):
    d, ops, _new = tick_world(make_env, tmp_path, monkeypatch)
    old = ops.head()
    leave_lock(ops.repo, 300)
    git = recording_git(tmp_path, ops.repo)

    status = d.tick(git=git)

    assert pull_of(status)["ok"] is False
    assert "index.lock" in errors_text(status)
    assert ops.head() == old
    assert d.runner.actions == []
    assert lock_files(ops.repo) == {"index.lock": LEFTOVER}
    assert len(git.pulls) == 1
