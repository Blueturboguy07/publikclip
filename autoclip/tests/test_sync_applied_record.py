"""The applied-dependency record (rule W2 of ROUND-SPEC.md, round 3). Written from the spec only.

Rule W2 in short: dep(h) = sha256(bytes of `git show h:autoclip/pyproject.toml`, one zero byte, bytes of
`git show h:autoclip/uv.lock`). <AUTOCLIP_HOME>/deps-applied.json holds {"digest", "head", "ts"} for the last healthy
environment. After every pull_all, with H the current ops head: no usable record (missing, unreadable, no digest) means
"dependencies changed" (rule X2 of round 4, which replaces the old first-run rule: nothing is recorded unsynced);
dep(H) equal to the record means nothing to do; otherwise Windows hands off and other systems sync in process. The decision depends on (record, dep(H)) only, never on whether this call's pull moved
the head (F2: most pulls are done by another process). A failed or unhealthy sync never updates the record.

Public names used (the contract of the round spec): selfupdate.dep_digest(git, repo, head, git_bytes=None) and the
matching git_bytes keyword of pull_all (git_bytes(args, cwd) -> (returncode, stdout bytes, stderr text), called with
["show", "<head>:<prefix><name>"]; the suite blocks subprocess, so every call here injects a reader), applied_record_path(cfg),
read_applied(cfg), write_applied(cfg, digest, head), pull_all(..., is_windows, handoff, health), and the event texts
"uv sync skipped, dependencies unchanged" (the old "dependency record created" event no longer exists). The expected digests are computed here,
independently, from the committed bytes (`git show` read as bytes), never with the code under test.

Real git repositories in tmp_path (see test_sync_handoff.Ops).
"""
from __future__ import annotations

import itertools
from datetime import datetime
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from test_selfupdate import g
from test_sync_handoff import (BROKEN, DEP_KINDS, HANDOFF_FAILED, LOCK, NON_DEP_KINDS, PYPROJECT, SKIPPED, SYNC_FAILED,
                               Ops, Rec, assert_ok_results, events, notices, pull)

