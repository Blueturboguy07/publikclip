"""The unhealthy marker (rules X1 and X1b of round 4). Written from the amendment text only, never from the implementation.

The rule: <AUTOCLIP_HOME>/sync-restart.unhealthy exists from just BEFORE the first sync of every attempt until a healthy
verdict. Order on the in-process path (and, in the script, on the hand-off path):
    (1) remember whether the marker already existed (was_unhealthy),
    (2) write or refresh it (reason "sync in progress", the digest, the time),
    (3) run the sync, with --reinstall exactly when step 1 said the marker existed,
    (4) healthy verdict: write the applied record, then delete the marker; any other outcome: update the reason, leave it.
A run that dies between 2 and 4 (power loss, kill, KeyboardInterrupt, SystemExit) leaves the marker behind by itself, so the
next attempt reinstalls. A dependency-unchanged skip (no sync at all) never writes the marker.

Public names (autoclip.selfupdate): unhealthy_marker_path(cfg) -> Path; mark_unhealthy(cfg, reason, digest="") -> None
(never raises); clear_unhealthy(cfg) -> None (never raises); was_unhealthy(cfg) -> bool (True when the file exists,
readable or not). The sync the in-process path runs is observable through the run_cmd seam of pull_all: its argv contains
"--reinstall" exactly when was_unhealthy(cfg) is True at the time of the sync.

Model for the property: marker_after = not healthy for every attempt that ran a sync; reinstall_at_attempt_n = marker_before_n.
Real git repositories in tmp_path (see test_sync_handoff.Ops). Hypothesis runs are derandomized.
"""
from __future__ import annotations

import itertools
import os
import re
import shutil
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from test_sync_handoff import DEP_KINDS, Ops, Rec, events, pull

