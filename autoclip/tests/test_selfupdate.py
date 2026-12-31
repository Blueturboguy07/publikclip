"""Loop self-update (spec: selfupdate-spec.md). Written from the spec and its contract summary only.

What is under test, by name (public surface only):
  autoclip.selfupdate.UPDATE_EXIT == 75
  autoclip.selfupdate.repos(cfg), check_for_update(conn, cfg, now, git=...), pull_all(cfg, git=..., run_cmd=...),
  supervise(argv, spawn=..., pull=..., sleep=..., clock=...)
  autoclip.loop.run(...) returns 75 when an update is pending and nothing is running; loop.State.update_pending
  CLI: `autoclip loop` -> supervise, `autoclip loop-worker` -> the old loop body
  config tunable update_check_min (default 10, 0 disables)

Conventions used here:
  * The git runner is `git(args, cwd) -> (returncode, stdout, stderr)`. `args` may or may not start with "git";
    every fake and real runner here accepts both.
  * Real git only ever runs inside pytest's tmp_path (a bare "origin", the clone the loop runs from and a second
    clone that pushes new commits). Every runner and the subprocess shim refuse any other directory, so a wrong
    implementation can never touch the repository these tests live in.
  * `repos` is replaced with the temp clones where a test needs real repos, because the real ops repo is wherever
    this package happens to be installed.
  * `clock` handed to supervise is a plain float number of seconds that only moves when a fake child "runs" or the
    fake sleep "waits".
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections import namedtuple
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import MIDDAY, iso
from loopkit import _patch_everywhere, loop_accounts, neutralize_stages
from researchkit import renv, renv_factory  # noqa: F401  (pytest fixtures defined in researchkit)

# Captured at import (collection) time, before the suite-wide guards fixture blocks subprocess for every test.
_REAL_POPEN = subprocess.Popen
_REAL_RUN = subprocess.run
_REAL_CALL = subprocess.call
_REAL_CHECK_CALL = subprocess.check_call
_REAL_CHECK_OUTPUT = subprocess.check_output

NOW = MIDDAY
CP = namedtuple("CP", "returncode stdout stderr")  # works for both `rc, out, err = x` and `x.returncode`


# ----------------------------------------------------------------------------------------------------------------
# real git inside tmp_path
# ----------------------------------------------------------------------------------------------------------------
def _git_env() -> dict:
    env = dict(os.environ)
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="selfupdate-test",
        GIT_AUTHOR_EMAIL="selfupdate-test@example.invalid",
        GIT_COMMITTER_NAME="selfupdate-test",
        GIT_COMMITTER_EMAIL="selfupdate-test@example.invalid",
    )
    return env


def sh_git(args, cwd) -> tuple[int, str, str]:
    """Run real git. Uses the Popen class captured before the suite's subprocess guard was installed."""
    a = [str(x) for x in args]
    if a and a[0] == "git":
        a = a[1:]
    p = _REAL_POPEN(["git", *a], cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    env=_git_env())
    out, err = p.communicate(timeout=60)
    return p.returncode, out, err


def g(cwd, *args) -> str:
    rc, out, err = sh_git(args, cwd)
    assert rc == 0, f"git {' '.join(map(str, args))} failed in {cwd}: {err}"
    return out


def guarded_git(root: Path):
    """A real git runner that refuses any directory outside `root`. Records every call."""
    root = Path(root).resolve()
    calls: list[tuple[tuple[str, ...], str]] = []

    def run(args, cwd):
        where = Path(cwd).resolve()
        assert where == root or root in where.parents, f"git was pointed at {where}, outside the temp dir {root}"
        a = tuple(str(x) for x in args)
        if a and a[0] == "git":
            a = a[1:]
        calls.append((a, str(where)))
        return sh_git(a, where)

    run.calls = calls  # type: ignore[attr-defined]
    return run


class World:
    """A bare origin, the clone the loop runs from (`repo`) and a second clone (`pusher`) that publishes new code."""

    def __init__(self, base: Path, name: str = "ops") -> None:
        self.origin = base / f"{name}-origin.git"
        self.repo = base / f"{name}-run"
        self.pusher = base / f"{name}-pusher"
        seed = base / f"{name}-seed"
        self._n = 0
        g(base, "init", "--bare", "-b", "main", str(self.origin))
        g(base, "clone", "-q", str(self.origin), str(seed))
        g(seed, "symbolic-ref", "HEAD", "refs/heads/main")
        (seed / "README.md").write_text("base\n")
        g(seed, "add", "README.md")
        g(seed, "commit", "-q", "-m", "base")
        g(seed, "push", "-q", "-u", "origin", "main")
        g(base, "clone", "-q", str(self.origin), str(self.repo))
        g(base, "clone", "-q", str(self.origin), str(self.pusher))

    def push_commit(self, filename: str | None = None, text: str = "new\n") -> str:
        """Publish one new commit to origin from the second clone. Returns its sha."""
        self._n += 1
        name = filename or f"up{self._n}.txt"
        (self.pusher / name).write_text(text)
        g(self.pusher, "add", name)
        g(self.pusher, "commit", "-q", "-m", f"upstream change {self._n}")
        g(self.pusher, "push", "-q", "origin", "main")
        return self.head(self.pusher)

    def local_commit(self, filename: str = "local.txt", text: str = "mine\n") -> str:
        (self.repo / filename).write_text(text)
        g(self.repo, "add", filename)
        g(self.repo, "commit", "-q", "-m", "local only change")
        return self.head(self.repo)

    def fetch(self) -> None:
        g(self.repo, "fetch", "-q")

    def head(self, repo: Path | None = None) -> str:
        return g(repo or self.repo, "rev-parse", "HEAD").strip()

    def porcelain(self) -> str:
        return g(self.repo, "status", "--porcelain")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def git_in_tmp_only(monkeypatch, tmp_path):
    """Give code under test a working subprocess, but only for git runs inside tmp_path (anything else is refused)."""
    root = tmp_path.resolve()

    def inside(p) -> bool:
        try:
            q = Path(p).resolve()
        except OSError:
            return False
        return q == root or root in q.parents

    def vet(args, kw):
        argv = args[0] if args else kw.get("args")
        argv = [argv] if isinstance(argv, (str, os.PathLike)) else [str(a) for a in argv]
        cwd = kw.get("cwd")
        if "-C" in argv and argv.index("-C") + 1 < len(argv):
            cwd = argv[argv.index("-C") + 1]
        if cwd is None or not inside(cwd):
            raise OSError(f"subprocess outside the temp dir is blocked in this test: {argv[:4]} cwd={cwd}")

    def popen(*a, **k):
        vet(a, k)
        return _REAL_POPEN(*a, **k)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(subprocess, "run", _REAL_RUN)
    monkeypatch.setattr(subprocess, "call", _REAL_CALL)
    monkeypatch.setattr(subprocess, "check_call", _REAL_CHECK_CALL)
    monkeypatch.setattr(subprocess, "check_output", _REAL_CHECK_OUTPUT)


