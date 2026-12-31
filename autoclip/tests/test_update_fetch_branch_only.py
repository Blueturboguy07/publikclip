"""Update check fetches only the checked-out branch's upstream (spec: ROUND-SPEC.md).

What is under test, by name (public surface only):
  autoclip.selfupdate.UPDATE_EXIT
  autoclip.selfupdate.check_for_update(conn, cfg, now, git=...)
  autoclip.selfupdate.pull_all(cfg, git=..., run_cmd=...)
  autoclip.selfupdate.supervise(argv, spawn=..., pull=..., sleep=..., clock=...)
  autoclip.selfupdate.record_start_heads(conn, cfg, git=...)
  autoclip.loop.run(...)

Every test uses real local git repositories inside pytest's tmp_path (a bare remote, the clone
the loop runs from, and a second clone that pushes commits to branches). No fake git is used.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from test_selfupdate import (  # noqa: F401  (pytest fixtures imported for injection)
    NOW,
    CountingHeavy,
    Harness,
    World,
    env,
    g,
    git_in_tmp_only,
    guarded_git,
    install_heavy,
    kv_last_check,
    log_records,
    loop_env,
    run_cmd_ok,
    run_in_thread,
    set_repos,
    sh_git,
    update_records,
    world,
)


# ----------------------------------------------------------------------------------------------------------------
# real git helpers
# ----------------------------------------------------------------------------------------------------------------
def reported(got) -> list[Path]:
    return [Path(x).resolve() for x in got]


def ref_sha(repo: Path, ref: str) -> str | None:
    rc, out, _err = sh_git(["rev-parse", "--verify", "--quiet", ref], repo)
    return out.strip() if rc == 0 else None


def lock_ref(repo: Path, ref: str) -> Path:
    """Create a real git ref lock file (e.g. .git/refs/remotes/origin/pc-status.lock)."""
    p = repo / ".git" / f"{ref}.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("locked by another process" + chr(10), encoding="utf-8")
    return p


def push_to_branch(w: World, branch: str, filename: str, text: str = "data", remote: str = "origin") -> str:
    """Commit and push one file on `branch` from `w.pusher`, then restore `w.pusher` to `main`."""
    rc, _out, _err = sh_git(["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], w.pusher)
    if rc == 0:
        g(w.pusher, "checkout", "-q", branch)
    else:
        g(w.pusher, "checkout", "-q", "-b", branch)
    (w.pusher / filename).write_text(text + chr(10), encoding="utf-8")
    g(w.pusher, "add", filename)
    g(w.pusher, "commit", "-q", "-m", f"update {branch}: {filename}")
    g(w.pusher, "push", "-q", remote, branch)
    sha = w.head(w.pusher)
    g(w.pusher, "checkout", "-q", "main")
    return sha


def fetch_failed_records(env) -> list[dict]:
    """Return log records whose message indicates an update fetch failure."""
    out: list[dict] = []
    for r in log_records(env):
        if "update fetch failed" in str(r.get("msg", "")).lower():
            out.append(r)
    return out


def record_text(rec: dict) -> str:
    """Concatenate all string values in a log record for error-text assertions."""
    parts = [str(v) for v in rec.values() if isinstance(v, (str, int, float))]
    return " ".join(parts)


# ================================================================================================================
# Behaviour 1: fetches only the upstream of the checked-out branch (configured remote and branch)
# ================================================================================================================
def test_fetch_uses_configured_non_default_remote_and_branch(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    w = World(tmp_path, "custom")
    # Create branches `prod` and `pc-status` on the bare remote before renaming it to `upstream`.
    push_to_branch(w, "prod", "prod0.txt", "v0")
    old_status = push_to_branch(w, "pc-status", "status0.txt", "s0")

    # Reconfigure the clone: remote is `upstream`, checked-out local branch `work` tracks `upstream/prod`,
    # and `origin` points to a nonexistent path so fetching `origin` would fail.
    g(w.repo, "remote", "rename", "origin", "upstream")
    g(w.repo, "remote", "add", "origin", str(tmp_path / "broken-origin.git"))
    g(w.repo, "fetch", "-q", "upstream")
    g(w.repo, "checkout", "-q", "-b", "work", "--track", "upstream/prod")

    # Advance both `prod` and `pc-status` on the bare remote, and lock `upstream/pc-status` locally.
    new_prod = push_to_branch(w, "prod", "prod1.txt", "v1")
    push_to_branch(w, "pc-status", "status1.txt", "s1")
    lock_ref(w.repo, "refs/remotes/upstream/pc-status")

    set_repos(monkeypatch, [w.repo])
    env.cfg.update_check_min = 10
    git = guarded_git(tmp_path)

    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git)
    assert reported(got) == [w.repo.resolve()], "must detect the new commit on configured upstream/prod"
    assert ref_sha(w.repo, "refs/remotes/upstream/prod") == new_prod
    assert ref_sha(w.repo, "refs/remotes/upstream/pc-status") == old_status
    assert fetch_failed_records(env) == []


def test_fetch_handles_slash_in_upstream_branch_name(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    w = World(tmp_path, "slash")
    push_to_branch(w, "release/v2", "rel0.txt", "r0")
    old_status = push_to_branch(w, "pc-status", "st0.txt", "s0")
    w.fetch()
    old_main = ref_sha(w.repo, "refs/remotes/origin/main")
    g(w.repo, "checkout", "-q", "-b", "release/v2", "--track", "origin/release/v2")

    new_rel = push_to_branch(w, "release/v2", "rel1.txt", "r1")
    w.push_commit("main1.txt", "m1")
    push_to_branch(w, "pc-status", "st1.txt", "s1")
    lock_ref(w.repo, "refs/remotes/origin/pc-status")

    set_repos(monkeypatch, [w.repo])
    env.cfg.update_check_min = 10
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))

    assert reported(got) == [w.repo.resolve()]
    assert ref_sha(w.repo, "refs/remotes/origin/release/v2") == new_rel
    assert ref_sha(w.repo, "refs/remotes/origin/pc-status") == old_status
    assert ref_sha(w.repo, "refs/remotes/origin/main") == old_main
    assert fetch_failed_records(env) == []


def test_fetch_does_not_create_tracking_refs_for_new_remote_branches(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    push_to_branch(world, "pc-status", "status0.txt", "s0")
    new_main = world.push_commit("up1.txt", "m1")
    assert ref_sha(world.repo, "refs/remotes/origin/pc-status") is None

    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))

    assert reported(got) == [world.repo.resolve()]
    assert ref_sha(world.repo, "refs/remotes/origin/main") == new_main
    assert ref_sha(world.repo, "refs/remotes/origin/pc-status") is None, "brand-new remote branch must not be fetched"


def test_fetch_two_repos_each_fetches_only_its_own_checked_out_upstream(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = World(tmp_path, "ops")
    eng = World(tmp_path, "engine")

    old_ops_status = push_to_branch(ops, "pc-status", "s0.txt", "s0")
    ops.fetch()

    push_to_branch(eng, "dev", "d0.txt", "d0")
    eng.fetch()
    old_eng_main = ref_sha(eng.repo, "refs/remotes/origin/main")
    g(eng.repo, "checkout", "-q", "-b", "dev", "--track", "origin/dev")

    new_ops_main = ops.push_commit("ops1.txt", "o1")
    push_to_branch(ops, "pc-status", "s1.txt", "s1")
    lock_ref(ops.repo, "refs/remotes/origin/pc-status")

    new_eng_dev = push_to_branch(eng, "dev", "d1.txt", "d1")
    eng.push_commit("eng_main1.txt", "em1")
    lock_ref(eng.repo, "refs/remotes/origin/main")

    set_repos(monkeypatch, [ops.repo, eng.repo])
    env.cfg.update_check_min = 10
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))

    assert sorted(reported(got)) == sorted([ops.repo.resolve(), eng.repo.resolve()])
    assert ref_sha(ops.repo, "refs/remotes/origin/main") == new_ops_main
    assert ref_sha(ops.repo, "refs/remotes/origin/pc-status") == old_ops_status
    assert ref_sha(eng.repo, "refs/remotes/origin/dev") == new_eng_dev
    assert ref_sha(eng.repo, "refs/remotes/origin/main") == old_eng_main
    assert fetch_failed_records(env) == []


# ================================================================================================================
# Behaviour 2: locked or unfetchable other branch does not abort the check
# ================================================================================================================
def test_locked_other_branch_still_detects_new_commit_on_checked_out_branch_and_logs_no_failure(
    env, monkeypatch, tmp_path, world
):
    from autoclip import selfupdate

    old_status = push_to_branch(world, "pc-status", "s0.txt", "s0")
    world.fetch()
    assert ref_sha(world.repo, "refs/remotes/origin/pc-status") == old_status

    push_to_branch(world, "pc-status", "s1.txt", "s1")
    new_main = world.push_commit("up1.txt", "new")
    lock_ref(world.repo, "refs/remotes/origin/pc-status")

    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))

    assert reported(got) == [world.repo.resolve()], "new commit on main must be seen in the same check"
    assert ref_sha(world.repo, "@{u}") == new_main
    assert ref_sha(world.repo, "refs/remotes/origin/pc-status") == old_status
    assert fetch_failed_records(env) == [], "no 'update fetch failed' event may be logged"
    assert kv_last_check(env) is not None


def test_locked_other_branch_with_no_new_commit_on_main_logs_no_failure(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    old_status = push_to_branch(world, "pc-status", "s0.txt", "s0")
    world.fetch()
    push_to_branch(world, "pc-status", "s1.txt", "s1")
    lock_ref(world.repo, "refs/remotes/origin/pc-status")

    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))

    assert got == []
    assert ref_sha(world.repo, "refs/remotes/origin/pc-status") == old_status
    assert fetch_failed_records(env) == []
    assert kv_last_check(env) is not None


def test_other_branch_ref_directory_conflict_still_detects_new_commit_on_main(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    old_status = push_to_branch(world, "pc-status", "s0.txt", "s0")
    world.fetch()
    assert ref_sha(world.repo, "refs/remotes/origin/pc-status") == old_status

    # Replace `pc-status` on origin with `pc-status/latest`: a full fetch fails with
    # "cannot lock ref 'refs/remotes/origin/pc-status/latest': 'refs/remotes/origin/pc-status' exists".
    g(world.pusher, "branch", "-D", "pc-status")
    g(world.pusher, "push", "-q", "origin", "--delete", "pc-status")
    push_to_branch(world, "pc-status/latest", "s1.txt", "s1")
    new_main = world.push_commit("up1.txt", "new")

    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))

    assert reported(got) == [world.repo.resolve()]
    assert ref_sha(world.repo, "@{u}") == new_main
    assert ref_sha(world.repo, "refs/remotes/origin/pc-status") == old_status
    assert fetch_failed_records(env) == []


# ================================================================================================================
# Behaviour 3: branches other than the checked-out branch's upstream are not updated
# ================================================================================================================
def test_other_branch_tracking_ref_stays_unchanged_when_main_updates(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    old_status = push_to_branch(world, "pc-status", "s0.txt", "s0")
    world.fetch()
    assert ref_sha(world.repo, "refs/remotes/origin/pc-status") == old_status

    new_status = push_to_branch(world, "pc-status", "s1.txt", "s1")
    new_main = world.push_commit("up1.txt", "new")
    assert new_status != old_status

    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))

    assert reported(got) == [world.repo.resolve()]
    assert ref_sha(world.repo, "refs/remotes/origin/main") == new_main
    assert ref_sha(world.repo, "refs/remotes/origin/pc-status") == old_status, (
        "tracking ref of another branch must stay as it was"
    )


def test_other_branch_tracking_ref_moved_locally_is_not_overwritten(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    old_status = push_to_branch(world, "pc-status", "s0.txt", "s0")
    world.fetch()
    # Another process advances or moves the local tracking ref for `pc-status`.
    moved_sha = world.local_commit("local_only.txt", "moved")
    g(world.repo, "reset", "-q", "--hard", "HEAD~1")
    g(world.repo, "update-ref", "refs/remotes/origin/pc-status", moved_sha)
    assert ref_sha(world.repo, "refs/remotes/origin/pc-status") == moved_sha != old_status

    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))

    assert got == []
    assert ref_sha(world.repo, "refs/remotes/origin/pc-status") == moved_sha, (
        "check must not overwrite another branch's local tracking ref"
    )


# ================================================================================================================
# Behaviour 4: no upstream configured or detached HEAD behaves as today (controls)
# ================================================================================================================
def test_control_branch_without_upstream_does_not_crash_and_does_not_block_other_repo(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    no_up = World(tmp_path, "noup")
    other = World(tmp_path, "other")

    g(no_up.repo, "branch", "--unset-upstream")
    no_up.push_commit("noup1.txt", "u1")
    other_new = other.push_commit("other1.txt", "o1")

    set_repos(monkeypatch, [no_up.repo, other.repo])
    env.cfg.update_check_min = 10
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))

    assert reported(got) == [other.repo.resolve()], "repo without upstream is skipped; other repo still reports"
    assert ref_sha(other.repo, "@{u}") == other_new
    assert fetch_failed_records(env) == []
    assert kv_last_check(env) is not None


def test_control_detached_head_does_not_crash_and_does_not_block_other_repo(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    detached = World(tmp_path, "detached")
    other = World(tmp_path, "other")

    g(detached.repo, "checkout", "-q", "--detach", "HEAD")
    detached.push_commit("det1.txt", "d1")
    other_new = other.push_commit("other1.txt", "o1")

    set_repos(monkeypatch, [detached.repo, other.repo])
    env.cfg.update_check_min = 10
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))

    assert reported(got) == [other.repo.resolve()], "detached HEAD repo is skipped; other repo still reports"
    assert ref_sha(other.repo, "@{u}") == other_new
    assert fetch_failed_records(env) == []
    assert kv_last_check(env) is not None


# ================================================================================================================
# Behaviour 5: real failure to reach remote for needed branch logs "update fetch failed" with first line
# ================================================================================================================
def test_control_unreachable_remote_logs_update_fetch_failed_with_first_line(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    # Fetch a new commit first so the stale tracking ref is ahead; a failed fetch must not report it.
    world.push_commit("stale.txt", "s")
    world.fetch()
    missing = tmp_path / "missing-origin.git"
    g(world.repo, "remote", "set-url", "origin", str(missing))

    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))

    assert got == [], "failed fetch must not report a stale upstream"
    recs = fetch_failed_records(env)
    assert len(recs) == 1
    rec = recs[0]
    assert rec.get("level") == "warn"
    assert rec.get("stage") == "update"
    text = record_text(rec)
    assert "does not appear to be a git repository" in text, f"first line of git error expected, got: {rec!r}"
    assert "Could not read from remote repository" not in text, f"only the first line should be logged, got: {rec!r}"


def test_control_lock_on_needed_branch_itself_still_logs_update_fetch_failed(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    world.push_commit("up1.txt", "v1")
    lock_ref(world.repo, "refs/remotes/origin/main")

    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))

    assert got == []
    recs = fetch_failed_records(env)
    assert len(recs) == 1
    rec = recs[0]
    assert rec.get("level") == "warn"
    assert rec.get("stage") == "update"
    text = record_text(rec)
    assert "main.lock" in text or "Unable to create" in text or "cannot lock ref" in text, rec
    assert "Another git process seems to be running" not in text, f"only the first line should be logged, got: {rec!r}"


def test_missing_upstream_branch_on_remote_logs_update_fetch_failed(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    # Create and track `gone-branch`, then delete it on origin so the configured upstream no longer exists remotely.
    push_to_branch(world, "gone-branch", "g0.txt", "g0")
    world.fetch()
    g(world.repo, "checkout", "-q", "-b", "gone-branch", "--track", "origin/gone-branch")
    g(world.pusher, "push", "-q", "origin", "--delete", "gone-branch")

    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path))

    assert got == []
    recs = fetch_failed_records(env)
    assert len(recs) == 1
    rec = recs[0]
    assert rec.get("level") == "warn"
    assert rec.get("stage") == "update"
    text = record_text(rec)
    assert "gone-branch" in text, f"expected git error naming the missing remote ref, got: {rec!r}"


# ================================================================================================================
# Behaviour 6: everything after the fetch (update pending, exit 75, supervisor pull) is unchanged
# ================================================================================================================
def test_control_end_to_end_loop_exit_75_and_supervisor_pull(loop_env, monkeypatch, tmp_path, world, git_in_tmp_only):
    from autoclip import loop, selfupdate

    env = loop_env
    install_heavy(monkeypatch, CountingHeavy())
    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10

    old_head = world.head()
    new_sha = world.push_commit("feature.txt", "shipped")

    box = run_in_thread(loop, env.cfg, max_ticks=2, sleep=lambda _s: None)
    assert "exc" not in box, box.get("exc")
    assert "hung" not in box
    assert box["code"] == selfupdate.UPDATE_EXIT == 75
    assert world.head() == old_head, "worker exits without modifying the checked-out working tree"

    git = guarded_git(tmp_path)
    pulled_results: list = []

    def real_pull(*_a, **_k):
        res = selfupdate.pull_all(env.cfg, git=git, run_cmd=run_cmd_ok([]))
        pulled_results.extend(res)
        return res

    h = Harness([selfupdate.UPDATE_EXIT, 0], pull_result=real_pull)
    assert h.go() == 0
    assert len(h.spawns) == 2
    assert len(pulled_results) == 1 and pulled_results[0][1] is True
    assert world.head() == new_sha
    assert (world.repo / "feature.txt").read_text(encoding="utf-8") == "shipped"


def test_end_to_end_locked_other_branch_triggers_exit_75_and_supervisor_pull(
    loop_env, monkeypatch, tmp_path, world, git_in_tmp_only
):
    from autoclip import loop, selfupdate

    env = loop_env
    install_heavy(monkeypatch, CountingHeavy())
    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10

    old_status = push_to_branch(world, "pc-status", "s0.txt", "s0")
    world.fetch()
    old_head = world.head()

    push_to_branch(world, "pc-status", "s1.txt", "s1")
    new_main = world.push_commit("ship.txt", "v2")
    lock = lock_ref(world.repo, "refs/remotes/origin/pc-status")

    box = run_in_thread(loop, env.cfg, max_ticks=2, sleep=lambda _s: None)
    assert "exc" not in box, box.get("exc")
    assert "hung" not in box
    assert box["code"] == selfupdate.UPDATE_EXIT == 75, "locked pc-status must not delay exit 75"
    assert fetch_failed_records(env) == []
    assert world.head() == old_head
    assert ref_sha(world.repo, "refs/remotes/origin/pc-status") == old_status

    # The transient lock from the other process clears; supervisor pulls and restarts cleanly.
    lock.unlink()
    git = guarded_git(tmp_path)

    def real_pull(*_a, **_k):
        return selfupdate.pull_all(env.cfg, git=git, run_cmd=run_cmd_ok([]))

    h = Harness([selfupdate.UPDATE_EXIT, 0], pull_result=real_pull)
    assert h.go() == 0
    assert len(h.spawns) == 2
    assert world.head() == new_main
    assert (world.repo / "ship.txt").read_text(encoding="utf-8") == "v2"


def test_head_changed_check_still_reports_cleanly_when_other_branch_is_locked(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    old_status = push_to_branch(world, "pc-status", "s0.txt", "s0")
    world.fetch()

    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10
    git = guarded_git(tmp_path)
    selfupdate.record_start_heads(env.conn, env.cfg, git=git)

    # Someone else pulls a new commit on main; meanwhile pc-status advances and is locked.
    new_main = world.push_commit("pulled.txt", "p")
    g(world.repo, "pull", "-q", "--ff-only")
    assert world.head() == new_main

    push_to_branch(world, "pc-status", "s1.txt", "s1")
    lock_ref(world.repo, "refs/remotes/origin/pc-status")

    got = selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=11), git=git)
    assert reported(got) == [world.repo.resolve()]
    assert ref_sha(world.repo, "refs/remotes/origin/pc-status") == old_status
    assert fetch_failed_records(env) == []