_SETTINGS = dict(derandomize=True, deadline=None, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
MARKER_NAME = "sync-restart.unhealthy"
IN_PROGRESS = "sync in progress"
# chmod based "unreadable" and "read-only" tricks only mean something for a non-root POSIX user (Windows has no os.geteuid and
# its chmod does not remove read rights)
POSIX_USER = hasattr(os, "geteuid") and os.geteuid() != 0
NEEDS_POSIX_USER = pytest.mark.skipif(not POSIX_USER, reason="needs a non-root POSIX user: chmod cannot make a file unreadable or a folder read-only here")
SKIPPED = "uv sync skipped, dependencies unchanged"


@pytest.fixture
def env(make_env):
    return make_env()


# ----------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------
def mpath(env) -> Path:
    from autoclip import selfupdate

    return Path(selfupdate.unhealthy_marker_path(env.cfg))


def marker_text(env) -> str | None:
    p = mpath(env)
    try:
        return p.read_text(errors="replace") if p.is_file() else None
    except OSError:
        return "<unreadable>"


def was(env) -> bool:
    from autoclip import selfupdate

    return bool(selfupdate.was_unhealthy(env.cfg))


class MRec(Rec):
    """Rec that looks at the marker from INSIDE the sync call, and can make the sync raise (a process that dies mid-sync)."""

    def __init__(self, env, *, raises=None, **kw) -> None:
        super().__init__(**kw)
        self.env = env
        self.raises = raises
        self.seen: list[dict] = []

    def run(self, *a, **k):
        argv = a[0] if a else k.get("args", k.get("cmd", []))
        argv = [str(x) for x in ([argv] if isinstance(argv, (str, Path)) else argv)]
        if "sync" in argv:
            self.seen.append(dict(marker=was(self.env), reinstall="--reinstall" in argv, text=marker_text(self.env), argv=argv))
            if self.raises is not None:
                self.order.append(("run", argv))
                raise self.raises()
        return super().run(*a, **k)


def baselined(env, monkeypatch, tmp_path) -> Ops:
    return Ops(tmp_path, monkeypatch, env=env)


def record(env):
    from autoclip import selfupdate

    return selfupdate.read_applied(env.cfg)


def attempt(env, ops, rec, *, windows=False):
    """pull_all once; a KeyboardInterrupt or SystemExit raised by the fake sync escapes, as a dying process would."""
    try:
        return pull(env, ops, rec, windows=windows)
    except (KeyboardInterrupt, SystemExit):
        return None


# ================================================================================================================
# the four public functions
# ================================================================================================================
def test_X1_the_marker_lives_in_the_autoclip_home_under_its_fixed_name(env):
    p = mpath(env)
    assert p.name == MARKER_NAME and p.parent.resolve() == env.cfg.home.resolve()


def test_X1_mark_then_was_then_clear(env):
    from autoclip import selfupdate

    assert was(env) is False and not mpath(env).exists()
    selfupdate.mark_unhealthy(env.cfg, "sync in progress", "ab" * 32)
    assert was(env) is True and mpath(env).is_file()
    selfupdate.clear_unhealthy(env.cfg)
    assert was(env) is False and not mpath(env).exists()


def test_X1_the_marker_text_carries_the_time_the_digest_and_the_reason(env):
    from autoclip import selfupdate

    selfupdate.mark_unhealthy(env.cfg, "the reason text", "cd" * 32)
    t = marker_text(env)
    assert "the reason text" in t and ("cd" * 32) in t
    assert re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", t), f"no ISO time in the marker: {t!r}"


def test_M2_the_marker_is_exactly_three_lines_time_digest_reason(env):
    from datetime import datetime

    from autoclip import selfupdate

    selfupdate.mark_unhealthy(env.cfg, "the reason", "cd" * 32)
    lines = marker_text(env).splitlines()
    assert len(lines) == 3, lines
    datetime.fromisoformat(lines[0].strip().replace("Z", "+00:00"))
    assert lines[1] == "cd" * 32
    assert lines[2] == "the reason"


def test_M3_a_reason_with_a_line_break_keeps_the_marker_at_three_lines_with_only_the_first_line_of_the_reason(env):
    from autoclip import selfupdate

    selfupdate.mark_unhealthy(env.cfg, "line one\nline two", "d")
    t = marker_text(env)
    lines = t.splitlines()
    assert len(lines) == 3, lines
    assert lines[1] == "d" and lines[2] == "line one"
    assert "line two" not in t


def test_X1_the_digest_is_optional_and_a_second_mark_refreshes_the_reason(env):
    from autoclip import selfupdate

    selfupdate.mark_unhealthy(env.cfg, "first reason")
    assert was(env) and "first reason" in marker_text(env)
    selfupdate.mark_unhealthy(env.cfg, "second reason", "ef" * 32)
    t = marker_text(env)
    assert "second reason" in t and "first reason" not in t and ("ef" * 32) in t


def test_X1_clear_when_there_is_no_marker_does_not_raise(env):
    from autoclip import selfupdate

    selfupdate.clear_unhealthy(env.cfg)
    selfupdate.clear_unhealthy(env.cfg)
    assert was(env) is False


@NEEDS_POSIX_USER
def test_X1_a_marker_that_cannot_be_read_still_counts_as_present(env):
    from autoclip import selfupdate

    selfupdate.mark_unhealthy(env.cfg, "x")
    mpath(env).chmod(0)
    try:
        assert selfupdate.was_unhealthy(env.cfg) is True
    finally:
        mpath(env).chmod(0o600)


def test_X1_a_marker_that_is_a_directory_counts_as_present_and_nothing_raises(env):
    from autoclip import selfupdate

    mpath(env).mkdir()
    assert selfupdate.was_unhealthy(env.cfg) is True
    selfupdate.mark_unhealthy(env.cfg, "cannot write over a directory", "ab")
    selfupdate.clear_unhealthy(env.cfg)  # may or may not remove it, must not raise


@NEEDS_POSIX_USER
def test_X1_marking_in_a_read_only_home_does_not_raise(env):
    from autoclip import selfupdate

    env.cfg.home.chmod(0o500)
    try:
        selfupdate.mark_unhealthy(env.cfg, "x", "y")
        selfupdate.clear_unhealthy(env.cfg)
        assert selfupdate.was_unhealthy(env.cfg) is False
    finally:
        env.cfg.home.chmod(0o700)


def test_X1_with_a_home_that_is_not_a_folder_nothing_raises(env, tmp_path):
    """The home path points at a file that was never a home folder (nothing is deleted or moved: a folder that holds an open
    database file cannot be removed on Windows)."""
    import copy

    from autoclip import selfupdate

    not_a_folder = tmp_path / "never-a-home-folder"
    not_a_folder.write_text("this is a file, not a folder")
    cfg = copy.copy(env.cfg)
    object.__setattr__(cfg, "home", not_a_folder)
    assert Path(cfg.home) == not_a_folder
    selfupdate.mark_unhealthy(cfg, "x", "y")
    selfupdate.clear_unhealthy(cfg)
    assert selfupdate.was_unhealthy(cfg) is False
    assert not_a_folder.read_text() == "this is a file, not a folder"


@settings(max_examples=40, **_SETTINGS)
@given(reason=st.text(max_size=400), digest=st.text(max_size=100))
def test_X1_property_any_reason_and_digest_text_is_accepted_and_the_marker_then_exists(make_env, reason, digest):
    from autoclip import selfupdate

    env = make_env()
    selfupdate.clear_unhealthy(env.cfg)
    selfupdate.mark_unhealthy(env.cfg, reason, digest)
    assert selfupdate.was_unhealthy(env.cfg) is True
    selfupdate.clear_unhealthy(env.cfg)
    assert selfupdate.was_unhealthy(env.cfg) is False


# ================================================================================================================
# the in-process sync: marker before, --reinstall exactly when it existed before, cleared only when healthy
# ================================================================================================================
def test_X1b_the_marker_exists_while_the_sync_runs_and_the_first_sync_is_a_plain_one(env, monkeypatch, tmp_path):
    ops = baselined(env, monkeypatch, tmp_path)
    ops.change("lock")
    rec = MRec(env)
    pull(env, ops, rec, windows=False)
    assert len(rec.seen) == 1
    s = rec.seen[0]
    assert s["marker"] is True, "the marker must be written BEFORE the sync starts"
    assert s["reinstall"] is False, "no marker before the attempt: a plain sync"
    assert IN_PROGRESS in s["text"] and ops.dep_of() in s["text"], f"in-progress marker text: {s['text']!r}"


def test_X1b_a_healthy_sync_writes_the_record_and_then_removes_the_marker(env, monkeypatch, tmp_path):
    ops = baselined(env, monkeypatch, tmp_path)
    ops.change("lock")
    pull(env, ops, MRec(env), windows=False)
    assert was(env) is False
    assert record(env)["digest"] == ops.dep_of()


def test_X1_a_marker_from_an_earlier_attempt_makes_the_sync_a_reinstall_and_a_healthy_result_clears_it(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = baselined(env, monkeypatch, tmp_path)
    selfupdate.mark_unhealthy(env.cfg, "left by a failed run", "00" * 32)
    ops.change("lock")
    rec = MRec(env)
    pull(env, ops, rec, windows=False)
    assert rec.seen[0]["reinstall"] is True and rec.seen[0]["marker"] is True
    assert any(a == "sync" for a in rec.seen[0]["argv"])
    assert was(env) is False and record(env)["digest"] == ops.dep_of()


@pytest.mark.parametrize("outcome", ["fail", "unhealthy"])
def test_X1_a_failed_or_unhealthy_sync_leaves_the_marker_with_an_updated_reason_and_no_record(env, monkeypatch, tmp_path, outcome):
    ops = baselined(env, monkeypatch, tmp_path)
    before = record(env)
    ops.change("lock")
    rec = (MRec(env, sync_rc=2, sync_err="error: failed to remove file\n") if outcome == "fail"
           else MRec(env, health_result=(False, "error: package is broken\n")))
    pull(env, ops, rec, windows=False)
    assert was(env) is True, "the marker stays after a failed or unhealthy sync"
    assert record(env) == before, "no record for an unhealthy environment"
    t = marker_text(env)
    assert IN_PROGRESS not in t, f"the reason was not updated after the outcome: {t!r}"
    assert ops.dep_of() in t


@pytest.mark.parametrize("first", ["fail", "unhealthy"])
def test_X1_two_runs_a_failed_sync_then_a_good_one_the_second_must_be_a_reinstall(env, monkeypatch, tmp_path, first):
    ops = baselined(env, monkeypatch, tmp_path)
    ops.change("lock")
    bad = (MRec(env, sync_rc=2, sync_err="error: failed to remove file\n") if first == "fail"
           else MRec(env, health_result=(False, "error: sick\n")))
    pull(env, ops, bad, windows=False)
    assert bad.seen[0]["reinstall"] is False
    good = MRec(env)
    pull(env, ops, good, windows=False)
    assert len(good.seen) == 1, "the dependencies still differ from the record: the next pull syncs again"
    assert good.seen[0]["reinstall"] is True, "after a failed attempt the next sync must be --reinstall"
    assert was(env) is False and record(env)["digest"] == ops.dep_of()
    after = MRec(env)
    ops.change("lock")
    pull(env, ops, after, windows=False)
    assert after.seen[0]["reinstall"] is False, "the healthy verdict cleared the marker: back to a plain sync"


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit])
def test_X1b_a_sync_that_dies_with_an_escaping_exception_leaves_the_marker_and_the_next_attempt_reinstalls(env, monkeypatch, tmp_path, exc):
    ops = baselined(env, monkeypatch, tmp_path)
    before = record(env)
    ops.change("lock")
    dying = MRec(env, raises=exc)
    with pytest.raises(exc):
        pull(env, ops, dying, windows=False)
    assert dying.seen[0]["marker"] is True
    assert was(env) is True, "the marker must already be there when the process dies mid-sync"
    assert record(env) == before
    nxt = MRec(env)
    pull(env, ops, nxt, windows=False)
    assert nxt.seen[0]["reinstall"] is True
    assert was(env) is False and record(env)["digest"] == ops.dep_of()