# ----------------------------------------------------------------------------------------------------------------
# a scripted git for the failure and throttling cases
# ----------------------------------------------------------------------------------------------------------------
class FakeGit:
    """Answers per repo directory. Records (args, cwd). Never touches the disk."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], str]] = []
        self.spec: dict[str, dict] = {}

    def repo(self, path: Path, *, fetch_rc=0, fetch_err="", ahead=0, revlist_rc=0, revlist_err="",
             head="a" * 40, upstream="b" * 40, pull_rc=0, pull_out="Already up to date.\n", pull_err="") -> Path:
        self.spec[str(Path(path).resolve())] = dict(
            fetch_rc=fetch_rc, fetch_err=fetch_err, ahead=ahead, revlist_rc=revlist_rc, revlist_err=revlist_err,
            head=head, upstream=upstream, pull_rc=pull_rc, pull_out=pull_out, pull_err=pull_err)
        return path

    def __call__(self, args, cwd):
        a = tuple(str(x) for x in args)
        if a and a[0] == "git":
            a = a[1:]
        where = str(Path(cwd).resolve())
        self.calls.append((a, where))
        s = self.spec.get(where)
        if s is None:
            return 0, "", ""
        if "fetch" in a:
            return s["fetch_rc"], "", s["fetch_err"]
        if "rev-list" in a:
            if s["revlist_rc"]:
                return s["revlist_rc"], "", s["revlist_err"]
            return 0, f"{s['ahead']}\n", ""
        if "rev-parse" in a:
            if any("@{u}" in x or "upstream" in x for x in a):
                if "--abbrev-ref" in a or "--symbolic-full-name" in a:
                    if s["revlist_rc"]:
                        return s["revlist_rc"], "", s["revlist_err"]
                    if "--abbrev-ref" in a:
                        return 0, "origin/main\n", ""
                    return 0, "refs/remotes/origin/main\n", ""
                return 0, s["upstream"] + "\n", ""
            if "--abbrev-ref" in a:
                return 0, "main\n", ""
            if "--symbolic-full-name" in a:
                return 0, "refs/heads/main\n", ""
            return 0, s["head"] + "\n", ""
        if "symbolic-ref" in a:
            return 0, ("main\n" if "--short" in a else "refs/heads/main\n"), ""
        if "branch" in a and "--show-current" in a:
            return 0, "main\n", ""
        if "config" in a:
            if s["revlist_rc"]:
                return 1, "", ""
            if "--get-regexp" in a:
                return 0, "branch.main.remote origin\nbranch.main.merge refs/heads/main\n", ""
            if any(x.endswith(".remote") for x in a):
                return 0, "origin\n", ""
            if any(x.endswith(".merge") for x in a):
                return 0, "refs/heads/main\n", ""
            return 1, "", ""
        if "for-each-ref" in a:
            if s["revlist_rc"]:
                return 0, "\n", ""
            fmt = next((x.split("=", 1)[1] for x in a if x.startswith("--format=")), "")
            if not fmt and "--format" in a and a.index("--format") + 1 < len(a):
                fmt = a[a.index("--format") + 1]
            if fmt:
                out = (
                    fmt.replace("%(upstream:remotename)", "origin")
                    .replace("%(upstream:remoteref)", "refs/heads/main")
                    .replace("%(upstream:short)", "origin/main")
                    .replace("%(upstream)", "refs/remotes/origin/main")
                    .replace("%(refname:short)", "main")
                )
                return 0, out + "\n", ""
            return 0, "", ""
        if "pull" in a:
            return s["pull_rc"], s["pull_out"], s["pull_err"]
        return 0, "", ""

    def calls_in(self, path: Path) -> list[tuple[str, ...]]:
        return [a for a, c in self.calls if c == str(Path(path).resolve())]


def temp_repo_dirs(tmp_path: Path, *names: str) -> list[Path]:
    out = []
    for n in names:
        d = tmp_path / f"fakerepo_{n}"
        d.mkdir()
        out.append(d)
    return out


def set_repos(monkeypatch, repo_list: list[Path]) -> None:
    from autoclip import selfupdate

    monkeypatch.setattr(selfupdate, "repos", lambda *a, **k: list(repo_list))


# ----------------------------------------------------------------------------------------------------------------
# log and owner notice readers (same idea as the other suites)
# ----------------------------------------------------------------------------------------------------------------
def log_records(env) -> list[dict]:
    out: list[dict] = []
    if env.cfg.logs_dir.exists():
        for p in sorted(env.cfg.logs_dir.glob("*.jsonl")):
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return out


def update_records(env) -> list[dict]:
    return [r for r in log_records(env) if r.get("stage") == "update"]


def needs_you_lines(env) -> list[str]:
    p = env.cfg.logs_dir / "needs-you.md"
    return p.read_text(encoding="utf-8").splitlines() if p.exists() else []


def notice_texts(env, phrase: str = "self-update failed") -> list[str]:
    """One entry per owner notice. The same event is written to the log and to needs-you.md, so take the larger."""
    logged = [str(r.get("msg", "")) for r in log_records(env) if r.get("notify_owner") and phrase in str(r.get("msg", "")).lower()]
    lines = [ln for ln in needs_you_lines(env) if phrase in ln.lower()]
    return logged if len(logged) >= len(lines) else lines


@pytest.fixture
def env(make_env):
    return make_env()


def kv_last_check(env):
    from autoclip import db

    return db.kv_time(env.conn, "update:last_check")


def set_last_check(env, when) -> None:
    from autoclip import db

    db.kv_set(env.conn, "update:last_check", iso(when))
    env.conn.commit()


# ================================================================================================================
# constants, config, repos
# ================================================================================================================
def test_update_exit_code_is_75():
    from autoclip import selfupdate

    assert selfupdate.UPDATE_EXIT == 75


def test_update_check_min_defaults_to_10_and_is_a_settings_tunable(make_env):
    from autoclip import config

    env = make_env()
    assert float(env.cfg.update_check_min) == 10.0

    def reload_with(settings: dict):
        path = env.home / "accounts.yaml"
        doc = json.loads(path.read_text())
        doc = doc if "accounts" in doc else {"accounts": doc}
        doc["settings"] = settings
        path.write_text(json.dumps(doc))
        return config.load()

    assert float(reload_with({"update_check_min": 3}).update_check_min) == 3.0
    assert float(reload_with({"update_check_min": 0}).update_check_min) == 0.0
    assert float(reload_with({"scout_every_h": 4}).update_check_min) == 10.0, "an unrelated setting keeps the default"


def test_repos_lists_the_ops_repo_first_and_the_engine_repo_only_when_it_has_a_dot_git(
    make_env, tmp_path, monkeypatch
):
    from autoclip import selfupdate

    env = make_env()
    ops = tmp_path / "ops-copy"
    fake_mod = ops / "autoclip" / "src" / "autoclip" / "selfupdate.py"
    fake_mod.parent.mkdir(parents=True, exist_ok=True)
    fake_mod.write_text("# stand-in module path\n", encoding="utf-8")
    monkeypatch.setattr(selfupdate, "__file__", str(fake_mod))

    engine = Path(env.cfg.publikclip_repo)
    engine.mkdir(parents=True, exist_ok=True)

    # Without .git on either folder, neither is listed as a repo to update.
    assert [Path(p).resolve() for p in selfupdate.repos(env.cfg)] == []

    # With .git on the ops repo only, ops is listed and engine is still omitted.
    (ops / ".git").mkdir()
    without = [Path(p).resolve() for p in selfupdate.repos(env.cfg)]
    assert without == [ops.resolve()], "an engine dir without .git is not a repo to update"
    assert without[0] in fake_mod.resolve().parents
    assert engine.resolve() not in without

    # With .git on both, ops comes first and engine second.
    (engine / ".git").mkdir()
    with_git = [Path(p).resolve() for p in selfupdate.repos(env.cfg)]
    assert with_git == [ops.resolve(), engine.resolve()]

    # If the copy itself has no .git (for example inside an app bundle), only the engine repo is listed.
    (ops / ".git").rmdir()
    engine_only = [Path(p).resolve() for p in selfupdate.repos(env.cfg)]
    assert engine_only == [engine.resolve()]


# ================================================================================================================
# check_for_update
# ================================================================================================================
def test_check_not_due_returns_nothing_and_never_calls_git(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    (a,) = temp_repo_dirs(tmp_path, "a")
    set_repos(monkeypatch, [a])
    git = FakeGit()
    git.repo(a, ahead=5)  # upstream IS ahead, but the last check was only 2 minutes ago
    env.cfg.update_check_min = 10
    set_last_check(env, NOW - timedelta(minutes=2))

    assert selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git) == []
    assert git.calls == []
    assert kv_last_check(env) == NOW - timedelta(minutes=2), "a skipped check does not move the clock"


def test_check_due_with_upstream_ahead_returns_the_repo_and_records_last_check(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    a, b = temp_repo_dirs(tmp_path, "a", "b")
    set_repos(monkeypatch, [a, b])
    git = FakeGit()
    git.repo(a, ahead=3)
    git.repo(b, ahead=0)
    env.cfg.update_check_min = 10
    set_last_check(env, NOW - timedelta(minutes=11))

    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git)
    assert [Path(x).resolve() for x in got] == [a.resolve()], "only the repo with new upstream commits is reported"
    assert all(isinstance(x, str) for x in got)
    for repo in (a, b):
        cmds = git.calls_in(repo)
        assert any("fetch" in c for c in cmds), "each repo is fetched"
        assert any("rev-list" in c and "--count" in c for c in cmds), "and compared with its upstream by commit count"
    last = kv_last_check(env)
    assert last is not None and abs(last - NOW) < timedelta(minutes=1), "update:last_check is stamped when a check ran"


def test_check_first_ever_run_is_due_and_nothing_new_returns_empty_but_still_stamps(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    (a,) = temp_repo_dirs(tmp_path, "a")
    set_repos(monkeypatch, [a])
    git = FakeGit()
    git.repo(a, ahead=0)
    env.cfg.update_check_min = 10
    assert kv_last_check(env) is None

    assert selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git) == []
    assert any("fetch" in c for c in git.calls_in(a)), "with no earlier check it runs right away"
    assert kv_last_check(env) is not None


def test_check_is_throttled_after_it_ran_even_if_upstream_moves(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    (a,) = temp_repo_dirs(tmp_path, "a")
    set_repos(monkeypatch, [a])
    git = FakeGit()
    git.repo(a, ahead=0)
    env.cfg.update_check_min = 10
    assert selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git) == []
    first_calls = len(git.calls)
    assert first_calls > 0

    git.repo(a, ahead=4)
    assert selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=3), git=git) == []
    assert len(git.calls) == first_calls, "3 minutes later is inside the 10 minute window: no git at all"
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=10, seconds=5), git=git)
    assert [Path(x).resolve() for x in got] == [a.resolve()], "once the window is over the new commits are seen"


def test_check_with_update_check_min_zero_never_calls_git_and_never_reports(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    (a,) = temp_repo_dirs(tmp_path, "a")
    set_repos(monkeypatch, [a])
    git = FakeGit()
    git.repo(a, ahead=9)
    env.cfg.update_check_min = 0
    for minutes in (0, 11, 600):
        assert selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=minutes), git=git) == []
    assert git.calls == []


def test_check_fetch_failure_is_ignored_logged_as_a_warning_and_never_reports_a_stale_upstream(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    (a,) = temp_repo_dirs(tmp_path, "a")
    set_repos(monkeypatch, [a])
    git = FakeGit()
    # the remote tracking ref is stale and says "ahead", but the fetch itself failed: that must not count as new code
    git.repo(a, fetch_rc=128, fetch_err="fatal: unable to access 'https://example.invalid/r.git/': Could not resolve host\n",
             ahead=2)
    env.cfg.update_check_min = 10
    before = [r for r in log_records(env) if r.get("level") == "warn"]

    assert selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git) == []
    warns = [r for r in log_records(env) if r.get("level") == "warn"]
    assert len(warns) > len(before), "a failed fetch is logged at warn level"


def test_check_one_repo_failing_does_not_hide_new_code_in_the_other(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    a, b = temp_repo_dirs(tmp_path, "a", "b")
    set_repos(monkeypatch, [a, b])
    git = FakeGit()
    git.repo(a, fetch_rc=1, fetch_err="fatal: network down\n", ahead=0)
    git.repo(b, ahead=1)
    env.cfg.update_check_min = 10

    got = selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git)
    assert [Path(x).resolve() for x in got] == [b.resolve()]


def test_check_repo_without_an_upstream_is_not_an_update_and_not_a_crash(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    (a,) = temp_repo_dirs(tmp_path, "a")
    set_repos(monkeypatch, [a])
    git = FakeGit()
    git.repo(a, revlist_rc=128, revlist_err="fatal: no upstream configured for branch 'main'\n", ahead=7)
    env.cfg.update_check_min = 10
    assert selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git) == []


def test_check_end_to_end_with_real_git_sees_a_pushed_commit_and_leaves_the_clone_alone(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    git = guarded_git(tmp_path)
    env.cfg.update_check_min = 10
    head_before = world.head()

    assert selfupdate.check_for_update(env.conn, env.cfg, NOW, git=git) == [], "nothing was pushed yet"
    assert kv_last_check(env) is not None

    new_sha = world.push_commit()
    got = selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=11), git=git)
    assert [Path(x).resolve() for x in got] == [world.repo.resolve()]
    assert world.head() == head_before, "checking only fetches: the running code is not changed"
    assert not (world.repo / "up1.txt").exists()
    # the fetch really happened: the clone now knows the new upstream commit
    assert g(world.repo, "rev-parse", "@{u}").strip() == new_sha
    last = kv_last_check(env)
    assert abs(last - (NOW + timedelta(minutes=11))) < timedelta(minutes=1)


def test_check_end_to_end_a_clone_that_is_up_to_date_with_origin_is_not_reported(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    env.cfg.update_check_min = 10
    assert selfupdate.check_for_update(env.conn, env.cfg, NOW, git=guarded_git(tmp_path)) == []
    # a clone that is AHEAD of origin (an unpushed local commit) has no new upstream code either
    world.local_commit()
    assert selfupdate.check_for_update(env.conn, env.cfg, NOW + timedelta(minutes=30), git=guarded_git(tmp_path)) == []


# ================================================================================================================
# pull_all
# ================================================================================================================
def run_cmd_ok(calls: list):
    def run(*a, **k):
        calls.append((a, k))
        return CP(0, "", "")
    return run


def test_pull_all_fast_forwards_a_clone_to_the_new_upstream_commit(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    new_sha = world.push_commit("feature.txt", "shipped\n")
    assert world.head() != new_sha

    results = selfupdate.pull_all(env.cfg, git=guarded_git(tmp_path), run_cmd=run_cmd_ok([]))
    assert len(results) == 1
    path, ok, text = results[0]
    assert Path(path).resolve() == world.repo.resolve()
    assert ok is True
    assert isinstance(text, str)
    assert world.head() == new_sha
    assert (world.repo / "feature.txt").read_text() == "shipped\n"


def test_pull_all_when_already_up_to_date_succeeds_and_changes_nothing(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    head = world.head()
    ((path, ok, text),) = selfupdate.pull_all(env.cfg, git=guarded_git(tmp_path), run_cmd=run_cmd_ok([]))
    assert ok is True
    assert world.head() == head


def test_pull_all_uses_a_fast_forward_only_pull(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    (a,) = temp_repo_dirs(tmp_path, "a")
    set_repos(monkeypatch, [a])
    git = FakeGit()
    git.repo(a)
    selfupdate.pull_all(env.cfg, git=git, run_cmd=run_cmd_ok([]))
    pulls = [c for c in git.calls_in(a) if "pull" in c]
    assert len(pulls) == 1 and "--ff-only" in pulls[0], "a merge or rebase pull could rewrite the running code"
    assert all(c == str(a.resolve()) for _a, c in git.calls), "only the listed repos are touched"


def test_pull_all_diverged_clone_reports_failure_with_the_git_error_and_leaves_the_tree_untouched(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    local_sha = world.local_commit("local.txt", "do not lose me\n")
    world.push_commit("remote.txt", "from origin\n")
    commits_before = g(world.repo, "rev-list", "--count", "HEAD").strip()

    ((path, ok, text),) = selfupdate.pull_all(env.cfg, git=guarded_git(tmp_path), run_cmd=run_cmd_ok([]))
    assert Path(path).resolve() == world.repo.resolve()
    assert ok is False
    assert "fast-forward" in text.lower(), f"the git error text is carried through, got: {text!r}"
    assert world.head() == local_sha, "HEAD did not move"
    assert g(world.repo, "rev-list", "--count", "HEAD").strip() == commits_before, "no merge commit was made"
    assert (world.repo / "local.txt").read_text() == "do not lose me\n"
    assert not (world.repo / "remote.txt").exists(), "upstream files were not forced into the tree"
    assert world.porcelain() == "", "no half-merged state, no conflict markers"


def test_pull_all_local_edits_that_block_the_pull_are_reported_and_kept(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    head = world.head()
    (world.repo / "README.md").write_text("edited by hand on the PC\n")
    world.push_commit("README.md", "upstream readme\n")

    ((_p, ok, text),) = selfupdate.pull_all(env.cfg, git=guarded_git(tmp_path), run_cmd=run_cmd_ok([]))
    assert ok is False
    assert "overwritten" in text.lower() or "local changes" in text.lower(), text
    assert (world.repo / "README.md").read_text() == "edited by hand on the PC\n", "the hand edit survives"
    assert world.head() == head


def test_pull_all_a_failure_in_one_repo_does_not_stop_the_next(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = World(tmp_path, "ops")
    engine = World(tmp_path, "engine")
    set_repos(monkeypatch, [ops.repo, engine.repo])
    ops.local_commit()
    ops.push_commit()                           # ops is diverged
    engine_sha = engine.push_commit("e.txt")    # engine can fast-forward

    results = selfupdate.pull_all(env.cfg, git=guarded_git(tmp_path), run_cmd=run_cmd_ok([]))
    by_path = {Path(p).resolve(): (ok, text) for p, ok, text in results}
    assert set(by_path) == {ops.repo.resolve(), engine.repo.resolve()}
    assert by_path[ops.repo.resolve()][0] is False
    assert by_path[engine.repo.resolve()][0] is True
    assert engine.head() == engine_sha


def test_pull_all_network_failure_text_is_reported_as_is(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    (a,) = temp_repo_dirs(tmp_path, "a")
    set_repos(monkeypatch, [a])
    git = FakeGit()
    git.repo(a, pull_rc=1, pull_out="",
             pull_err="fatal: unable to access 'https://example.invalid/r.git/': Could not resolve host: example.invalid\n")
    ((path, ok, text),) = selfupdate.pull_all(env.cfg, git=git, run_cmd=run_cmd_ok([]))
    assert Path(path).resolve() == a.resolve()
    assert ok is False
    assert "Could not resolve host" in text


def test_pull_all_a_broken_dependency_sync_never_turns_a_good_pull_into_a_failure(env, monkeypatch, tmp_path, world):
    from autoclip import selfupdate

    set_repos(monkeypatch, [world.repo])
    new_sha = world.push_commit()

    def exploding(*a, **k):
        raise RuntimeError("uv is not installed")

    results = selfupdate.pull_all(env.cfg, git=guarded_git(tmp_path), run_cmd=exploding)
    assert [ok for _p, ok, _t in results] == [True]
    assert world.head() == new_sha


# ================================================================================================================
# supervise
# ================================================================================================================
class Harness:
    """Fake child, fake pull, fake sleep and a clock that only moves when a child runs or the supervisor sleeps."""

    def __init__(self, codes, *, run_s: float = 1000.0, pull_result=None, on_spawn=None) -> None:
        self.codes = list(codes)
        self.run_s = run_s
        self.t = 0.0
        self.events: list[tuple] = []
        self.spawns: list[list[str]] = []
        self.pull_result = pull_result if pull_result is not None else [(Path("/fake/ops"), True, "Already up to date.")]
        self.on_spawn = on_spawn

    def clock(self) -> float:
        return self.t

    def spawn(self, argv):
        self.spawns.append(list(argv))
        self.events.append(("spawn", list(argv)))
        if self.on_spawn:
            self.on_spawn(len(self.spawns))
        assert self.codes, "the supervisor started a child that the test did not plan for"
        code = self.codes.pop(0)
        if isinstance(code, BaseException):
            raise code
        self.t += self.run_s
        return code

    def pull(self, *a, **k):
        self.events.append(("pull",))
        return self.pull_result() if callable(self.pull_result) else self.pull_result

    def sleep(self, seconds):
        self.events.append(("sleep", seconds))
        self.t += float(seconds)

    def go(self, argv=None) -> int:
        from autoclip import selfupdate

        return selfupdate.supervise(list(argv if argv is not None else ["--max-ticks", "7"]),
                                    spawn=self.spawn, pull=self.pull, sleep=self.sleep, clock=self.clock)

    @property
    def kinds(self) -> list[str]:
        return [e[0] for e in self.events]

    @property
    def long_sleeps(self) -> list[float]:
        return [float(e[1]) for e in self.events if e[0] == "sleep" and float(e[1]) >= 60]


def test_supervise_runs_the_worker_command_with_the_same_python_and_flags(env):
    h = Harness([0])
    assert h.go(["--max-ticks", "7", "--once"]) == 0
    (argv,) = h.spawns
    assert argv[0] == sys.executable
    assert "-m" in argv and argv[argv.index("-m") + 1] == "autoclip"
    assert "loop-worker" in argv
    assert argv[-3:] == ["--max-ticks", "7", "--once"], "the flags are passed on unchanged"
    assert argv.index("loop-worker") < argv.index("--max-ticks")


def test_supervise_exit_75_pulls_then_starts_a_new_child_then_returns_the_next_code(env):
    h = Harness([75, 0])
    assert h.go() == 0
    assert len(h.spawns) == 2 and h.spawns[0] == h.spawns[1], "the restarted child gets the same command"
    assert h.kinds.count("pull") == 1
    assert h.kinds.index("pull") > h.kinds.index("spawn"), "the pull follows the first child"
    pull_at = h.kinds.index("pull")
    second_spawn_at = [i for i, k in enumerate(h.kinds) if k == "spawn"][1]
    assert pull_at < second_spawn_at, "the new child starts only after the pull"
    assert notice_texts(env) == [], "a clean update tells the owner nothing"
    assert update_records(env), "each update step is logged under the update stage"


def test_supervise_updates_over_and_over_while_the_child_keeps_asking(env):
    h = Harness([75, 75, 75, 0], run_s=1500.0)
    assert h.go() == 0
    assert len(h.spawns) == 4 and h.kinds.count("pull") == 3


@pytest.mark.parametrize("code", [0, 1, 2, 3, 137])
def test_supervise_any_other_exit_code_is_returned_as_is_without_pulling(env, code):
    h = Harness([code])
    assert h.go() == code
    assert len(h.spawns) == 1
    assert "pull" not in h.kinds
    assert h.long_sleeps == []


def test_supervise_pull_failure_still_restarts_the_child_on_the_old_code(env, world, git_in_tmp_only, monkeypatch):
    world.push_commit()
    world.fetch()
    set_repos(monkeypatch, [world.repo])
    failure = [(world.repo, False, "error: Your local changes to the following files would be overwritten by merge:\n"
                                   "\tsecret_second_line_file.py\nPlease commit your changes or stash them.")]
    h = Harness([75, 0], pull_result=failure)
    assert h.go() == 0
    assert len(h.spawns) == 2, "the child is restarted even though the pull failed"
    texts = notice_texts(env)
    assert len(texts) == 1
    msg = texts[0].lower()
    assert "self-update failed" in msg
    assert world.repo.name.lower() in msg, "the notice names the repo"
    assert "would be overwritten by merge" in msg, "and the first line of the git error"
    assert "secret_second_line_file" not in msg, "only the first line"
    assert "old code" in msg
    assert any(r.get("level") == "error" for r in update_records(env)), "one error event is logged too"


def test_supervise_tells_the_owner_once_per_upstream_commit_not_once_per_restart(env, world, git_in_tmp_only, monkeypatch):
    world.push_commit()
    world.fetch()
    set_repos(monkeypatch, [world.repo])
    failure = [(world.repo, False, "fatal: Not possible to fast-forward, aborting.")]
    h = Harness([75, 75, 75, 0], pull_result=failure, run_s=1500.0)
    assert h.go() == 0
    assert len(h.spawns) == 4 and h.kinds.count("pull") == 3, "every restart still tries the pull"
    assert len(notice_texts(env)) == 1, "same upstream commit, same failure: the owner hears it once"


def test_supervise_a_new_upstream_commit_after_a_failure_gets_its_own_notice(env, world, git_in_tmp_only, monkeypatch):
    world.push_commit()
    world.fetch()
    set_repos(monkeypatch, [world.repo])
    failure = [(world.repo, False, "fatal: Not possible to fast-forward, aborting.")]

    def publish_more_code(n):
        if n == 3:  # while the third child runs, the owner pushes another commit and the worker's check fetches it
            world.push_commit()
            world.fetch()

    h = Harness([75, 75, 75, 0], pull_result=failure, run_s=1500.0, on_spawn=publish_more_code)
    assert h.go() == 0
    assert len(notice_texts(env)) == 2, "one notice for the first upstream commit, one for the second"


def test_supervise_a_successful_pull_after_a_failure_does_not_notify_again(env, world, git_in_tmp_only, monkeypatch):
    world.push_commit()
    world.fetch()
    set_repos(monkeypatch, [world.repo])
    results = [[(world.repo, False, "fatal: Not possible to fast-forward, aborting.")],
               [(world.repo, True, "Updating 1..2")]]
    h = Harness([75, 75, 0], pull_result=lambda: results.pop(0), run_s=1500.0)
    assert h.go() == 0
    assert len(notice_texts(env)) == 1


def test_supervise_more_than_three_updates_in_ten_minutes_waits_ten_minutes_before_the_next_start(env):
    h = Harness([75, 75, 75, 75, 0], run_s=30.0)
    assert h.go() == 0
    assert len(h.spawns) == 5
    assert h.long_sleeps == [600.0], f"events: {h.events}"
    spawn_idx = [i for i, e in enumerate(h.events) if e[0] == "spawn"]
    sleep_idx = [i for i, e in enumerate(h.events) if e[0] == "sleep" and float(e[1]) >= 60]
    assert spawn_idx[3] < sleep_idx[0] < spawn_idx[4], "the wait sits between the fourth exit and the fifth start"
    warns = [r for r in update_records(env) if r.get("level") == "warn"]
    assert warns, "the guard logs a warning"


def test_supervise_three_updates_in_ten_minutes_do_not_trigger_the_wait(env):
    h = Harness([75, 75, 75, 0], run_s=30.0)
    assert h.go() == 0
    assert len(h.spawns) == 4
    assert h.long_sleeps == []
    assert not [r for r in update_records(env) if r.get("level") == "warn"]


def test_supervise_updates_spread_over_time_never_trip_the_guard(env):
    # four updates, but never more than two inside any ten minute window
    h = Harness([75, 75, 75, 75, 0], run_s=400.0)
    assert h.go() == 0
    assert len(h.spawns) == 5
    assert h.long_sleeps == []


def test_supervise_ctrl_c_ends_the_supervisor_with_exit_zero_and_starts_nothing_more(env):
    h = Harness([KeyboardInterrupt()])
    assert h.go() == 0
    assert len(h.spawns) == 1 and "pull" not in h.kinds


def test_supervise_ctrl_c_during_a_restarted_child_also_exits_zero(env):
    h = Harness([75, KeyboardInterrupt()], run_s=100.0)
    assert h.go() == 0
    assert len(h.spawns) == 2


# ================================================================================================================
# loop: State, tick and run
# ================================================================================================================
class Gate:
    """Something that holds a worker thread until the test lets it go."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.calls = 0

    def hold(self) -> None:
        self.calls += 1
        self.started.set()
        self.release.wait(40)
        self.finished.set()


