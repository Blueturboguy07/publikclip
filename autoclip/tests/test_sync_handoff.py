"""Dependency sync hand-off on self-update (rules W1, W2, V2, V3, V4, V6 of ROUND-SPEC.md). Written from the spec only.

Round 3: V1's "compare the dependency files before and after this call's pull" is replaced by W2 (the decision comes
from the applied-dependency record versus dep(H); the record file and its property test are in
test_sync_applied_record.py). The old V1/V6 property over sequences is superseded by that W2 property. The starter flags
are W1. Every Ops here starts with a record that says "the environment matches the head the clone starts at"
(Ops(..., env=env) writes it through selfupdate.write_applied), so a later change in the dependency files is a real change
against the record. A Windows hand-off does not write the record (only the script does, after a healthy result):
`Ops.mark_applied(env)` stands for "the script finished healthy".

Seams used (the "Public contract" of the round spec, nothing else):
  selfupdate.pull_all(cfg, git=..., run_cmd=..., is_windows=None|bool, handoff=callable, health=callable, git_bytes=callable)
      git_bytes(args, cwd) -> (returncode, stdout bytes, stderr text): the reader of committed bytes; every pull here injects
      Ops.git_bytes (real git on the temp repos), because the suite blocks subprocess for the code under test.
      handoff(script_path: Path, log_path: Path, digest: str, head: str) -> None   (raises when the start fails)
      health() -> (ok: bool, error_text: str)
  selfupdate.last_handoff(cfg) -> bool
  selfupdate.supervise(argv, spawn=..., pull=..., sleep=..., clock=..., is_windows=..., handoff=..., health=...)
  in-process sync calls are seen through run_cmd (argv with "uv", "sync").

The ops repo is a real git repository inside tmp_path (a bare origin, the clone that runs and a pusher clone), laid out
like the real ops repo: <repo>/autoclip/pyproject.toml, <repo>/autoclip/uv.lock, <repo>/autoclip/scripts/windows/...
Dependency changes are real commits, so the comparison of D(h0) with D(h1) can use git or the work tree.

Guesses kept in one place (see events / event_error):
  * events are log records whose "msg" contains the spec wording (compared in lower case);
  * an owner notice is such a record with notify_owner true (and a line in needs-you.md); level word "warn" or "warning";
  * the error line of "environment broken after sync" is the record's "error" field (as in test_sync_failure.py).
"""
from __future__ import annotations

import hashlib
import itertools
import subprocess
import sys
from pathlib import Path

import pytest
from test_selfupdate import (CP, Harness, World, _REAL_POPEN, _git_env, g, guarded_git, log_records, needs_you_lines,
                             set_repos)

_UNIQUE = itertools.count(1)

WARN = ("warn", "warning")

SKIPPED = "uv sync skipped, dependencies unchanged"
HANDED = "dependency update handed off"
HANDOFF_FAILED = "dependency hand-off failed"
SYNC_FAILED = "uv sync failed"
BROKEN = "environment broken after sync"

SCRIPT_REL = Path("autoclip") / "scripts" / "windows" / "sync-restart.ps1"
PYPROJECT = "autoclip/pyproject.toml"
LOCK = "autoclip/uv.lock"
ROOT_LOCK = "uv.lock"
SRC = "autoclip/src/mod.py"

DEP_KINDS = ["pyproject", "lock", "both"]
NON_DEP_KINDS = ["none", "src", "root_lock", "bounce"]


@pytest.fixture
def env(make_env):
    return make_env()