def test_X1b_a_sync_that_raises_an_ordinary_error_also_leaves_the_marker_and_the_next_attempt_reinstalls(env, monkeypatch, tmp_path):
    ops = baselined(env, monkeypatch, tmp_path)
    ops.change("lock")
    try:
        pull(env, ops, MRec(env, raises=lambda: OSError("[WinError 5] access denied")), windows=False)
    except Exception:
        pass  # pull_all may swallow it into a failed result or let it escape: either way
    assert was(env) is True
    nxt = MRec(env)
    pull(env, ops, nxt, windows=False)
    assert nxt.seen[0]["reinstall"] is True and was(env) is False


@pytest.mark.parametrize("windows", [False, True])
def test_X1b_a_dependency_unchanged_skip_never_writes_the_marker(env, monkeypatch, tmp_path, windows):
    ops = baselined(env, monkeypatch, tmp_path)
    rec = MRec(env)
    for _ in range(3):
        pull(env, ops, rec, windows=windows)
        assert not mpath(env).exists(), "a skip must not write the marker"
    assert rec.seen == [] and rec.handoffs == []
    assert len(events(env, SKIPPED)) == 3


@pytest.mark.parametrize("kind", ["src", "root_lock", "none"])
def test_X1b_a_pull_that_changes_no_dependency_bytes_never_writes_the_marker(env, monkeypatch, tmp_path, kind):
    ops = baselined(env, monkeypatch, tmp_path)
    ops.change(kind)
    pull(env, ops, MRec(env), windows=False)
    assert not mpath(env).exists()