class HeavyGate(Gate):
    def __call__(self, cfg, *a, **k):
        self.hold()
        return "held"


class ResearchGate(Gate):
    def __call__(self, conn, cfg, *a, **k):
        self.hold()
        return SimpleNamespace(status="ok")


class CountingHeavy:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, cfg, *a, **k):
        self.calls += 1
        return "counted"


class Oracle:
    """Stands in for selfupdate.check_for_update inside the loop: no git, the answer is decided by the test."""

    def __init__(self, when=lambda: False, repo="/fake/ops") -> None:
        self.when = when
        self.repo = repo
        self.calls = 0
        self.fired = False

    def __call__(self, *a, **k):
        self.calls += 1
        if self.when():
            self.fired = True
            return [self.repo]
        return []


def install_oracle(monkeypatch, oracle) -> None:
    from autoclip import selfupdate

    _patch_everywhere(monkeypatch, selfupdate.check_for_update, oracle)
    monkeypatch.setattr(selfupdate, "check_for_update", oracle)


def install_heavy(monkeypatch, fn) -> None:
    from autoclip import loop

    _patch_everywhere(monkeypatch, loop.heavy_job, fn)
    monkeypatch.setattr(loop, "heavy_job", fn)


@pytest.fixture
def loop_env(make_env, monkeypatch):
    neutralize_stages(monkeypatch)
    return make_env(loop_accounts())