# ----------------------------------------------------------------------------------------------------------------
# a real ops repo in tmp_path
# ----------------------------------------------------------------------------------------------------------------
class Ops:
    """The ops clone the loop runs from, plus the pusher that publishes commits. Every text is unique."""

    def __init__(self, base: Path, monkeypatch, *, with_script: bool = True, env=None) -> None:
        self.salt = next(_UNIQUE)
        self.n = 0
        self.world = World(base)
        self.git = guarded_git(base)
        files = {
            PYPROJECT: self.text("pyproject"),
            LOCK: self.text("lock"),
            ROOT_LOCK: self.text("root-lock"),
            SRC: self.text("src"),
        }
        if with_script:
            files[SCRIPT_REL.as_posix()] = "# stand-in for the hand-off script (never run by the tests)\n"
        self.publish(files)
        g(self.world.repo, "pull", "-q", "--ff-only")
        set_repos(monkeypatch, [self.world.repo])
        if env is not None:
            self.mark_applied(env)  # the environment in use matches the head the clone starts at

    @property
    def repo(self) -> Path:
        return self.world.repo

    @property
    def script(self) -> Path:
        return self.repo / SCRIPT_REL

    def git_bytes(self, args, cwd):
        """The injectable reader of committed bytes (round 3 contract): (returncode, stdout bytes, stderr text)."""
        a = [str(x) for x in args]
        proc = _REAL_POPEN(["git", *a], cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_git_env())
        out, err = proc.communicate(timeout=60)
        return proc.returncode, out, err.decode("utf-8", "replace")

    def dep_of(self, sha: str | None = None) -> str:
        """dep(h) of the round spec, computed here from the committed bytes: sha256(pyproject, 0x00, uv.lock)."""
        sha = sha or self.world.head()
        parts = []
        for rel in (PYPROJECT, LOCK):
            proc = _REAL_POPEN(["git", "show", f"{sha}:{rel}"], cwd=str(self.world.pusher), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=_git_env())
            out, err = proc.communicate(timeout=60)
            assert proc.returncode == 0, err
            parts.append(out)
        return hashlib.sha256(parts[0] + b"\0" + parts[1]).hexdigest()

    def mark_applied(self, env) -> None:
        """The applied-dependency record says: healthy environment for the clone's current head."""
        from autoclip import selfupdate

        head = self.world.head()
        selfupdate.write_applied(env.cfg, self.dep_of(head), head)

    def text(self, what: str) -> str:
        self.n += 1
        return f"# {what} {self.salt}-{self.n}\n"

    def publish(self, files: dict[str, str]) -> str:
        for rel, body in files.items():
            p = self.world.pusher / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body)
        g(self.world.pusher, "add", "-A")
        g(self.world.pusher, "commit", "-q", "-m", f"upstream {self.n}")
        g(self.world.pusher, "push", "-q", "origin", "main")
        return self.world.head(self.world.pusher)

    def change(self, kind: str) -> None:
        """Publish what `kind` says (one of DEP_KINDS or NON_DEP_KINDS or 'newline')."""
        if kind == "none":
            return
        if kind == "src":
            self.publish({SRC: self.text("src")})
        elif kind == "pyproject":
            self.publish({PYPROJECT: self.text("pyproject")})
        elif kind == "lock":
            self.publish({LOCK: self.text("lock")})
        elif kind == "both":
            self.publish({PYPROJECT: self.text("pyproject"), LOCK: self.text("lock")})
        elif kind == "root_lock":
            self.publish({ROOT_LOCK: self.text("root-lock")})
        elif kind == "bounce":  # the lock changes and changes back: two commits, same bytes at both ends
            orig = (self.world.pusher / LOCK).read_text()
            self.publish({LOCK: self.text("lock")})
            self.publish({LOCK: orig})
        elif kind == "newline":  # one byte more at the end of uv.lock
            self.publish({LOCK: (self.world.pusher / LOCK).read_text() + "\n"})
        else:
            raise AssertionError(kind)

    def rewind_one_commit(self) -> None:
        """Put the clone one commit back (as if the supervisor had not yet taken it), keeping origin as it is."""
        g(self.repo, "reset", "--hard", "-q", "HEAD~1")


# ----------------------------------------------------------------------------------------------------------------
# recorders for the injected seams
# ----------------------------------------------------------------------------------------------------------------
class Rec:
    """Records the run_cmd calls, the hand-off starts and the health checks, in one ordered list."""

    def __init__(self, *, sync_rc: int = 0, sync_err: str = "", health_result=(True, ""), handoff_exc=None) -> None:
        self.order: list[tuple] = []
        self.sync_rc = sync_rc
        self.sync_err = sync_err
        self.health_result = health_result
        self.handoff_exc = handoff_exc

    def run(self, *a, **k):
        argv = a[0] if a else k.get("args", k.get("cmd", []))
        argv = [str(x) for x in ([argv] if isinstance(argv, (str, Path)) else argv)]
        self.order.append(("run", argv))
        if "sync" in argv:
            return CP(self.sync_rc, "Resolved 30 packages in 3ms\n" if self.sync_rc == 0 else "", self.sync_err)
        return CP(0, "", "")

    def handoff(self, script_path, log_path, digest, head):
        self.order.append(("handoff", Path(script_path), Path(log_path), digest, head))
        if self.handoff_exc is not None:
            raise self.handoff_exc

    def health(self):
        self.order.append(("health",))
        return self.health_result

    @property
    def syncs(self) -> list[list[str]]:
        return [e[1] for e in self.order if e[0] == "run" and "sync" in e[1]]

    @property
    def handoffs(self) -> list[tuple]:
        return [e for e in self.order if e[0] == "handoff"]

    @property
    def healths(self) -> int:
        return sum(1 for e in self.order if e[0] == "health")

    def kinds(self) -> list[str]:
        out = []
        for e in self.order:
            if e[0] == "run":
                if "sync" in e[1]:
                    out.append("sync")
            else:
                out.append(e[0])
        return out