def test_X1b_when_the_hand_off_cannot_start_the_in_process_fallback_follows_the_same_order(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = baselined(env, monkeypatch, tmp_path)
    selfupdate.mark_unhealthy(env.cfg, "left earlier", "00" * 32)
    ops.change("lock")
    rec = MRec(env, handoff_exc=OSError("[WinError 2]"))
    pull(env, ops, rec, windows=True)
    assert len(rec.seen) == 1
    assert rec.seen[0]["marker"] is True and rec.seen[0]["reinstall"] is True
    assert was(env) is False and record(env)["digest"] == ops.dep_of()


def test_X2_X1_a_first_sync_with_no_record_and_no_marker_is_plain_and_leaves_no_marker_when_healthy(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    selfupdate.clear_unhealthy(env.cfg)
    ops = Ops(tmp_path, monkeypatch)  # no record
    rec = MRec(env)
    pull(env, ops, rec, windows=False)
    assert rec.seen[0]["reinstall"] is False and rec.seen[0]["marker"] is True
    assert was(env) is False and record(env)["digest"] == ops.dep_of()


# ================================================================================================================
# X4: a present marker means "changed", whatever the record and dep(head) say
# ================================================================================================================
def marked_and_matching(env, monkeypatch, tmp_path, *, change="none"):
    """Applied record matches dep(head), and the marker is present (an earlier attempt did not end healthy)."""
    from autoclip import selfupdate

    ops = baselined(env, monkeypatch, tmp_path)
    if change != "none":
        ops.change(change)
        ops.mark_applied(env)  # the record matches the NEW head too: nothing differs except the marker
    selfupdate.mark_unhealthy(env.cfg, "left by an earlier attempt that did not end healthy", ops.dep_of())
    before = record(env)
    assert before["digest"] == ops.dep_of()
    return ops, before


@pytest.mark.parametrize("change", ["none", "src"])
def test_X4a_a_marker_with_a_matching_record_runs_one_sync_and_it_is_a_reinstall(env, monkeypatch, tmp_path, change):
    ops, before = marked_and_matching(env, monkeypatch, tmp_path, change=change)
    rec = MRec(env)
    results, handed = pull(env, ops, rec, windows=False)
    assert [ok for _p, ok, _t in results] == [True]
    assert len(rec.seen) == 1, f"a present marker means changed: expected one sync, got {rec.order}"
    assert rec.seen[0]["reinstall"] is True and rec.seen[0]["marker"] is True
    assert rec.kinds() == ["sync", "health"] and handed is False
    assert events(env, SKIPPED) == [], "it must not log a skip"
    assert was(env) is False, "a healthy verdict removes the marker"
    after = record(env)
    assert after is not None and after["digest"] == ops.dep_of() == before["digest"], "the record is still right"
    assert after["head"] == ops.world.head()


@pytest.mark.parametrize("outcome", ["fail", "unhealthy"])
def test_X4a_a_failed_or_unhealthy_sync_after_a_marker_with_a_matching_record_leaves_the_marker(env, monkeypatch, tmp_path, outcome):
    ops, before = marked_and_matching(env, monkeypatch, tmp_path)
    rec = (MRec(env, sync_rc=2, sync_err="error: failed to remove file\n") if outcome == "fail"
           else MRec(env, health_result=(False, "error: sick\n")))
    pull(env, ops, rec, windows=False)
    assert len(rec.seen) == 1 and rec.seen[0]["reinstall"] is True
    assert was(env) is True, "anything but a healthy verdict leaves the marker"
    nxt = MRec(env)
    pull(env, ops, nxt, windows=False)
    assert len(nxt.seen) == 1 and nxt.seen[0]["reinstall"] is True, "still marked: the next pull reinstalls again"
    assert was(env) is False and record(env)["digest"] == ops.dep_of()
    again = MRec(env)
    pull(env, ops, again, windows=False)
    assert again.seen == [] and not mpath(env).exists(), "healthy and unmarked again: back to the plain skip"


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit])
def test_X4a_a_sync_that_dies_after_a_marker_with_a_matching_record_leaves_the_marker(env, monkeypatch, tmp_path, exc):
    ops, _before = marked_and_matching(env, monkeypatch, tmp_path)
    with pytest.raises(exc):
        pull(env, ops, MRec(env, raises=exc), windows=False)
    assert was(env) is True
    nxt = MRec(env)
    pull(env, ops, nxt, windows=False)
    assert nxt.seen[0]["reinstall"] is True and was(env) is False