def lock_is_free(env) -> bool:
    from autoclip import loop

    lock = loop.LoopLock(env.cfg.home / "loop.lock")
    got = lock.acquire()
    lock.release()
    return got


def run_in_thread(loop, cfg, *, unblock=lambda: None, timeout: float = 60.0, **kw) -> dict:
    box: dict = {}

    def target():
        try:
            box["code"] = loop.run(cfg, **kw)
        except BaseException as exc:  # noqa: BLE001
            box["exc"] = repr(exc)

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        unblock()
        t.join(10)
        box["hung"] = True
    return box


def drive_until_done(loop, cfg, monkeypatch, gate: Gate, oracle: Oracle, release_after: int = 6,
                     ready=lambda: True) -> dict:
    """Run the real loop.run in a thread. Once the oracle reports new code, let `release_after` ticks pass with the
    gated job still held, then release it. Records every tick (pending flag and the tick's own output)."""
    ticks: list[tuple[bool, dict]] = []
    real_tick = loop.tick

    def spy_tick(conn, cfg_, st, *a, **k):
        out = real_tick(conn, cfg_, st, *a, **k)
        ticks.append((bool(getattr(st, "update_pending", False)), dict(out)))
        return out

    monkeypatch.setattr(loop, "tick", spy_tick)
    state = {"after": 0, "total": 0}

    def sleep(_s):
        state["total"] += 1
        if oracle.fired:
            state["after"] += 1
            if state["after"] >= release_after and ready() and not gate.release.is_set():
                gate.release.set()
                gate.finished.wait(10)
        else:
            gate.started.wait(0.02)
        threading.Event().wait(0.002)  # time.sleep is stubbed; let the post lane run between ticks
        if state["total"] > 3000:
            gate.release.set()

    box: dict = {}

    def target():
        try:
            box["code"] = loop.run(cfg, sleep=sleep)
            box["finished_at_return"] = gate.finished.is_set()
            box["released_by_ticks"] = state["after"] >= release_after
        except BaseException as exc:  # noqa: BLE001
            box["exc"] = repr(exc)

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(60)
    if t.is_alive():
        gate.release.set()
        t.join(10)
        box["hung"] = True
    box["ticks"] = ticks
    box["sleeps_after_pending"] = state["after"]
    return box