def pull(env, ops: Ops, rec: Rec, *, windows: bool | None):
    from autoclip import selfupdate

    results = selfupdate.pull_all(env.cfg, git=ops.git, git_bytes=ops.git_bytes, run_cmd=rec.run, is_windows=windows,
                                  handoff=rec.handoff, health=rec.health)
    return results, selfupdate.last_handoff(env.cfg)


# ----------------------------------------------------------------------------------------------------------------
# readers
# ----------------------------------------------------------------------------------------------------------------
def events(env, phrase: str) -> list[dict]:
    return [r for r in log_records(env) if phrase in str(r.get("msg", "")).lower()]


def notices(env, phrase: str) -> int:
    """Owner notices for an event. The log and needs-you.md carry the same notice: take the larger count."""
    logged = [r for r in events(env, phrase) if r.get("notify_owner")]
    lines = [ln for ln in needs_you_lines(env) if phrase in ln.lower()]
    return max(len(logged), len(lines))


def event_error(rec: dict, phrase: str) -> str:
    for key in ("error", "err", "detail", "text"):
        if key in rec:
            return str(rec[key])
    msg = str(rec.get("msg", ""))
    i = msg.lower().find(phrase)
    assert i >= 0, rec
    rest = msg[i + len(phrase):].lstrip(" :-")
    assert rest, f"the event carries no error text at all: {rec!r}"
    return rest


def assert_ok_results(results, ops: Ops) -> None:
    assert [ok for _p, ok, _t in results] == [True], results
    assert Path(results[0][0]).resolve() == ops.repo.resolve()


# ================================================================================================================
# W2 (was V1): skip when the applied record already matches dep(H)
# ================================================================================================================
@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("kind", ["src", "root_lock", "bounce", "none"])
def test_W2_no_change_in_the_two_dependency_files_means_no_sync_no_handoff_and_an_info_event(env, monkeypatch, tmp_path, windows, kind):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change(kind)
    rec = Rec()
    results, handed = pull(env, ops, rec, windows=windows)
    assert_ok_results(results, ops)
    assert rec.syncs == [], f"{kind}: dep(H) equals the applied record, yet uv sync ran: {rec.syncs}"
    assert rec.handoffs == []
    assert rec.healths == 0, "nothing was synced, so there is nothing to check"
    assert handed is False
    skipped = events(env, SKIPPED)
    assert len(skipped) == 1, f"one 'skipped' event per pull, got {skipped!r}"
    assert str(skipped[0].get("level", "")).lower() == "info", skipped[0]
    assert not skipped[0].get("notify_owner")
    assert notices(env, SKIPPED) == 0


def test_W2_the_head_really_moved_in_the_src_only_case(env, monkeypatch, tmp_path):
    """Guard against a vacuous W2: the pull did bring the new commit."""
    ops = Ops(tmp_path, monkeypatch, env=env)
    before = ops.world.head()
    ops.change("src")
    pull(env, ops, Rec(), windows=False)
    assert ops.world.head() != before


@pytest.mark.parametrize("kind", ["pyproject", "lock", "both", "newline"])
def test_W2_any_byte_difference_in_either_file_is_a_change(env, monkeypatch, tmp_path, kind):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change(kind)
    rec = Rec()
    pull(env, ops, rec, windows=False)
    assert len(rec.syncs) == 1, f"{kind}: the dependency files differ, one uv sync is expected"
    assert events(env, SKIPPED) == []


def test_W2_a_change_that_is_undone_inside_the_same_pull_is_no_change(env, monkeypatch, tmp_path):
    """dep(H) is compared with the record, not commit by commit."""
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("bounce")
    rec = Rec()
    pull(env, ops, rec, windows=True)
    assert rec.syncs == [] and rec.handoffs == []
    assert len(events(env, SKIPPED)) == 1