@NEEDS_POSIX_USER
def test_X4a_a_marker_that_cannot_be_read_counts_as_changed_too(env, monkeypatch, tmp_path):
    ops, _before = marked_and_matching(env, monkeypatch, tmp_path)
    mpath(env).chmod(0)
    rec = MRec(env)
    try:
        pull(env, ops, rec, windows=False)
    finally:
        if mpath(env).exists():
            mpath(env).chmod(0o600)
    assert len(rec.seen) == 1 and rec.seen[0]["reinstall"] is True


@pytest.mark.parametrize("change", ["none", "src"])
def test_X4b_on_windows_a_marker_with_a_matching_record_hands_off_instead_of_skipping(env, monkeypatch, tmp_path, change):
    ops, before = marked_and_matching(env, monkeypatch, tmp_path, change=change)
    rec = MRec(env)
    results, handed = pull(env, ops, rec, windows=True)
    assert [ok for _p, ok, _t in results] == [True]
    assert (len(rec.syncs), len(rec.handoffs)) == (0, 1), f"expected one hand-off and no in-process sync: {rec.order}"
    assert handed is True
    _t, _script, _log, digest, head = rec.handoffs[0]
    assert digest == ops.dep_of() and head == ops.world.head()
    assert events(env, SKIPPED) == []
    assert record(env) == before, "pull_all itself writes no record: only the script does, after a healthy verdict"