_SETTINGS = dict(derandomize=True, deadline=None, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

CREATED = "dependency record created"


@pytest.fixture
def env(make_env):
    return make_env()


# ----------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------
def record_path(env) -> Path:
    from autoclip import selfupdate

    return Path(selfupdate.applied_record_path(env.cfg))


def read_record(env):
    from autoclip import selfupdate

    return selfupdate.read_applied(env.cfg)


def fresh_ops(env, monkeypatch, tmp_path, **kw) -> Ops:
    """An ops repo with NO record: the next pull_all treats the dependencies as changed (X2)."""
    record_path(env).unlink(missing_ok=True)
    return Ops(tmp_path, monkeypatch, **kw)


def baselined_ops(env, monkeypatch, tmp_path, **kw) -> Ops:
    return Ops(tmp_path, monkeypatch, env=env, **kw)


def clone_pulls_by_itself(ops: Ops) -> None:
    """Another process (the remote tick) pulls the clone: this call's own pull will find nothing new."""
    g(ops.repo, "pull", "-q", "--ff-only")


def publish_bytes(ops: Ops, files: dict[str, bytes]) -> str:
    for rel, body in files.items():
        p = ops.world.pusher / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
    g(ops.world.pusher, "add", "-A")
    g(ops.world.pusher, "commit", "-q", "-m", "bytes")
    g(ops.world.pusher, "push", "-q", "origin", "main")
    clone_pulls_by_itself(ops)
    return ops.world.head()


def action(rec: Rec) -> tuple[int, int]:
    return len(rec.syncs), len(rec.handoffs)


# ================================================================================================================
# dep(h)
# ================================================================================================================
@pytest.mark.parametrize("pyproject,lock", [
    (b"[project]\nname = 'x'\n", b"version = 1\n"),
    (b"ab", b"c"),
    (b"a", b"bc"),
    (b"", b"only the lock"),
    (b"only the pyproject", b""),
])
def test_W2_dep_digest_is_sha256_of_pyproject_a_zero_byte_and_the_lock_read_from_git(env, monkeypatch, tmp_path, pyproject, lock):
    from autoclip import selfupdate

    ops = fresh_ops(env, monkeypatch, tmp_path)
    head = publish_bytes(ops, {PYPROJECT: pyproject, LOCK: lock})
    import hashlib

    want = hashlib.sha256(pyproject + b"\0" + lock).hexdigest()
    got = selfupdate.dep_digest(ops.git, ops.repo, head, git_bytes=ops.git_bytes)
    assert got == want
    assert got == ops.dep_of(head)


def test_W2_the_separator_matters_moving_a_byte_from_one_file_to_the_other_changes_the_digest(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = fresh_ops(env, monkeypatch, tmp_path)
    h1 = publish_bytes(ops, {PYPROJECT: b"ab", LOCK: b"c"})
    h2 = publish_bytes(ops, {PYPROJECT: b"a", LOCK: b"bc"})
    assert selfupdate.dep_digest(ops.git, ops.repo, h1, git_bytes=ops.git_bytes) != selfupdate.dep_digest(ops.git, ops.repo, h2, git_bytes=ops.git_bytes)


def test_W2_the_digest_is_of_the_head_asked_for_not_of_the_work_tree_or_the_current_head(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = fresh_ops(env, monkeypatch, tmp_path)
    old = ops.world.head()
    ops.change("lock")
    clone_pulls_by_itself(ops)
    new = ops.world.head()
    assert old != new
    assert selfupdate.dep_digest(ops.git, ops.repo, old, git_bytes=ops.git_bytes) == ops.dep_of(old)
    assert selfupdate.dep_digest(ops.git, ops.repo, new, git_bytes=ops.git_bytes) == ops.dep_of(new)
    assert ops.dep_of(old) != ops.dep_of(new)


def reader_of(files: dict[str, bytes], calls: list | None = None):
    """A git_bytes reader that answers from what the test itself committed: {"<head>:<path>": bytes}."""
    def read(args, cwd):
        a = [str(x) for x in args]
        if calls is not None:
            calls.append((a, Path(cwd)))
        key = a[1] if len(a) == 2 and a[0] == "show" else None
        if key not in files:
            return 128, b"", f"fatal: path {key!r} does not exist"
        return 0, files[key], ""
    return read


def test_W2_dep_digest_asks_the_bytes_reader_for_the_two_files_at_the_head_in_the_ops_repo(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = fresh_ops(env, monkeypatch, tmp_path)
    head = ops.world.head()
    calls: list = []
    reader = reader_of({f"{head}:{PYPROJECT}": b"P", f"{head}:{LOCK}": b"L"}, calls)
    import hashlib

    got = selfupdate.dep_digest(ops.git, ops.repo, head, git_bytes=reader)
    assert got == hashlib.sha256(b"P" + b"\0" + b"L").hexdigest()
    asked = sorted(a[1] for a, _cwd in calls)
    assert asked == sorted([f"{head}:{PYPROJECT}", f"{head}:{LOCK}"]), asked
    assert all(a[0] == "show" and len(a) == 2 for a, _cwd in calls)
    assert all(Path(cwd).resolve() == ops.repo.resolve() for _a, cwd in calls)


def test_W2_when_a_bytes_reader_is_given_it_alone_supplies_the_bytes(env, monkeypatch, tmp_path):
    """What the work tree and the commit say does not matter: the reader's bytes are hashed."""
    from autoclip import selfupdate

    ops = fresh_ops(env, monkeypatch, tmp_path)
    head = ops.world.head()
    import hashlib

    reader = reader_of({f"{head}:{PYPROJECT}": b"not what was committed", f"{head}:{LOCK}": b"nor this"})
    assert selfupdate.dep_digest(ops.git, ops.repo, head, git_bytes=reader) == \
        hashlib.sha256(b"not what was committed" + b"\0" + b"nor this").hexdigest()


def test_W2_committed_crlf_bytes_are_hashed_as_they_are_in_the_commit_and_differ_from_the_lf_digest(env, monkeypatch, tmp_path):
    """A committed carriage return is part of the digest, not translated away."""
    from autoclip import selfupdate
    import hashlib

    ops = fresh_ops(env, monkeypatch, tmp_path)
    head = ops.world.head()
    crlf = {f"{head}:{PYPROJECT}": b"a = 1\r\nb = 2\r\n", f"{head}:{LOCK}": b"version = 1\r\n"}
    lf = {k: v.replace(b"\r\n", b"\n") for k, v in crlf.items()}
    d_crlf = selfupdate.dep_digest(ops.git, ops.repo, head, git_bytes=reader_of(crlf))
    d_lf = selfupdate.dep_digest(ops.git, ops.repo, head, git_bytes=reader_of(lf))
    assert d_crlf == hashlib.sha256(b"a = 1\r\nb = 2\r\n" + b"\0" + b"version = 1\r\n").hexdigest()
    assert d_lf == hashlib.sha256(b"a = 1\nb = 2\n" + b"\0" + b"version = 1\n").hexdigest()
    assert d_crlf != d_lf


def test_W2_real_git_committed_crlf_bytes_come_back_unchanged_through_the_test_reader(env, monkeypatch, tmp_path):
    """The fixture's own reader (real git on the temp repos) is faithful to the commit: the digest it feeds equals dep(h)."""
    from autoclip import selfupdate

    ops = fresh_ops(env, monkeypatch, tmp_path)
    head = publish_bytes(ops, {PYPROJECT: b"a = 1\r\nb = 2\r\n", LOCK: b"version = 1\r\n"})
    assert selfupdate.dep_digest(ops.git, ops.repo, head, git_bytes=ops.git_bytes) == ops.dep_of(head)


@pytest.mark.parametrize("kind", ["nonzero", "raises"])
def test_W2_a_failing_bytes_reader_gives_an_empty_digest(env, monkeypatch, tmp_path, kind):
    from autoclip import selfupdate

    ops = fresh_ops(env, monkeypatch, tmp_path)
    head = ops.world.head()
    assert selfupdate.dep_digest(ops.git, ops.repo, head, git_bytes=failing_reader(kind)) == ""


def failing_reader(kind: str):
    def read(args, cwd):
        if kind == "raises":
            raise OSError("cannot start git")
        return 128, b"", "fatal: bad object"
    return read


def test_W2_a_reader_that_fails_for_only_one_of_the_two_files_also_gives_an_empty_digest(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = fresh_ops(env, monkeypatch, tmp_path)
    head = ops.world.head()
    reader = reader_of({f"{head}:{PYPROJECT}": b"P"})  # the lock is missing: non-zero for it
    assert selfupdate.dep_digest(ops.git, ops.repo, head, git_bytes=reader) == ""


# ================================================================================================================
# the record file
# ================================================================================================================
def test_W2_write_then_read_gives_the_digest_and_head_back_and_the_file_is_deps_applied_json_in_the_home(env):
    from autoclip import selfupdate

    record_path(env).unlink(missing_ok=True)
    assert selfupdate.read_applied(env.cfg) is None
    selfupdate.write_applied(env.cfg, "ab" * 32, "cd" * 20)
    rec = selfupdate.read_applied(env.cfg)
    assert rec["digest"] == "ab" * 32 and rec["head"] == "cd" * 20
    datetime.fromisoformat(str(rec["ts"]).replace("Z", "+00:00"))
    p = record_path(env)
    assert p.name == "deps-applied.json" and p.parent.resolve() == env.cfg.home.resolve() and p.is_file()
    selfupdate.write_applied(env.cfg, "00" * 32, "11" * 20)
    assert selfupdate.read_applied(env.cfg)["digest"] == "00" * 32, "a later write replaces the record"


@pytest.mark.parametrize("junk", ["", "{not json", "[1, 2]", "\x00\x01\x02", "null"])
def test_W2_an_unreadable_record_reads_as_missing(env, junk):
    from autoclip import selfupdate

    record_path(env).write_text(junk)
    assert selfupdate.read_applied(env.cfg) is None


def test_M4_a_record_with_an_empty_digest_reads_as_missing(env):
    import json

    from autoclip import selfupdate

    record_path(env).write_text(json.dumps({"digest": "", "head": "abc", "ts": "x"}))
    assert selfupdate.read_applied(env.cfg) is None


def test_M5_a_record_write_that_fails_midway_leaves_the_old_record_in_place(env, monkeypatch):
    """Any write of the record file (write_text, write_bytes, open, a temp file) writes half of what it is given and then
    raises OSError. Whatever the code under test uses, the old record must still be what read_applied returns, byte for
    byte on disk. (The test accepts write_applied raising OSError or swallowing it: it reports which.)"""
    import builtins
    import io
    import os
    import pathlib

    from autoclip import selfupdate

    selfupdate.write_applied(env.cfg, "old-digest", "old-head")
    path = record_path(env)
    old_bytes = path.read_bytes()
    old = selfupdate.read_applied(env.cfg)
    assert old["digest"] == "old-digest"

    real_open, real_fdopen = io.open, os.fdopen
    real_write_text, real_write_bytes = pathlib.Path.write_text, pathlib.Path.write_bytes

    class Half:
        """A file object that writes the first half of every write and then fails."""

        def __init__(self, f):
            self._f = f

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._f.close()
            return False

        def write(self, data):
            self._f.write(data[: len(data) // 2])
            self._f.flush()
            raise OSError("disk full (simulated)")

        def writelines(self, lines):
            for ln in lines:
                self.write(ln)

        def __getattr__(self, name):
            return getattr(self._f, name)

    def writing(mode) -> bool:
        return isinstance(mode, str) and any(c in mode for c in "wax+")

    def hits(file) -> bool:
        return "deps-applied" in str(file)

    def fake_open(file, mode="r", *a, **k):
        f = real_open(file, mode, *a, **k)
        return Half(f) if (writing(mode) and hits(file)) else f

    def fake_fdopen(fd, mode="r", *a, **k):
        f = real_fdopen(fd, mode, *a, **k)
        return Half(f) if writing(mode) else f

    def fake_write_text(self, data, *a, **k):
        if hits(self):
            real_write_text(self, data[: len(data) // 2], *a, **k)
            raise OSError("disk full (simulated)")
        return real_write_text(self, data, *a, **k)

    def fake_write_bytes(self, data):
        if hits(self):
            real_write_bytes(self, bytes(data)[: len(data) // 2])
            raise OSError("disk full (simulated)")
        return real_write_bytes(self, data)

    monkeypatch.setattr(io, "open", fake_open)
    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(os, "fdopen", fake_fdopen)
    monkeypatch.setattr(pathlib.Path, "write_text", fake_write_text)
    monkeypatch.setattr(pathlib.Path, "write_bytes", fake_write_bytes)
    raised = None
    try:
        selfupdate.write_applied(env.cfg, "new", "h")
    except OSError as e:
        raised = e
    monkeypatch.undo()
    print(f"M5: write_applied {'raised ' + repr(raised) if raised else 'did not raise'}")
    assert path.read_bytes() == old_bytes, "the record file was replaced or damaged by a write that failed midway"
    assert selfupdate.read_applied(env.cfg) == old, "read_applied no longer returns the old record"


# ================================================================================================================
# X2: no usable record means "dependencies changed" (replaces the W2 first-run rule)
# ================================================================================================================
NO_RECORD = ["missing", "empty", "not json", "list", "no digest"]


def make_no_record(env, how: str) -> None:
    p = record_path(env)
    p.unlink(missing_ok=True)
    junk = {"empty": "", "not json": "{not json", "list": "[1, 2]",
            "no digest": '{"head": "abc", "ts": "2026-01-01T00:00:00Z"}'}
    if how != "missing":
        p.write_text(junk[how])


@pytest.mark.parametrize("how", NO_RECORD)
def test_X2_no_record_and_no_new_commits_still_syncs_once_in_process(env, monkeypatch, tmp_path, how):
    ops = fresh_ops(env, monkeypatch, tmp_path)
    make_no_record(env, how)
    head = ops.world.head()
    rec = Rec()
    results, handed = pull(env, ops, rec, windows=False)
    assert_ok_results(results, ops)
    assert ops.world.head() == head, "nothing new was pulled"
    assert rec.kinds() == ["sync", "health"] and handed is False, rec.order
    r = read_record(env)
    assert r is not None and r["digest"] == ops.dep_of() and r["head"] == head, "the healthy sync wrote the record"
    assert events(env, CREATED) == [], "the old 'dependency record created' first-run path is gone"
    assert events(env, SKIPPED) == []
    pull(env, ops, rec, windows=False)
    assert len(rec.syncs) == 1, "after the healthy sync the record exists: unchanged dependencies skip again"
    assert len(events(env, SKIPPED)) == 1


@pytest.mark.parametrize("how", NO_RECORD)
def test_X2_no_record_and_no_new_commits_hands_off_on_windows_and_pull_all_writes_nothing(env, monkeypatch, tmp_path, how):
    ops = fresh_ops(env, monkeypatch, tmp_path)
    make_no_record(env, how)
    rec = Rec()
    results, handed = pull(env, ops, rec, windows=True)
    assert_ok_results(results, ops)
    assert action(rec) == (0, 1) and handed is True, rec.order
    _t, _script, _log, digest, head = rec.handoffs[0]
    assert digest == ops.dep_of() and head == ops.world.head()
    assert read_record(env) is None, "only the script writes the record, after a healthy result"
    assert events(env, CREATED) == []
    ops.mark_applied(env)  # the script ran healthy
    pull(env, ops, rec, windows=True)
    assert len(rec.handoffs) == 1 and len(events(env, SKIPPED)) == 1


@pytest.mark.parametrize("kind", ["lock", "pyproject", "both", "src"])
@pytest.mark.parametrize("how", ["missing", "not json"])
def test_X2_no_record_with_a_dependency_change_in_the_same_pull_syncs_and_records_the_new_digest_only_after_healthy(
        env, monkeypatch, tmp_path, kind, how):
    ops = fresh_ops(env, monkeypatch, tmp_path)
    make_no_record(env, how)
    old_dep = ops.dep_of()
    ops.change(kind)
    rec = Rec()
    pull(env, ops, rec, windows=False)
    assert rec.kinds() == ["sync", "health"], f"the change in the same pull was not synced: {rec.order}"
    r = read_record(env)
    assert r is not None and r["digest"] == ops.dep_of() and r["head"] == ops.world.head()
    if kind in DEP_KINDS:
        assert r["digest"] != old_dep


@pytest.mark.parametrize("how", ["missing", "not json"])
def test_X2_no_record_with_a_dependency_change_in_the_same_pull_hands_off_on_windows(env, monkeypatch, tmp_path, how):
    ops = fresh_ops(env, monkeypatch, tmp_path)
    make_no_record(env, how)
    ops.change("lock")
    rec = Rec()
    pull(env, ops, rec, windows=True)
    assert action(rec) == (0, 1), rec.order
    assert rec.handoffs[0][3] == ops.dep_of(), "the hand-off carries the digest of the NEW head, not the old one"
    assert read_record(env) is None


@pytest.mark.parametrize("outcome", ["fail", "unhealthy"])
def test_X2_a_failed_or_unhealthy_first_sync_leaves_no_record_and_the_next_pull_tries_again(env, monkeypatch, tmp_path, outcome):
    ops = fresh_ops(env, monkeypatch, tmp_path)
    ops.change("lock")
    bad = (Rec(sync_rc=2, sync_err="error: failed to remove file\n") if outcome == "fail"
           else Rec(health_result=(False, "error: sick\n")))
    pull(env, ops, bad, windows=False)
    assert len(bad.syncs) == 1
    assert read_record(env) is None, "a failed or unhealthy first sync must not create the record"
    pull(env, ops, bad, windows=False)
    assert len(bad.syncs) == 2, "no record: the next pull syncs again"
    good = Rec()
    pull(env, ops, good, windows=False)
    assert len(good.syncs) == 1
    assert read_record(env)["digest"] == ops.dep_of()
    pull(env, ops, good, windows=False)
    assert len(good.syncs) == 1, "now the record exists and the dependencies are unchanged"


def test_X2_on_windows_every_pull_hands_off_again_until_the_script_has_written_the_record(env, monkeypatch, tmp_path):
    ops = fresh_ops(env, monkeypatch, tmp_path)
    rec = Rec()
    for n in (1, 2, 3):
        pull(env, ops, rec, windows=True)
        assert len(rec.handoffs) == n, "a failed first hand-off leaves no record, so the next pull tries again"
    ops.mark_applied(env)
    pull(env, ops, rec, windows=True)
    assert len(rec.handoffs) == 3


# ================================================================================================================
# the decision is a function of (record, dep(H)) only
# ================================================================================================================
@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("kind", DEP_KINDS + ["newline"])
def test_W2_a_changed_lock_is_applied_whether_this_call_or_another_process_did_the_pull_windows(env, monkeypatch, tmp_path, kind, external):
    """F2: 22 of 29 live updates were pulled by the remote tick. The head does not move in this call, the record differs."""
    ops = baselined_ops(env, monkeypatch, tmp_path)
    ops.change(kind)
    head_before = ops.world.head()
    if external:
        clone_pulls_by_itself(ops)
    rec = Rec()
    results, handed = pull(env, ops, rec, windows=True)
    assert_ok_results(results, ops)
    assert ops.world.head() != head_before
    assert action(rec) == (0, 1), f"{kind} external={external}: {rec.order}"
    assert handed is True
    _t, _script, _log, digest, head = rec.handoffs[0]
    assert digest == ops.dep_of() and head == ops.world.head()


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("kind", DEP_KINDS + ["newline"])
def test_W2_a_changed_lock_is_applied_whether_this_call_or_another_process_did_the_pull_other_systems(env, monkeypatch, tmp_path, kind, external):
    ops = baselined_ops(env, monkeypatch, tmp_path)
    ops.change(kind)
    if external:
        clone_pulls_by_itself(ops)
    rec = Rec()
    pull(env, ops, rec, windows=False)
    assert action(rec) == (1, 0), f"{kind} external={external}: {rec.order}"
    assert rec.kinds() == ["sync", "health"]


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("kind", ["src", "root_lock", "bounce", "none"])
def test_W2_another_process_pulling_a_change_that_leaves_the_dependency_bytes_alone_does_nothing(env, monkeypatch, tmp_path, windows, kind):
    ops = baselined_ops(env, monkeypatch, tmp_path)
    ops.change(kind)
    clone_pulls_by_itself(ops)
    rec = Rec()
    pull(env, ops, rec, windows=windows)
    assert action(rec) == (0, 0)
    assert len(events(env, SKIPPED)) == 1


def test_W2_the_skip_event_is_info_once_per_call_and_never_tells_the_owner(env, monkeypatch, tmp_path):
    ops = baselined_ops(env, monkeypatch, tmp_path)
    rec = Rec()
    for n in (1, 2, 3):
        pull(env, ops, rec, windows=False)
        ev = events(env, SKIPPED)
        assert len(ev) == n
        assert str(ev[-1].get("level", "")).lower() == "info" and not ev[-1].get("notify_owner")
    assert notices(env, SKIPPED) == 0


def test_W2_work_tree_line_endings_do_not_matter_because_the_bytes_come_from_git(env, monkeypatch, tmp_path):
    """F9: Git on Windows writes CRLF into the work tree. The files on disk change, the commit does not."""
    ops = baselined_ops(env, monkeypatch, tmp_path)
    for rel in (PYPROJECT, LOCK):
        p = ops.repo / rel
        p.write_bytes(p.read_bytes().replace(b"\n", b"\r\n"))
    ops.change("src")  # an unrelated upstream commit, so the pull still goes through with the dirty tree
    for windows in (False, True):
        rec = Rec()
        pull(env, ops, rec, windows=windows)
        assert action(rec) == (0, 0), f"windows={windows}: CRLF on disk made the dependencies look changed"
    assert len(events(env, SKIPPED)) == 2


def test_X2_a_crlf_work_tree_does_not_change_the_digest_the_first_sync_records(env, monkeypatch, tmp_path):
    ops = fresh_ops(env, monkeypatch, tmp_path)
    for rel in (PYPROJECT, LOCK):
        p = ops.repo / rel
        p.write_bytes(p.read_bytes().replace(b"\n", b"\r\n"))
    rec = Rec()
    pull(env, ops, rec, windows=False)
    assert len(rec.syncs) == 1
    assert read_record(env)["digest"] == ops.dep_of()


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("kind", ["nonzero", "raises"])
def test_W2_when_the_bytes_cannot_be_read_the_dependencies_count_as_changed(env, monkeypatch, tmp_path, windows, kind):
    from autoclip import selfupdate

    ops = baselined_ops(env, monkeypatch, tmp_path)
    rec = Rec()
    results = selfupdate.pull_all(env.cfg, git=ops.git, git_bytes=failing_reader(kind), run_cmd=rec.run,
                                  is_windows=windows, handoff=rec.handoff, health=rec.health)
    assert [ok for _p, ok, _t in results] == [True], "never a failed pull because of this"
    assert action(rec) == ((0, 1) if windows else (1, 0)), rec.order


def test_W2_a_readable_unchanged_dependency_is_still_skipped_when_the_reader_is_injected(env, monkeypatch, tmp_path):
    """Control for the two tests above: the injected reader is used, and good bytes mean no sync."""
    from autoclip import selfupdate

    ops = baselined_ops(env, monkeypatch, tmp_path)
    rec = Rec()
    selfupdate.pull_all(env.cfg, git=ops.git, git_bytes=ops.git_bytes, run_cmd=rec.run, is_windows=False,
                        handoff=rec.handoff, health=rec.health)
    assert action(rec) == (0, 0)


# ================================================================================================================
# when the record is written
# ================================================================================================================
def test_W2_a_healthy_in_process_sync_writes_the_record_for_dep_of_the_head(env, monkeypatch, tmp_path):
    ops = baselined_ops(env, monkeypatch, tmp_path)
    old = read_record(env)
    ops.change("lock")
    pull(env, ops, Rec(), windows=False)
    r = read_record(env)
    assert r["digest"] == ops.dep_of() != old["digest"]
    assert r["head"] == ops.world.head()
    datetime.fromisoformat(str(r["ts"]).replace("Z", "+00:00"))


@pytest.mark.parametrize("how", ["rc", "raises"])
def test_W2_a_failed_sync_leaves_the_record_and_the_next_check_tries_again(env, monkeypatch, tmp_path, how):
    from autoclip import selfupdate

    ops = baselined_ops(env, monkeypatch, tmp_path)
    before = read_record(env)
    ops.change("lock")
    calls: list = []

    def failing(*a, **k):
        calls.append(a)
        if how == "raises":
            raise RuntimeError("uv is not installed")
        return type("CP", (), dict(returncode=2, stdout="", stderr="error: failed to remove file\n"))()

    for _ in range(2):  # two pulls at the same head, no new commit: the check "tries again"
        selfupdate.pull_all(env.cfg, git=ops.git, git_bytes=ops.git_bytes, run_cmd=failing, is_windows=False, health=lambda: (True, ""))
    assert len(calls) == 2, "a failed sync does not count as applied: the second pull syncs again"
    assert read_record(env) == before, "the record is untouched by a failed sync"
    assert notices(env, SYNC_FAILED) == 1, "notices stay once per ops head"
    rec = Rec()
    pull(env, ops, rec, windows=False)
    assert len(rec.syncs) == 1
    assert read_record(env)["digest"] == ops.dep_of()
    pull(env, ops, rec, windows=False)
    assert len(rec.syncs) == 1, "healthy now: a repeat does nothing"


def test_W2_an_unhealthy_sync_leaves_the_record_and_the_next_check_tries_again(env, monkeypatch, tmp_path):
    ops = baselined_ops(env, monkeypatch, tmp_path)
    before = read_record(env)
    ops.change("pyproject")
    sick = Rec(health_result=(False, "error: No module named autoclip\n"))
    pull(env, ops, sick, windows=False)
    pull(env, ops, sick, windows=False)
    assert len(sick.syncs) == 2 and sick.healths == 2
    assert read_record(env) == before
    assert notices(env, BROKEN) == 1
    well = Rec()
    pull(env, ops, well, windows=False)
    assert len(well.syncs) == 1 and read_record(env)["digest"] == ops.dep_of()


def test_W2_a_windows_hand_off_does_not_touch_the_record(env, monkeypatch, tmp_path):
    ops = baselined_ops(env, monkeypatch, tmp_path)
    before = read_record(env)
    ops.change("lock")
    pull(env, ops, Rec(), windows=True)
    assert read_record(env) == before, "only the script writes it, after a healthy result"


def test_W2_after_a_failed_start_the_in_process_fallback_writes_the_record_when_healthy(env, monkeypatch, tmp_path):
    ops = baselined_ops(env, monkeypatch, tmp_path)
    ops.change("lock")
    rec = Rec(handoff_exc=OSError("[WinError 2]"))
    pull(env, ops, rec, windows=True)
    assert rec.kinds() == ["handoff", "sync", "health"]
    assert read_record(env)["digest"] == ops.dep_of()
    assert notices(env, HANDOFF_FAILED) == 1


def test_W2_the_script_writing_the_record_ends_the_hand_offs(env, monkeypatch, tmp_path):
    ops = baselined_ops(env, monkeypatch, tmp_path)
    ops.change("lock")
    rec = Rec()
    pull(env, ops, rec, windows=True)
    assert len(rec.handoffs) == 1
    ops.mark_applied(env)  # what sync-restart.ps1 does after a healthy result
    pull(env, ops, rec, windows=True)
    assert len(rec.handoffs) == 1 and rec.syncs == []
    assert len(events(env, SKIPPED)) == 1


def test_W2_a_new_dependency_change_after_a_healthy_record_syncs_exactly_once_more(env, monkeypatch, tmp_path):
    ops = baselined_ops(env, monkeypatch, tmp_path)
    rec = Rec()
    for kind in ("lock", "src", "pyproject", "root_lock", "both"):
        before = len(rec.syncs)
        ops.change(kind)
        pull(env, ops, rec, windows=False)
        assert len(rec.syncs) - before == (1 if kind in DEP_KINDS else 0), kind


# ================================================================================================================
# W2 property: the action is a function of (R, d); a healthy sync is not repeated
# ================================================================================================================
_STEP = st.fixed_dictionaries(dict(
    change=st.sampled_from(DEP_KINDS + NON_DEP_KINDS + ["newline"]),
    external=st.booleans(),
    windows=st.booleans(),
    outcome=st.sampled_from(["ok", "ok", "unhealthy", "fail"]),
    script_healthy=st.booleans(),
))
_RUN = itertools.count(1)


@settings(max_examples=12, **_SETTINGS)
@given(first_run=st.booleans(), steps=st.lists(_STEP, min_size=1, max_size=5))
def test_W2_X2_property_the_action_depends_on_the_record_and_dep_of_the_head_only(
        make_env, monkeypatch, tmp_path_factory, first_run, steps):
    """R = applied digest (None if none), d = dep(H), m = the unhealthy marker is present (X1b, X4):
         R = None            => same as R != d (X2: no record means changed; nothing is ever recorded unsynced)
         R = d and not m     => syncs = 0, hand-offs = 0, R' = R, m' = m (False: a skip never writes the marker)
         R = d and m         => same as R != d (X4: a present marker means changed)
         changed, windows     => syncs = 0, hand-offs = 1, R' = R (the script may write d afterwards and remove the marker,
                                 or end unhealthy and leave it: simulated after pull_all)
         changed, not windows => syncs = 1, hand-offs = 0, `--reinstall` in the sync iff m before, R' = d and m' = False iff
                                 the sync is ok and healthy, else R' = R and m' = True
       and the observed action is the same for every history that reaches the same (state, windows)."""
    env = make_env()
    ops = Ops(tmp_path_factory.mktemp(f"w2p{next(_RUN)}"), monkeypatch)
    record_path(env).unlink(missing_ok=True)
    from autoclip import selfupdate

    selfupdate.clear_unhealthy(env.cfg)
    R, m = None, False
    if not first_run:
        ops.mark_applied(env)
        R = ops.dep_of()
    seen: dict[tuple, tuple] = {}
    for i, step in enumerate(steps):
        where = f"step {i} {step} first_run={first_run} m={m}"
        ops.change(step["change"])
        if step["external"]:
            clone_pulls_by_itself(ops)
        windows = step["windows"]
        rec = Rec(sync_rc=2 if step["outcome"] == "fail" else 0,
                  sync_err="error: failed to remove file\n" if step["outcome"] == "fail" else "",
                  health_result=(step["outcome"] != "unhealthy", "" if step["outcome"] != "unhealthy" else "error: sick\n"))
        _res, handed = pull(env, ops, rec, windows=windows)
        d = ops.dep_of()
        m_before = m
        if R == d and not m:
            state, want, new_R = "same", (0, 0), R
        else:
            state = "none" if R is None else ("differs" if R != d else "marked")
            if windows:
                want, new_R = (0, 1), R
            else:
                want = (1, 0)
                new_R = d if step["outcome"] == "ok" else R
                m = step["outcome"] != "ok"
        got = action(rec)
        assert got == want, f"{where}: state {state}, got {got}, want {want}; {rec.order}"
        assert handed is (want == (0, 1)), where
        stored = read_record(env)
        assert (stored["digest"] if stored else None) == new_R, f"{where}: record {stored}, want {new_R}"
        if new_R != R:
            assert stored["head"] == ops.world.head(), f"{where}: the record names the head it was written for"
        if state == "same":
            assert selfupdate.was_unhealthy(env.cfg) is False, f"{where}: a skip wrote the marker"
        elif not windows:
            assert ("--reinstall" in rec.syncs[0]) is m_before, f"{where}: reinstall iff the marker existed before; {rec.syncs}"
            assert selfupdate.was_unhealthy(env.cfg) is m, f"{where}: marker after is {not m}, model {m}"
        key = (state, windows)
        assert seen.setdefault(key, got) == got, f"{where}: same (R, d, m) relation, different action"
        R = new_R
        if state != "same" and windows:
            if step["script_healthy"]:
                ops.mark_applied(env)  # the hand-off script ran and ended healthy: record written, then marker removed
                selfupdate.clear_unhealthy(env.cfg)
                R, m = d, False
            else:
                selfupdate.mark_unhealthy(env.cfg, "sync in progress", d)  # it ended unhealthy (or died): the marker stays
                m = True
        if state != "same" and not windows and step["outcome"] == "ok":
            again = Rec()
            pull(env, ops, again, windows=windows)
            assert action(again) == (0, 0), f"{where}: after a healthy sync a repeat must do nothing"