def test_W2_a_dependency_file_outside_the_autoclip_folder_does_not_count(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("root_lock")
    rec = Rec()
    pull(env, ops, rec, windows=True)
    assert rec.syncs == [] and rec.handoffs == []


def test_W2_a_second_pull_with_nothing_new_after_a_healthy_in_process_sync_does_nothing(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec()
    pull(env, ops, rec, windows=False)
    assert len(rec.syncs) == 1
    pull(env, ops, rec, windows=False)
    assert len(rec.syncs) == 1, "the healthy sync was recorded: dep(H) equals the record, no second sync"


def test_W2_a_windows_hand_off_does_not_write_the_record_so_the_next_pull_hands_off_again_until_the_script_has_run(
        env, monkeypatch, tmp_path):
    """Only sync-restart.ps1 writes the record after a hand-off. Until it has, the decision is the same: (R, d) alone."""
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec()
    pull(env, ops, rec, windows=True)
    pull(env, ops, rec, windows=True)
    assert len(rec.handoffs) == 2, "the record still differs from dep(H): hand off again"
    ops.mark_applied(env)  # the script finished healthy
    pull(env, ops, rec, windows=True)
    assert len(rec.handoffs) == 2 and rec.syncs == [], "the record matches now: nothing to do"


def test_W2_the_supervisor_restarts_the_worker_after_a_pull_that_changed_no_dependency(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("src")
    rec = Rec()

    def do_pull():
        return selfupdate.pull_all(env.cfg, git=ops.git, git_bytes=ops.git_bytes, run_cmd=rec.run, is_windows=True,
                                   handoff=rec.handoff, health=rec.health)

    h = Harness([75, 0], pull_result=do_pull)
    code = selfupdate.supervise(["--max-ticks", "7"], spawn=h.spawn, pull=h.pull, sleep=h.sleep, clock=h.clock,
                                is_windows=True, handoff=rec.handoff, health=rec.health)
    assert code == 0
    assert len(h.spawns) == 2, "worker restarts as today"
    assert rec.syncs == [] and rec.handoffs == []


# ================================================================================================================
# V2 Windows hand-off
# ================================================================================================================
@pytest.mark.parametrize("kind", DEP_KINDS)
def test_V2_windows_dependency_change_is_handed_off_once_and_not_synced_in_process(env, monkeypatch, tmp_path, kind):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change(kind)
    rec = Rec()
    results, handed = pull(env, ops, rec, windows=True)
    assert_ok_results(results, ops)
    assert rec.syncs == [], f"on Windows the supervisor never runs uv sync itself: {rec.syncs}"
    assert len(rec.handoffs) == 1, rec.order
    _tag, script, log, digest, head = rec.handoffs[0]
    assert script.resolve() == ops.script.resolve()
    assert log.resolve() == (env.cfg.logs_dir / "sync-restart.log").resolve()
    assert digest == ops.dep_of(), "the hand-off carries dep(H), computed from the committed bytes"
    assert head == ops.world.head(), "and the ops head it was computed for"
    assert handed is True
    assert rec.healths == 0, "the health check after a hand-off runs inside the script, not in the supervisor"
    assert events(env, SKIPPED) == []


def test_V2_the_handoff_is_a_warning_event_that_notifies_the_owner_once(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    pull(env, ops, Rec(), windows=True)
    ev = events(env, HANDED)
    assert len(ev) == 1, ev
    assert str(ev[0].get("level", "")).lower() in WARN, ev[0]
    assert ev[0].get("notify_owner"), ev[0]
    assert notices(env, HANDED) == 1


def test_V2_the_same_ops_head_notifies_the_owner_once_and_a_new_head_notifies_again(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec()
    pull(env, ops, rec, windows=True)
    ops.rewind_one_commit()
    pull(env, ops, rec, windows=True)
    assert len(rec.handoffs) == 2, "both pulls changed the dependency files, so both handed off"
    assert notices(env, HANDED) == 1, "same ops head: the owner hears it once"
    ops.change("pyproject")
    pull(env, ops, rec, windows=True)
    assert len(rec.handoffs) == 3
    assert notices(env, HANDED) == 2, "a new ops head notifies again"


def test_V2_last_handoff_is_true_only_for_the_call_that_handed_off(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    rec = Rec()
    ops.change("lock")
    _r, handed = pull(env, ops, rec, windows=True)
    assert handed is True
    ops.mark_applied(env)  # the script ran and was healthy; only then does the record catch up
    ops.change("src")
    _r, handed = pull(env, ops, rec, windows=True)
    assert handed is False, "this call changed no dependency"
    ops.change("pyproject")
    _r, handed = pull(env, ops, rec, windows=True)
    assert handed is True
    ops.mark_applied(env)
    ops.change("pyproject")
    _r, handed = pull(env, ops, rec, windows=False)
    assert handed is False, "not Windows: nothing handed off"


def test_V2_a_missing_script_is_a_warning_with_owner_notice_and_the_sync_runs_in_process(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env, with_script=False)
    assert not ops.script.exists()
    ops.change("lock")
    rec = Rec()
    results, handed = pull(env, ops, rec, windows=True)
    assert_ok_results(results, ops)
    assert rec.handoffs == [], "a script that is not there is never started"
    assert len(rec.syncs) == 1, "the bot is not left silently stale: the in-process sync runs"
    assert handed is False
    ev = events(env, HANDOFF_FAILED)
    assert len(ev) == 1, ev
    assert str(ev[0].get("level", "")).lower() in WARN
    assert ev[0].get("notify_owner")
    assert notices(env, HANDOFF_FAILED) == 1
    assert events(env, HANDED) == []


def test_V2_a_start_that_raises_is_a_warning_with_owner_notice_and_the_sync_runs_in_process(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec(handoff_exc=OSError("[WinError 2] cannot start powershell"))
    results, handed = pull(env, ops, rec, windows=True)
    assert_ok_results(results, ops)
    assert len(rec.handoffs) == 1, "the start was tried"
    assert len(rec.syncs) == 1, "start failed: continue as V3 (in-process sync)"
    assert handed is False
    ev = events(env, HANDOFF_FAILED)
    assert len(ev) == 1 and ev[0].get("notify_owner"), ev
    assert str(ev[0].get("level", "")).lower() in WARN
    assert notices(env, HANDOFF_FAILED) == 1
    order = rec.kinds()
    assert order.index("handoff") < order.index("sync"), order


def test_V2_after_a_failed_start_the_fallback_sync_is_health_checked(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec(handoff_exc=RuntimeError("no powershell"))
    pull(env, ops, rec, windows=True)
    assert rec.kinds() == ["handoff", "sync", "health"], rec.kinds()


def test_V2_a_hand_off_failure_notice_is_once_per_ops_head(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env, with_script=False)
    ops.change("lock")
    rec = Rec(health_result=(False, "error: still broken\n"))  # an unhealthy sync leaves the record: the next pull retries
    pull(env, ops, rec, windows=True)
    ops.rewind_one_commit()
    pull(env, ops, rec, windows=True)
    assert len(rec.syncs) == 2
    assert notices(env, HANDOFF_FAILED) == 1
    ops.change("lock")
    pull(env, ops, rec, windows=True)
    assert notices(env, HANDOFF_FAILED) == 2


def test_V2_supervise_after_a_handoff_returns_zero_and_never_starts_another_worker(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec()

    def do_pull():
        return selfupdate.pull_all(env.cfg, git=ops.git, git_bytes=ops.git_bytes, run_cmd=rec.run, is_windows=True,
                                   handoff=rec.handoff, health=rec.health)

    h = Harness([75], pull_result=do_pull)  # a second spawn would trip the harness's "unplanned child" assert
    code = selfupdate.supervise(["--max-ticks", "7"], spawn=h.spawn, pull=h.pull, sleep=h.sleep, clock=h.clock,
                                is_windows=True, handoff=rec.handoff, health=rec.health)
    assert code == 0
    assert len(h.spawns) == 1, "the script stops and restarts everything: no new worker after the hand-off"
    assert h.kinds.count("pull") == 1
    assert len(rec.handoffs) == 1 and rec.syncs == []


def test_V2_supervise_after_a_failed_handoff_syncs_in_process_and_starts_the_worker_again(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = Ops(tmp_path, monkeypatch, env=env, with_script=False)
    ops.change("lock")
    rec = Rec()

    def do_pull():
        return selfupdate.pull_all(env.cfg, git=ops.git, git_bytes=ops.git_bytes, run_cmd=rec.run, is_windows=True,
                                   handoff=rec.handoff, health=rec.health)

    h = Harness([75, 0], pull_result=do_pull)
    code = selfupdate.supervise(["--max-ticks", "7"], spawn=h.spawn, pull=h.pull, sleep=h.sleep, clock=h.clock,
                                is_windows=True, handoff=rec.handoff, health=rec.health)
    assert code == 0
    assert len(h.spawns) == 2
    assert len(rec.syncs) == 1
    assert notices(env, HANDOFF_FAILED) == 1


def test_V2_supervise_passes_the_three_keyword_arguments_on_to_its_default_pull_all_call(env, monkeypatch):
    """Ruling: only the DEFAULT pull (selfupdate.pull_all) gets is_windows, handoff and health; an injected `pull`
    keeps its zero-argument signature. So: no `pull` given, pull_all replaced by a recorder."""
    from autoclip import selfupdate

    seen: list[dict] = []

    def fake_pull_all(cfg, *a, **k):
        seen.append(dict(k))
        return [(Path("/fake/ops"), True, "Already up to date.")]

    monkeypatch.setattr(selfupdate, "pull_all", fake_pull_all)

    def my_handoff(script, log, digest, head):
        return None

    def my_health():
        return True, ""

    h = Harness([75, 0])
    code = selfupdate.supervise(["--max-ticks", "7"], spawn=h.spawn, sleep=h.sleep, clock=h.clock,
                                is_windows=True, handoff=my_handoff, health=my_health)
    assert code == 0
    assert seen, "the supervisor never called pull_all"
    assert seen[0].get("is_windows") is True
    assert seen[0].get("handoff") is my_handoff
    assert seen[0].get("health") is my_health


def test_V2_an_injected_pull_keeps_a_zero_argument_signature(env):
    from autoclip import selfupdate

    calls: list = []

    def my_pull():
        calls.append(1)
        return [(Path("/fake/ops"), True, "Already up to date.")]

    h = Harness([75, 0])
    code = selfupdate.supervise(["--max-ticks", "7"], spawn=h.spawn, pull=my_pull, sleep=h.sleep, clock=h.clock)
    assert code == 0 and calls == [1] and len(h.spawns) == 2


# ================================================================================================================
# W1 the default starter
# ================================================================================================================
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
DETACHED_PROCESS = 0x00000008
BREAKAWAY_WARNING = "dependency hand-off started without breakaway"


class Launcher:
    """A stand-in for subprocess.Popen. `refuse` decides per call (by creationflags) whether the start is refused."""

    def __init__(self, refuse=None) -> None:
        self.launched: list[tuple] = []
        self.refuse = refuse

    def __call__(self, *a, **k):
        self.launched.append((a, k))
        if self.refuse is not None and self.refuse(k.get("creationflags", 0), len(self.launched)):
            raise PermissionError(5, "Access is denied")
        proc = type("FakeProc", (), {})()
        proc.pid = 4242
        proc.poll = lambda: None
        return proc


def argv_of(call) -> list[str]:
    a, k = call
    return [str(x) for x in (a[0] if a else k["args"])]


def run_default_starter(env, ops, monkeypatch, launcher: Launcher) -> Rec:
    monkeypatch.setattr(subprocess, "Popen", launcher)
    from autoclip import selfupdate

    rec = Rec()
    selfupdate.pull_all(env.cfg, git=ops.git, git_bytes=ops.git_bytes, run_cmd=rec.run, is_windows=True, health=rec.health)  # no handoff given
    return rec


def test_W1_the_default_starter_runs_powershell_with_the_script_and_passes_the_digest_and_the_head(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    launcher = Launcher()
    rec = run_default_starter(env, ops, monkeypatch, launcher)
    assert rec.syncs == [], "default starter used, so no in-process sync"
    assert len(launcher.launched) == 1, "exactly one detached process is started"
    argv = argv_of(launcher.launched[0])
    assert argv[0].lower() in ("powershell.exe", "powershell")
    assert argv[1:6] == ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", argv[5]]
    assert Path(argv[5]).resolve() == ops.script.resolve()
    rest = argv[6:]
    assert "-Digest" in rest and rest[rest.index("-Digest") + 1] == ops.dep_of(), rest
    assert "-Head" in rest and rest[rest.index("-Head") + 1] == ops.world.head(), rest


def test_W1_the_start_flags_hide_the_window_and_break_away_and_never_detach(env, monkeypatch, tmp_path):
    """W1: flags & 0x8 = 0 and flags & 0x08000000 != 0 (F1: DETACHED_PROCESS runs nothing); new group; breakaway first."""
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    launcher = Launcher()
    run_default_starter(env, ops, monkeypatch, launcher)
    _a, k = launcher.launched[0]
    flags = k.get("creationflags", 0)
    assert flags & DETACHED_PROCESS == 0, "DETACHED_PROCESS (0x8) makes powershell.exe exit 0 without running the script"
    assert flags & CREATE_NO_WINDOW, "CREATE_NO_WINDOW is what lets the script run and survive its starter"
    assert flags & CREATE_NEW_PROCESS_GROUP, "new process group"
    assert flags & CREATE_BREAKAWAY_FROM_JOB, "the first try asks to break away from the task's job object"
    assert k.get("close_fds", True) is True, "no inherited handles"


def test_W1_stdin_is_devnull_and_output_is_appended_to_sync_restart_out_never_to_the_log_the_script_writes(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    logs = env.cfg.logs_dir
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "sync-restart.out").write_text("OLD OUTPUT\n")
    (logs / "sync-restart.log").write_text("SCRIPT LINE\n")
    launcher = Launcher()
    run_default_starter(env, ops, monkeypatch, launcher)
    _a, k = launcher.launched[0]
    assert k.get("stdin") == subprocess.DEVNULL, "stdin is DEVNULL"
    out = k.get("stdout")
    assert out is not None and out is not subprocess.PIPE, "stdout goes to a file"
    name = getattr(out, "name", None)
    assert name is not None, "stdout is a file object that has a path (so the test can tell where it goes)"
    assert Path(str(name)).resolve() == (logs / "sync-restart.out").resolve(), f"stdout goes to {name}"
    err = k.get("stderr")
    assert err is subprocess.STDOUT or err is out or Path(str(getattr(err, "name", ""))).resolve() == (logs / "sync-restart.out").resolve(), \
        f"stderr goes to the same file: {err!r}"
    assert (logs / "sync-restart.out").read_text().startswith("OLD OUTPUT\n"), "append, not truncate"
    assert (logs / "sync-restart.log").read_text() == "SCRIPT LINE\n", "sync-restart.log is only written by the script"


def test_W1_when_breakaway_is_refused_the_start_is_retried_without_it_with_the_warning_and_counts_as_handed_off(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    launcher = Launcher(refuse=lambda flags, n: bool(flags & CREATE_BREAKAWAY_FROM_JOB))
    rec = run_default_starter(env, ops, monkeypatch, launcher)
    assert len(launcher.launched) == 2, "refused once, tried again"
    _a, k2 = launcher.launched[1]
    flags = k2.get("creationflags", 0)
    assert not flags & CREATE_BREAKAWAY_FROM_JOB, "the retry drops the breakaway flag"
    assert flags & CREATE_NO_WINDOW and flags & CREATE_NEW_PROCESS_GROUP and not flags & DETACHED_PROCESS, hex(flags)
    assert argv_of(launcher.launched[0]) == argv_of(launcher.launched[1]), "same command line both times"
    assert rec.syncs == [], "the retry started: no in-process sync"
    assert events(env, HANDOFF_FAILED) == []
    assert len(events(env, HANDED)) == 1
    warn = events(env, BREAKAWAY_WARNING)
    assert len(warn) == 1, warn
    assert str(warn[0].get("level", "")).lower() in WARN


def test_W1_a_start_refused_both_ways_is_a_failed_hand_off_and_the_sync_runs_in_process(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    launcher = Launcher(refuse=lambda flags, n: True)
    rec = run_default_starter(env, ops, monkeypatch, launcher)
    assert len(launcher.launched) == 2
    assert len(rec.syncs) == 1 and rec.kinds() == ["sync", "health"], rec.kinds()
    assert notices(env, HANDOFF_FAILED) == 1
    assert events(env, HANDED) == []


def test_W1_a_start_that_works_the_first_time_has_no_breakaway_warning(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    launcher = Launcher()
    run_default_starter(env, ops, monkeypatch, launcher)
    assert len(launcher.launched) == 1
    assert events(env, BREAKAWAY_WARNING) == []


# ================================================================================================================
# V3 other systems
# ================================================================================================================
@pytest.mark.parametrize("kind", DEP_KINDS)
def test_V3_on_other_systems_a_dependency_change_syncs_in_process_once_and_hands_nothing_off(env, monkeypatch, tmp_path, kind):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change(kind)
    rec = Rec()
    results, handed = pull(env, ops, rec, windows=False)
    assert_ok_results(results, ops)
    assert len(rec.syncs) == 1
    assert rec.syncs[0][:2] == ["uv", "sync"], rec.syncs
    assert rec.handoffs == []
    assert handed is False
    assert events(env, HANDED) == [] and events(env, HANDOFF_FAILED) == []
    assert notices(env, HANDED) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="this test pins the non-Windows default")
def test_V3_the_default_platform_check_is_the_real_one(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec()
    results, handed = pull(env, ops, rec, windows=None)
    assert_ok_results(results, ops)
    assert len(rec.syncs) == 1 and rec.handoffs == [] and handed is False


def test_V3_a_failed_in_process_sync_still_notifies_once_and_never_fails_the_pull(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec(sync_rc=2, sync_err="error: failed to remove file `x.exe`: Access is denied. (os error 5)\n")
    results, _h = pull(env, ops, rec, windows=False)
    assert_ok_results(results, ops)
    assert notices(env, SYNC_FAILED) == 1
    assert rec.healths == 0, "a sync that failed is not health-checked"
    assert events(env, BROKEN) == []


def test_V3_the_supervisor_restarts_the_worker_after_the_in_process_sync(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec()

    def do_pull():
        return selfupdate.pull_all(env.cfg, git=ops.git, git_bytes=ops.git_bytes, run_cmd=rec.run, is_windows=False,
                                   handoff=rec.handoff, health=rec.health)

    h = Harness([75, 0], pull_result=do_pull)
    code = selfupdate.supervise(["--max-ticks", "7"], spawn=h.spawn, pull=h.pull, sleep=h.sleep, clock=h.clock,
                                is_windows=False, handoff=rec.handoff, health=rec.health)
    assert code == 0
    assert len(h.spawns) == 2
    assert len(rec.syncs) == 1 and rec.handoffs == []


# ================================================================================================================
# V4 health check after an in-process sync
# ================================================================================================================
def test_V4_a_healthy_environment_after_the_sync_sends_no_notice(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec(health_result=(True, ""))
    pull(env, ops, rec, windows=False)
    assert rec.kinds() == ["sync", "health"], "the check runs once, after the sync"
    assert events(env, BROKEN) == []
    assert notices(env, BROKEN) == 0


def test_V4_a_broken_environment_is_a_warning_with_owner_notice_and_the_first_error_line(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    text = "Traceback (most recent call last):\n  File \"<string>\", line 1\nerror: No module named autoclip\nmore\n"
    rec = Rec(health_result=(False, text))
    results, _h = pull(env, ops, rec, windows=False)
    assert_ok_results(results, ops)
    ev = events(env, BROKEN)
    assert len(ev) == 1, ev
    assert str(ev[0].get("level", "")).lower() in WARN
    assert ev[0].get("notify_owner")
    assert notices(env, BROKEN) == 1
    assert event_error(ev[0], BROKEN).strip().lower().startswith("error: no module named autoclip"), ev[0]


def test_V4_without_an_error_line_the_first_nonempty_line_is_logged(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec(health_result=(False, "\n  \nImportError: DLL load failed while importing _yaml\nsecond line\n"))
    pull(env, ops, rec, windows=False)
    ev = events(env, BROKEN)
    assert len(ev) == 1
    assert event_error(ev[0], BROKEN).strip() == "ImportError: DLL load failed while importing _yaml"


def test_V4_a_long_error_line_is_cut_to_300_characters(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    pull(env, ops, Rec(health_result=(False, "error: " + "z" * 900 + "\n")), windows=False)
    err = event_error(events(env, BROKEN)[0], BROKEN)
    assert len(err) <= 300 and err.lstrip().lower().startswith("error: zzzz") and len(err.strip()) >= 297


def test_V4_the_broken_notice_is_once_per_ops_head(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec(health_result=(False, "error: boom\n"))
    pull(env, ops, rec, windows=False)
    ops.rewind_one_commit()
    pull(env, ops, rec, windows=False)
    assert rec.healths == 2 and len(rec.syncs) == 2
    assert notices(env, BROKEN) == 1
    ops.change("lock")
    pull(env, ops, rec, windows=False)
    assert notices(env, BROKEN) == 2


def test_V4_a_broken_environment_still_starts_the_worker(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec(health_result=(False, "error: No module named autoclip\n"))

    def do_pull():
        return selfupdate.pull_all(env.cfg, git=ops.git, git_bytes=ops.git_bytes, run_cmd=rec.run, is_windows=False,
                                   handoff=rec.handoff, health=rec.health)

    h = Harness([75, 0], pull_result=do_pull)
    code = selfupdate.supervise(["--max-ticks", "7"], spawn=h.spawn, pull=h.pull, sleep=h.sleep, clock=h.clock,
                                is_windows=False, handoff=rec.handoff, health=rec.health)
    assert code == 0
    assert len(h.spawns) == 2, "unchanged restart behaviour: the worker is started even when the check failed"
    assert notices(env, BROKEN) == 1


def test_V4_no_health_check_when_nothing_was_synced(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("src")
    rec = Rec(health_result=(False, "error: should never be read\n"))
    pull(env, ops, rec, windows=False)
    assert rec.healths == 0
    assert events(env, BROKEN) == []


def test_V4_no_health_check_in_the_supervisor_after_a_handoff(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec(health_result=(False, "error: should never be read\n"))
    pull(env, ops, rec, windows=True)
    assert rec.healths == 0
    assert events(env, BROKEN) == []


# ================================================================================================================
# V6 (the W2 property over generated sequences is in test_sync_applied_record.py)
# ================================================================================================================
def test_V6_the_sync_is_one_call_per_changed_pull_and_never_a_second_one_for_the_same_pull(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    rec = Rec()  # healthy: every sync is recorded, so only a real dependency change syncs again
    for kind in ["lock", "src", "pyproject", "none", "both"]:
        ops.change(kind)
        before = len(rec.syncs)
        pull(env, ops, rec, windows=False)
        assert len(rec.syncs) - before == (1 if kind in DEP_KINDS else 0), kind
    assert len(rec.syncs) == 3


def test_V6_a_broken_health_check_does_not_trigger_another_sync(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec(health_result=(False, "error: broken\n"))
    pull(env, ops, rec, windows=False)
    assert len(rec.syncs) == 1, "the supervisor never repairs by syncing again"


def test_V6_a_failed_sync_is_not_retried_by_the_supervisor(env, monkeypatch, tmp_path):
    ops = Ops(tmp_path, monkeypatch, env=env)
    ops.change("lock")
    rec = Rec(sync_rc=2, sync_err="error: failed to remove file\n")
    pull(env, ops, rec, windows=False)
    assert len(rec.syncs) == 1, "no uv sync --reinstall and no second try in the supervisor"
    assert all("--reinstall" not in s for s in rec.syncs)