def test_X4b_the_hand_off_repeats_until_the_script_has_removed_the_marker(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops, _before = marked_and_matching(env, monkeypatch, tmp_path)
    rec = MRec(env)
    for n in (1, 2):
        pull(env, ops, rec, windows=True)
        assert len(rec.handoffs) == n, "the marker is still there, so every pull hands off again"
    ops.mark_applied(env)  # the script finished healthy: record written, then the marker removed
    selfupdate.clear_unhealthy(env.cfg)
    pull(env, ops, rec, windows=True)
    assert len(rec.handoffs) == 2 and len(events(env, SKIPPED)) == 1


def test_X4b_when_the_hand_off_cannot_start_a_marker_with_a_matching_record_is_synced_in_process_with_a_reinstall(env, monkeypatch, tmp_path):
    ops, _before = marked_and_matching(env, monkeypatch, tmp_path)
    rec = MRec(env, handoff_exc=OSError("[WinError 2]"))
    pull(env, ops, rec, windows=True)
    assert len(rec.seen) == 1 and rec.seen[0]["reinstall"] is True
    assert was(env) is False and record(env)["digest"] == ops.dep_of()


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("change", ["none", "src", "root_lock"])
def test_X4c_no_marker_a_matching_record_and_an_unchanged_digest_is_still_the_plain_skip(env, monkeypatch, tmp_path, windows, change):
    ops = baselined(env, monkeypatch, tmp_path)
    ops.change(change)
    before = record(env)
    rec = MRec(env)
    results, handed = pull(env, ops, rec, windows=windows)
    assert [ok for _p, ok, _t in results] == [True]
    assert (len(rec.syncs), len(rec.handoffs), rec.healths) == (0, 0, 0) and handed is False
    assert not mpath(env).exists(), "a skip never writes the marker"
    assert len(events(env, SKIPPED)) == 1
    assert record(env) == before


# ================================================================================================================
# property: arbitrary sequences of healthy, unhealthy, failed and dying syncs against a small model (X1b and X4)
# ================================================================================================================
_STEP = st.fixed_dictionaries(dict(
    change=st.sampled_from(["none", "none", "lock", "lock", "src", "pyproject"]),
    outcome=st.sampled_from(["healthy", "healthy", "unhealthy", "failed", "interrupted", "systemexit", "oserror"]),
    windows=st.booleans(),
))
_RUN = itertools.count(1)


@settings(max_examples=10, **_SETTINGS)
@given(start=st.sampled_from(["no_record", "no_record_marker", "applied", "applied_marker"]),
       steps=st.lists(_STEP, min_size=1, max_size=5))
def test_X4_property_a_sync_or_hand_off_happens_iff_changed_or_no_record_or_marker_and_reinstall_iff_marker_before(
        make_env, monkeypatch, tmp_path_factory, start, steps):
    """Model state: m = marker present, R = applied digest or None. Per attempt, with d = dep(H) of the head after the pull:
         need = (R is None) or (R != d) or m             (X2 and X4: no record, changed, or a marker all mean "changed")
         not need : no sync, no hand-off, the marker is not created (it was absent), the record stays
         need     : exactly one sync (non-Windows) or one hand-off (Windows), never both;
                    non-Windows: the marker exists while the sync runs, reinstall == m_before,
                      healthy => m' = False and R' = d;  anything else (failed, unhealthy, dies) => m' = True and R' = R;
                    Windows: the script (simulated after pull_all) ends the same way: healthy writes the record for d and
                      removes the marker, anything else leaves it."""
    from autoclip import selfupdate

    env = make_env()
    ops = Ops(tmp_path_factory.mktemp(f"x4p{next(_RUN)}"), monkeypatch)
    selfupdate.clear_unhealthy(env.cfg)
    Path(selfupdate.applied_record_path(env.cfg)).unlink(missing_ok=True)
    R, m = None, False
    if start.startswith("applied"):
        ops.mark_applied(env)
        R = ops.dep_of()
    if start.endswith("_marker"):
        selfupdate.mark_unhealthy(env.cfg, "left by an earlier failed run", "00" * 32)
        m = True
    for i, step in enumerate(steps):
        windows = step["windows"]
        where = f"step {i} {step} start={start} m={m} R={'none' if R is None else 'set'}"
        ops.change(step["change"])
        oc = step["outcome"]
        rec = MRec(env,
                   sync_rc=2 if oc == "failed" else 0,
                   sync_err="error: failed to remove file\n" if oc == "failed" else "",
                   health_result=(oc != "unhealthy", "" if oc != "unhealthy" else "error: sick\n"),
                   raises={"interrupted": KeyboardInterrupt, "systemexit": SystemExit,
                           "oserror": (lambda: OSError("[WinError 5]"))}.get(oc) if not windows else None)
        try:
            pull(env, ops, rec, windows=windows)
        except (KeyboardInterrupt, SystemExit):
            assert oc in ("interrupted", "systemexit") and not windows, where
        except Exception:
            assert oc == "oserror" and not windows, where
        d = ops.dep_of()  # dep(H) of the head the clone has AFTER this pull (the pull is what brings the change)
        need = R is None or R != d or m
        if not need:
            assert rec.seen == [] and rec.handoffs == [], f"{where}: nothing to do but a sync or hand-off ran"
            assert was(env) is False, f"{where}: a skip must not write the marker"
            continue
        healthy = oc == "healthy"
        if windows:
            assert len(rec.handoffs) == 1 and rec.seen == [] and rec.syncs == [], \
                f"{where}: expected exactly one hand-off and no in-process sync, got {rec.order}"
            # the script runs after the hand-off: healthy => record for the new head, then the marker is removed
            if healthy:
                ops.mark_applied(env)
                selfupdate.clear_unhealthy(env.cfg)
            else:
                selfupdate.mark_unhealthy(env.cfg, "sync in progress", d)
        else:
            assert len(rec.seen) == 1 and rec.handoffs == [], f"{where}: expected exactly one in-process sync, got {rec.order}"
            s = rec.seen[0]
            assert s["marker"] is True, f"{where}: no marker while the sync runs"
            assert s["reinstall"] is m, f"{where}: reinstall={s['reinstall']} but the marker before was {m}"
        m = not healthy
        assert was(env) is m, f"{where}: marker after = {was(env)}, model {m}"
        if healthy:
            R = d
        stored = selfupdate.read_applied(env.cfg)
        assert (stored["digest"] if stored else None) == R, f"{where}: record {stored}, model {R}"


def test_M6_a_healthy_sync_whose_record_write_is_interrupted_leaves_the_marker_record_first_marker_removed_after(env, monkeypatch, tmp_path):
    from autoclip import selfupdate

    ops = baselined(env, monkeypatch, tmp_path)
    before = record(env)
    ops.change("lock")

    def interrupted(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(selfupdate, "write_applied", interrupted)
    rec = MRec(env)  # the sync and the health verdict are healthy
    with pytest.raises(KeyboardInterrupt):
        pull(env, ops, rec, windows=False)
    assert len(rec.seen) == 1, "the sync did run"
    assert was(env) is True, "the marker must still exist: the record is written first and the marker is removed after it"
    assert record(env) == before