def test_state_starts_without_a_pending_update():
    from autoclip import loop

    st = loop.State()
    try:
        assert st.update_pending is False
    finally:
        st.pool.shutdown(wait=False)
        st.research_pool.shutdown(wait=False)


def test_tick_that_finds_new_code_marks_the_state_pending_and_one_that_finds_none_does_not(loop_env, monkeypatch):
    from autoclip import loop

    env = loop_env
    st = loop.State()
    try:
        install_oracle(monkeypatch, Oracle(when=lambda: False))
        loop.tick(env.conn, env.cfg, st, wait_heavy=True, now=NOW)
        assert st.update_pending is False

        install_oracle(monkeypatch, Oracle(when=lambda: True))
        loop.tick(env.conn, env.cfg, st, wait_heavy=True, now=NOW + timedelta(minutes=1))
        assert st.update_pending is True
    finally:
        st.pool.shutdown(wait=True)
        st.research_pool.shutdown(wait=True)


def test_tick_with_an_update_pending_starts_no_heavy_job_but_post_and_submit_still_run(loop_env, monkeypatch):
    from autoclip import loop

    env = loop_env
    install_oracle(monkeypatch, Oracle(when=lambda: True))
    heavy = CountingHeavy()
    install_heavy(monkeypatch, heavy)
    st = loop.State()
    st.update_pending = True
    try:
        out = loop.tick(env.conn, env.cfg, st, wait_heavy=True, now=NOW)
        assert heavy.calls == 0, "no new fetch, clip or render while the code is waiting to be replaced"
        assert "post" in out and "submit" in out, "posting and submitting go on as usual"
    finally:
        st.pool.shutdown(wait=True)
        st.research_pool.shutdown(wait=True)


