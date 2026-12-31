"""Loop self-update, addendum A: code pulled by something else (spec: selfupdate-spec.md, Addendum A).

What is under test, by name (public surface only):
  autoclip.selfupdate.record_start_heads(conn, cfg, git=...)   stores each repo's current HEAD sha
  autoclip.selfupdate.check_for_update(conn, cfg, now, git=...) also reports a repo whose HEAD differs from the
                                                                recorded start HEAD, even with nothing new upstream
  autoclip.loop.run(...)  calls record_start_heads once at start; run(once=True) does not

Same conventions as test_selfupdate.py (whose helpers are reused): the git runner is `git(args, cwd) -> (rc, out, err)`,
real git only ever runs inside pytest's tmp_path through a guarded runner, and `selfupdate.repos` is replaced with the
temp clones.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from test_selfupdate import (  # noqa: F401  (env, world, git_in_tmp_only, loop_env are pytest fixtures)
    NOW, CountingHeavy, FakeGit, Oracle, World, env, g, git_in_tmp_only, guarded_git, install_heavy, install_oracle,
    kv_last_check, loop_env, run_in_thread, set_last_check, set_repos, temp_repo_dirs, world,
)

HEAD_A = "a" * 40
HEAD_B = "b" * 40
HEAD_C = "c" * 40


def reported(got) -> list[Path]:
    return [Path(x).resolve() for x in got]


def someone_else_pulls(w: World) -> str:
    """The remote desk task (or a person) runs `git pull` in the clone the worker runs from. Returns the new HEAD."""
    g(w.repo, "pull", "-q", "--ff-only")
    return w.head()


class FailingGit:
    """FakeGit that fails (non-zero exit, or raising) for the repos in `broken`, answers normally for the rest."""

    def __init__(self, inner: FakeGit, broken: list[Path], mode: str = "rc") -> None:
        self.inner = inner
        self.broken = {str(Path(p).resolve()) for p in broken}
        self.mode = mode
        self.calls: list = []

    def __call__(self, args, cwd):
        self.calls.append((tuple(map(str, args)), str(Path(cwd).resolve())))
        if str(Path(cwd).resolve()) in self.broken:
            if self.mode == "raise":
                raise OSError("git is not installed on this machine")
            return 128, "", "fatal: not a git repository (or any of the parent directories): .git\n"
        return self.inner(args, cwd)


# ================================================================================================================
# real git: a pull done by someone else
# ================================================================================================================
def test_a_pull_by_someone_else_after_start_is_reported_even_though_upstream_has_nothing_new(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    git = guarded_git(tmp_path)
    env.cfg.update_check_min = 10
    selfupdate.record_start_heads(env.conn, env.cfg, git=git)
    start = world.head()

    new = world.push_commit()
    assert someone_else_pulls(world) == new != start
    assert g(world.repo, "rev-list", "--count", "HEAD..@{u}").strip() == "0", "setup: upstream is level with HEAD now"

    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git)
    assert reported(got) == [world.repo.resolve()], "the running code is older than HEAD: the repo must be reported"
    assert all(isinstance(x, str) for x in got)
    assert world.head() == new, "the check itself must not move the clone"


def test_without_a_recorded_head_a_pull_by_someone_else_is_not_reported(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    git = guarded_git(tmp_path)
    env.cfg.update_check_min = 10
    new = world.push_commit()
    assert someone_else_pulls(world) == new
    assert selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git) == [], "only the upstream rule applies"


def test_nothing_is_reported_when_head_is_unchanged_and_upstream_is_level(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    git = guarded_git(tmp_path)
    env.cfg.update_check_min = 10
    selfupdate.record_start_heads(env.conn, env.cfg, git=git)
    assert selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git) == []
    assert selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=11), git=git) == []
    assert selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(hours=3), git=git) == []


def test_with_a_recorded_head_new_upstream_commits_are_still_reported_by_the_upstream_rule(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    git = guarded_git(tmp_path)
    env.cfg.update_check_min = 10
    selfupdate.record_start_heads(env.conn, env.cfg, git=git)
    world.push_commit()
    assert reported(selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git)) == [world.repo.resolve()]


def test_without_a_recorded_head_new_upstream_commits_are_reported_as_before(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10
    world.push_commit()
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))
    assert reported(got) == [world.repo.resolve()]


def test_only_the_repo_that_was_pulled_is_reported(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops, eng = World(tmp_path, "ops"), World(tmp_path, "eng")
    set_repos(monkeypatch, [ops.repo, eng.repo])
    git = guarded_git(tmp_path)
    env.cfg.update_check_min = 10
    selfupdate.record_start_heads(env.conn, env.cfg, git=git)

    eng.push_commit()
    someone_else_pulls(eng)
    assert reported(selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git)) == [eng.repo.resolve()]

    ops.push_commit()
    someone_else_pulls(ops)
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=11), git=git)
    assert sorted(reported(got)) == sorted([ops.repo.resolve(), eng.repo.resolve()])


def test_a_pulled_repo_keeps_being_reported_until_the_worker_restarts_and_records_again(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    git = guarded_git(tmp_path)
    env.cfg.update_check_min = 10
    selfupdate.record_start_heads(env.conn, env.cfg, git=git)
    world.push_commit()
    someone_else_pulls(world)

    assert reported(selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git)) == [world.repo.resolve()]
    assert reported(selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=11), git=git)) == [
        world.repo.resolve()], "the old code is still running, so it is still reported"

    selfupdate.record_start_heads(env.conn, env.cfg, git=git)  # the worker restarted on the new code
    assert selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=22), git=git) == []


def test_the_recorded_head_survives_a_new_process_and_a_new_connection(env, monkeypatch, tmp_path, world):
    from autoclip import db, selfupdate

    set_repos(monkeypatch, [world.repo])
    git = guarded_git(tmp_path)
    env.cfg.update_check_min = 10
    selfupdate.record_start_heads(env.conn, env.cfg, git=git)
    env.conn.close()
    conn2 = db.connect(env.cfg)
    try:
        world.push_commit()
        someone_else_pulls(world)
        assert reported(selfupdate.check_for_update(conn2, env.cfg, NOW, git=git)) == [world.repo.resolve()]
    finally:
        conn2.close()


def test_recording_only_reads_the_repo(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    git = guarded_git(tmp_path)
    before = world.head()
    selfupdate.record_start_heads(env.conn, env.cfg, git=git)
    assert world.head() == before and world.porcelain().strip() == ""
    writers = {"pull", "fetch", "push", "reset", "checkout", "merge", "commit", "clean", "add"}
    used = {next((x for x in a if not x.startswith("-")), "") for a, _ in git.calls}
    assert not (used & writers), used


# ================================================================================================================
# scripted git: throttle, update_check_min=0, failures
# ================================================================================================================
def scripted(monkeypatch, tmp_path, *names, head=HEAD_A):
    dirs = temp_repo_dirs(tmp_path, *names)
    set_repos(monkeypatch, dirs)
    git = FakeGit()
    for d in dirs:
        git.repo(d, head=head, upstream=head, ahead=0)
    return dirs, git


def pulled(git: FakeGit, d: Path, head=HEAD_B) -> None:
    """Someone else pulled: HEAD moved to the upstream tip, nothing new upstream."""
    git.repo(d, head=head, upstream=head, ahead=0)


def test_the_head_check_obeys_the_throttle(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    (a,), git = scripted(monkeypatch, tmp_path, "a")
    env.cfg.update_check_min = 10
    selfupdate.record_start_heads(env.conn, env.cfg, git=git)
    pulled(git, a)
    set_last_check(env, NOW - timedelta(minutes=2))
    calls_before = len(git.calls)

    assert selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git) == []
    assert len(git.calls) == calls_before, "inside the window there is no git at all"
    assert kv_last_check(env) == NOW - timedelta(minutes=2)
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=9), git=git)
    assert reported(got) == [a.resolve()], "11 minutes after the last check the pull is seen"


def test_the_head_check_is_due_on_the_first_ever_check_and_stamps_the_time(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    (a,), git = scripted(monkeypatch, tmp_path, "a")
    env.cfg.update_check_min = 10
    selfupdate.record_start_heads(env.conn, env.cfg, git=git)
    pulled(git, a)
    assert kv_last_check(env) is None
    assert reported(selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git)) == [a.resolve()]
    assert kv_last_check(env) is not None
    # now throttled again, even though HEAD still differs from the recorded one
    assert selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=3), git=git) == []


def test_update_check_min_zero_disables_the_head_check_too(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    (a,), git = scripted(monkeypatch, tmp_path, "a")
    env.cfg.update_check_min = 0
    selfupdate.record_start_heads(env.conn, env.cfg, git=git)
    pulled(git, a)
    calls_before = len(git.calls)
    for minutes in (0, 11, 600):
        assert selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=minutes), git=git) == []
    assert len(git.calls) == calls_before, "no git calls at all when the check is disabled"


def test_a_repo_with_no_recorded_head_gets_only_the_upstream_comparison(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    (a,), git = scripted(monkeypatch, tmp_path, "a")
    env.cfg.update_check_min = 10
    pulled(git, a)  # HEAD is not what it was at some earlier time, but nothing was ever recorded
    assert selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git) == []
    git.repo(a, head=HEAD_B, upstream=HEAD_C, ahead=2)
    assert reported(selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=11), git=git)) == [a.resolve()]


def test_recording_a_failing_git_never_raises_and_stores_nothing_that_could_cause_a_false_report(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    (a, b), inner = scripted(monkeypatch, tmp_path, "a", "b")
    env.cfg.update_check_min = 10
    selfupdate.record_start_heads(env.conn, env.cfg, git=FailingGit(inner, [a, b], "rc"))
    selfupdate.record_start_heads(env.conn, env.cfg, git=FailingGit(inner, [a, b], "raise"))
    # git works again and HEAD never moved: a failed record must not have stored garbage that now differs from HEAD
    assert selfupdate.check_for_update(env.conn, env.cfg, NOW, git=inner) == []


@pytest.mark.parametrize("mode", ["rc", "raise"])
def test_a_repo_whose_head_could_not_be_recorded_is_left_to_the_upstream_rule_while_the_other_repo_works(env, monkeypatch, tmp_path, mode):
    from autoclip import selfupdate

    (a, b), inner = scripted(monkeypatch, tmp_path, "a", "b")
    env.cfg.update_check_min = 10
    selfupdate.record_start_heads(env.conn, env.cfg, git=FailingGit(inner, [a], mode))
    pulled(inner, a)
    pulled(inner, b)
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=inner)
    assert reported(got) == [b.resolve()], "a has no recorded head (git failed), b has one and was pulled"


def test_recording_with_nothing_to_record_does_not_raise(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    set_repos(monkeypatch, [])
    selfupdate.record_start_heads(env.conn, env.cfg, git=FakeGit())


# ================================================================================================================
# loop.run
# ================================================================================================================
class RecordSpy:
    """Stands in for selfupdate.record_start_heads and shares an event list with a spy on loop.tick."""

    def __init__(self, events: list) -> None:
        self.events = events
        self.calls: list = []

    def __call__(self, *a, **k):
        self.calls.append((a, k))
        self.events.append("record")


def install_spies(monkeypatch):
    from autoclip import loop, selfupdate
    from loopkit import _patch_everywhere

    events: list[str] = []
    spy = RecordSpy(events)
    _patch_everywhere(monkeypatch, selfupdate.record_start_heads, spy)
    monkeypatch.setattr(selfupdate, "record_start_heads", spy)
    real_tick = loop.tick

    def tick_spy(*a, **k):
        events.append("tick")
        return real_tick(*a, **k)

    monkeypatch.setattr(loop, "tick", tick_spy)
    return spy, events


def test_run_records_the_start_heads_once_before_the_first_tick(loop_env, monkeypatch):
    from autoclip import loop

    env = loop_env
    install_heavy(monkeypatch, CountingHeavy())
    install_oracle(monkeypatch, Oracle(when=lambda: False))
    spy, events = install_spies(monkeypatch)
    box = run_in_thread(loop, env.cfg, max_ticks=3, sleep=lambda _s: None)
    assert "exc" not in box, box.get("exc")
    assert "hung" not in box and box["code"] == 0
    assert len(spy.calls) == 1, "once per run, not once per tick"
    assert events[0] == "record", events
    assert events.count("tick") >= 3


def test_run_once_does_not_record_start_heads(loop_env, monkeypatch):
    from autoclip import loop

    env = loop_env
    install_heavy(monkeypatch, CountingHeavy())
    install_oracle(monkeypatch, Oracle(when=lambda: False))
    spy, events = install_spies(monkeypatch)
    box = run_in_thread(loop, env.cfg, once=True, sleep=lambda _s: None)
    assert "exc" not in box, box.get("exc")
    assert "hung" not in box and box["code"] == 0
    assert spy.calls == []
    assert "record" not in events


def test_a_second_run_in_the_same_process_records_again(loop_env, monkeypatch):
    from autoclip import loop

    env = loop_env
    install_heavy(monkeypatch, CountingHeavy())
    install_oracle(monkeypatch, Oracle(when=lambda: False))
    spy, _events = install_spies(monkeypatch)
    for _ in range(2):
        box = run_in_thread(loop, env.cfg, max_ticks=1, sleep=lambda _s: None)
        assert "exc" not in box and "hung" not in box and box["code"] == 0
    assert len(spy.calls) == 2


def test_end_to_end_a_run_records_the_heads_so_a_later_pull_by_someone_else_is_seen(loop_env, monkeypatch, tmp_path, world,
                                                                                    git_in_tmp_only):
    from autoclip import loop, selfupdate

    env = loop_env
    install_heavy(monkeypatch, CountingHeavy())
    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10
    box = run_in_thread(loop, env.cfg, max_ticks=1, sleep=lambda _s: None)
    assert "exc" not in box, box.get("exc")
    assert "hung" not in box and box["code"] == 0

    world.push_commit()
    someone_else_pulls(world)
    set_last_check(env, NOW - timedelta(minutes=30))
    git = guarded_git(tmp_path)
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git)
    assert reported(got) == [world.repo.resolve()], "loop.run must have recorded the start head"