def test_control_tick_without_a_pending_update_does_start_the_heavy_job(loop_env, monkeypatch):
    from autoclip import loop

    env = loop_env
    install_oracle(monkeypatch, Oracle(when=lambda: False))
    heavy = CountingHeavy()
    install_heavy(monkeypatch, heavy)
    st = loop.State()
    try:
        loop.tick(env.conn, env.cfg, st, wait_heavy=True, now=NOW)
        assert heavy.calls == 1
    finally:
        st.pool.shutdown(wait=True)
        st.research_pool.shutdown(wait=True)


@pytest.fixture
def research_env(renv_factory, monkeypatch):
    from researchkit import NOW as RNOW
    from researchkit import hours

    neutralize_stages(monkeypatch)
    accounts = [{"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": iso(RNOW - timedelta(days=12))}]
    env = renv_factory(research={"every_h": 0.5}, settings={"scout_every_h": 6}, accounts=accounts)
    from autoclip import db

    db.kv_set(env.conn, "last:scout", iso(RNOW - hours(7)))  # the scout is due, so research follows in the same tick
    env.conn.commit()
    return env, RNOW


def test_tick_with_an_update_pending_starts_no_new_research(research_env, monkeypatch):
    from autoclip import loop, research

    env, now = research_env
    gate = ResearchGate()
    gate.release.set()
    monkeypatch.setattr(research, "run", gate)
    install_oracle(monkeypatch, Oracle(when=lambda: True))
    st = loop.State()
    st.update_pending = True
    try:
        out = loop.tick(env.conn, env.cfg, st, now=now)
        assert gate.calls == 0 and "research" not in out
    finally:
        st.research_pool.shutdown(wait=True)
        st.pool.shutdown(wait=True)


def test_control_tick_without_a_pending_update_does_start_research(research_env, monkeypatch):
    from autoclip import loop, research

    env, now = research_env
    gate = ResearchGate()
    gate.release.set()
    monkeypatch.setattr(research, "run", gate)
    install_oracle(monkeypatch, Oracle(when=lambda: False))
    st = loop.State()
    try:
        out = loop.tick(env.conn, env.cfg, st, now=now)
        assert out.get("research") == "started"
        st.research_future.result(timeout=20)
        assert gate.calls == 1
    finally:
        st.research_pool.shutdown(wait=True)
        st.pool.shutdown(wait=True)


def test_run_with_an_update_pending_keeps_ticking_until_the_heavy_job_finishes_then_returns_75_and_frees_the_lock(loop_env, monkeypatch):
    from autoclip import loop

    env = loop_env
    gate = HeavyGate()
    install_heavy(monkeypatch, gate)
    oracle = Oracle(when=gate.started.is_set)
    install_oracle(monkeypatch, oracle)

    env.cfg.tick_seconds = 0.01
    lane_posts: list[bool] = []  # one entry per post stage call: was the update already found?
    real_post = loop.post_stage

    def counted_post(*a, **k):
        lane_posts.append(oracle.fired)
        return real_post(*a, **k)

    monkeypatch.setattr(loop, "post_stage", counted_post)
    box = drive_until_done(loop, env.cfg, monkeypatch, gate, oracle, ready=lambda: sum(lane_posts) >= 5)
    assert "exc" not in box, box.get("exc")
    assert "hung" not in box, "run never returned"
    assert oracle.fired, "the test never got an update to be pending"
    assert box["code"] == 75
    assert box["released_by_ticks"], "run returned before the heavy job was released: it cut the job off"
    assert box["finished_at_return"], "the heavy job ran to completion before run returned"
    assert gate.calls == 1, "no second heavy job was started"
    pending_ticks = [out for pending, out in box["ticks"] if pending]
    assert len(pending_ticks) >= 5, "the loop kept ticking while the job was running"
    assert sum(lane_posts) >= 5, "posting went on (on the post lane) while the update waited"
    assert not [out for _, out in box["ticks"] if "post" in out], "the pass posts nothing while the bot runs"
    assert lock_is_free(env), "loop.lock was released so the next worker can start"


def test_run_with_an_update_pending_also_waits_for_a_running_research_job(research_env, monkeypatch):
    from autoclip import loop, research

    env, _now = research_env
    gate = ResearchGate()
    monkeypatch.setattr(research, "run", gate)
    oracle = Oracle(when=gate.started.is_set)
    install_oracle(monkeypatch, oracle)

    box = drive_until_done(loop, env.cfg, monkeypatch, gate, oracle)
    assert "exc" not in box, box.get("exc")
    assert "hung" not in box
    assert oracle.fired and gate.calls == 1
    assert box["code"] == 75
    assert box["released_by_ticks"] and box["finished_at_return"], "research finished first"
    assert lock_is_free(env)


def test_run_with_an_update_pending_and_nothing_running_returns_75_at_once_and_frees_the_lock(loop_env, monkeypatch):
    from autoclip import loop

    env = loop_env
    install_heavy(monkeypatch, CountingHeavy())
    install_oracle(monkeypatch, Oracle(when=lambda: True))
    box = run_in_thread(loop, env.cfg, sleep=lambda _s: None)
    assert "exc" not in box, box.get("exc")
    assert "hung" not in box
    assert box["code"] == 75
    assert lock_is_free(env)


def test_run_without_an_update_behaves_as_before(loop_env, monkeypatch):
    from autoclip import loop

    env = loop_env
    install_heavy(monkeypatch, CountingHeavy())
    oracle = Oracle(when=lambda: False)
    install_oracle(monkeypatch, oracle)
    box = run_in_thread(loop, env.cfg, max_ticks=3, sleep=lambda _s: None)
    assert "exc" not in box, box.get("exc")
    assert "hung" not in box
    assert box["code"] == 0
    assert lock_is_free(env)


def test_run_once_never_checks_for_an_update(loop_env, monkeypatch):
    from autoclip import loop

    env = loop_env
    install_heavy(monkeypatch, CountingHeavy())
    oracle = Oracle(when=lambda: True)  # would force exit 75 if the check were made
    install_oracle(monkeypatch, oracle)
    box = run_in_thread(loop, env.cfg, once=True, sleep=lambda _s: None)
    assert "exc" not in box, box.get("exc")
    assert "hung" not in box
    assert box["code"] == 0
    assert oracle.calls == 0


def test_run_still_refuses_a_second_instance_while_the_lock_is_held(loop_env, monkeypatch):
    from autoclip import loop

    env = loop_env
    install_oracle(monkeypatch, Oracle(when=lambda: True))
    first = loop.LoopLock(env.cfg.home / "loop.lock")
    assert first.acquire()
    try:
        assert loop.run(env.cfg, max_ticks=1, sleep=lambda _s: None) == 1
    finally:
        first.release()


# ================================================================================================================
# CLI wiring
# ================================================================================================================
def test_cli_loop_hands_over_to_the_supervisor_and_returns_its_code(env, monkeypatch):
    from autoclip import cli, loop, selfupdate

    seen: list = []

    def fake_supervise(argv, *a, **k):
        seen.append(list(argv))
        return 5

    _patch_everywhere(monkeypatch, selfupdate.supervise, fake_supervise)
    monkeypatch.setattr(selfupdate, "supervise", fake_supervise)
    ran_in_process: list = []
    monkeypatch.setattr(loop, "run", lambda *a, **k: ran_in_process.append(1) or 0)

    assert cli.main(["--home", str(env.home), "loop", "--max-ticks", "2"]) == 5
    assert len(seen) == 1
    flat = seen[0]
    assert "--max-ticks" in flat and flat[flat.index("--max-ticks") + 1] == "2", "the flags are handed over"
    assert ran_in_process == [], "the supervising command does not run the loop itself"


def test_cli_loop_worker_runs_the_loop_in_process_and_passes_its_exit_code_through(env, monkeypatch):
    from autoclip import cli, loop, selfheal, selfupdate

    monkeypatch.setattr(selfheal, "sync_repos", lambda cfg, conn=None, **k: [], raising=False)
    calls: list[dict] = []

    def fake_run(cfg, once=False, max_ticks=None, **k):
        calls.append({"once": once, "max_ticks": max_ticks})
        return 75

    monkeypatch.setattr(loop, "run", fake_run)
    supervised: list = []
    monkeypatch.setattr(selfupdate, "supervise", lambda *a, **k: supervised.append(1) or 0)

    assert cli.main(["--home", str(env.home), "loop-worker", "--once"]) == 75
    assert calls == [{"once": True, "max_ticks": None}]
    assert supervised == [], "the worker is not supervised again"
