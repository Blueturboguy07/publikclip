"""selfheal state machine, mute lookup, success tracking, decay, pruning, id lookup, digest lines
(SELF_IMPROVE.md 4.7, 4.8, 4.5 pruning, 4.14, 5; acceptance criteria 9, 13, 19).

Signatures are created by real captures (so their sig and lane are genuine) and then moved to the status under test
with plain SQL, which is the documented schema.
"""
from __future__ import annotations

import importlib
import json
from datetime import timedelta

import pytest

from loopclock import FakeClock
from selfimprovekit import (EM_DASH, NOW, capture_n, insert_signature, needs_you_text, set_status, sig_row)

MSG = "could not find the Share button on the Instagram composer"
LANE = "post:instagram"
ALL_STATUSES = ["open", "muted", "fixing", "ready", "fix_failed", "needs_owner", "promoted", "pending_verify", "verified", "regressed"]
MUTING = ["muted", "fixing", "ready", "fix_failed", "needs_owner", "promoted"]


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def env(make_env):
    return make_env()


def first_sig(env, sh, **kw):
    res = capture_n(env.conn, env.cfg, 1, message=MSG, **kw)[0]
    return res.sig


# ---------------------------------------------------------------------------------------------------------
# lane_muted
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("status", ALL_STATUSES)
def test_lane_muted_is_true_exactly_for_the_muting_statuses(sh, env, status):
    insert_signature(env.conn, "aaaaaa111111", lane=LANE, status=status)
    assert sh.lane_muted(env.conn, LANE) == ("aaaaaa111111" if status in MUTING else None)
    assert sh.lane_muted(env.conn, "post:youtube") is None


def test_lane_muted_finds_the_muting_signature_among_others_on_the_lane(sh, env):
    insert_signature(env.conn, "aaaaaa111111", lane=LANE, status="open")
    insert_signature(env.conn, "bbbbbb222222", lane=LANE, status="verified")
    insert_signature(env.conn, "cccccc333333", lane=LANE, status="ready")
    assert sh.lane_muted(env.conn, LANE) == "cccccc333333"


def test_lane_muted_of_an_unknown_lane_is_none(sh, env):
    assert sh.lane_muted(env.conn, "nothing:here") is None


# ---------------------------------------------------------------------------------------------------------
# record_success: only pending_verify moves, and only on its own lane
# ---------------------------------------------------------------------------------------------------------
def test_a_success_verifies_a_pending_signature_on_its_lane(sh, env):
    sig = first_sig(env, sh)
    set_status(env.conn, sig, "pending_verify")
    sh.record_success(env.conn, LANE)
    assert sig_row(env.conn, sig)["status"] == "verified"


@pytest.mark.parametrize("status", [s for s in ALL_STATUSES if s != "pending_verify"])
def test_a_success_changes_nothing_for_any_other_status(sh, env, status):
    sig = first_sig(env, sh)
    set_status(env.conn, sig, status)
    before = sig_row(env.conn, sig)
    sh.record_success(env.conn, LANE)
    assert sig_row(env.conn, sig) == before


def test_a_success_on_another_lane_does_not_verify(sh, env):
    sig = first_sig(env, sh)
    set_status(env.conn, sig, "pending_verify")
    sh.record_success(env.conn, "post:youtube")
    sh.record_success(env.conn, "submit:contentrewards")
    assert sig_row(env.conn, sig)["status"] == "pending_verify"


def test_a_success_on_a_lane_nobody_failed_on_is_harmless(sh, env):
    sh.record_success(env.conn, "post:instagram")
    assert env.conn.execute("SELECT COUNT(*) n FROM fix_signatures").fetchone()["n"] == 0


# ---------------------------------------------------------------------------------------------------------
# unmute
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("status", ALL_STATUSES)
def test_unmute_resets_any_status_to_open_with_count_zero(sh, env, status):
    capture_n(env.conn, env.cfg, 3, message=MSG)
    sig = env.conn.execute("SELECT sig FROM fix_signatures").fetchone()["sig"]
    set_status(env.conn, sig, status)
    assert sh.unmute(env.conn, sig) is True
    row = sig_row(env.conn, sig)
    assert row["status"] == "open" and row["count"] == 0 and row["muted_at"] is None
    assert sh.lane_muted(env.conn, LANE) is None


def test_unmute_of_an_unknown_signature_is_false(sh, env):
    assert sh.unmute(env.conn, "ffffffffffff") is False


def test_after_unmute_the_lane_needs_three_fresh_failures_to_mute_again(sh, env):
    first = capture_n(env.conn, env.cfg, 3, message=MSG)[0]
    sh.unmute(env.conn, first.sig)
    again = capture_n(env.conn, env.cfg, 2, message=MSG, start=NOW + timedelta(days=1))
    assert [r.status for r in again] == ["open", "open"] and sh.lane_muted(env.conn, LANE) is None
    assert capture_n(env.conn, env.cfg, 1, message=MSG, start=NOW + timedelta(days=1, hours=1))[0].status == "muted"


# ---------------------------------------------------------------------------------------------------------
# a capture on a signature that is already in a muting status counts only
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("status", MUTING)
def test_a_capture_on_a_muting_status_increments_the_count_and_nothing_else(sh, env, status):
    first = capture_n(env.conn, env.cfg, 3, message=MSG)[0]
    set_status(env.conn, first.sig, status)
    notes_before = needs_you_text(env.cfg)
    n_files = len(list((env.home / "fixes").glob("*.json")))
    res = capture_n(env.conn, env.cfg, 1, message=MSG, start=NOW + timedelta(hours=2))[0]
    assert res.bundle_path is None and res.sig == first.sig
    row = sig_row(env.conn, first.sig)
    assert row["count"] == 4 and row["status"] == status
    assert needs_you_text(env.cfg) == notes_before
    assert len(list((env.home / "fixes").glob("*.json"))) == n_files


# ---------------------------------------------------------------------------------------------------------
# regression and cycles (AC 19)
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("status", ["pending_verify", "verified"])
def test_the_same_signature_after_a_pickup_is_a_regression_with_a_new_bundle(sh, env, status):
    first = capture_n(env.conn, env.cfg, 3, message=MSG)[0]
    set_status(env.conn, first.sig, status, count=3)
    files_before = len(list((env.home / "fixes").glob("*.json")))
    res = capture_n(env.conn, env.cfg, 1, message=MSG, start=NOW + timedelta(days=2))[0]
    row = sig_row(env.conn, first.sig)
    assert row["status"] == "regressed" and row["cycle"] == 2 and row["count"] == 1
    assert res.status == "regressed" and res.bundle_path is not None
    assert len(list((env.home / "fixes").glob("*.json"))) == files_before + 1
    assert sh.lane_muted(env.conn, LANE) is None, "the lane stays unmuted until the count reaches the limit again"


def test_a_regressed_signature_mutes_again_at_the_limit(sh, env):
    first = capture_n(env.conn, env.cfg, 3, message=MSG)[0]
    set_status(env.conn, first.sig, "pending_verify", count=3)
    res = capture_n(env.conn, env.cfg, 3, message=MSG, start=NOW + timedelta(days=2))
    assert [r.status for r in res] == ["regressed", "regressed", "muted"]
    assert sig_row(env.conn, first.sig)["cycle"] == 2
    assert sh.lane_muted(env.conn, LANE) == first.sig


def test_after_too_many_fix_cycles_the_signature_goes_straight_to_needs_owner(sh, env):
    first = capture_n(env.conn, env.cfg, 3, message=MSG)[0]
    set_status(env.conn, first.sig, "pending_verify", count=3, cycle=2)   # second fix cycle already used (max 2)
    res = capture_n(env.conn, env.cfg, 3, message=MSG, start=NOW + timedelta(days=2))
    assert [r.status for r in res][:2] == ["regressed", "regressed"]
    row = sig_row(env.conn, first.sig)
    assert row["cycle"] == 3 and row["status"] == "needs_owner"
    assert sh.lane_muted(env.conn, LANE) == first.sig, "needs_owner still holds the lane"


def test_max_fix_cycles_is_read_from_settings(sh, env):
    env.cfg.settings = {"selfheal": {"max_fix_cycles": 1}}
    first = capture_n(env.conn, env.cfg, 3, message=MSG)[0]
    set_status(env.conn, first.sig, "pending_verify", count=3, cycle=1)
    capture_n(env.conn, env.cfg, 3, message=MSG, start=NOW + timedelta(days=2))
    assert sig_row(env.conn, first.sig)["status"] == "needs_owner"


# ---------------------------------------------------------------------------------------------------------
# slow flukes never add up
# ---------------------------------------------------------------------------------------------------------
def test_an_open_signature_quiet_for_seven_days_starts_again_from_zero(sh, env):
    a = capture_n(env.conn, env.cfg, 2, message=MSG, start=NOW)[-1]
    assert a.count == 2
    other = capture_n(env.conn, env.cfg, 1, message="could not find the Next button", start=NOW + timedelta(days=8))[0]
    assert other.count == 1
    assert sig_row(env.conn, a.sig)["count"] == 0, "any later capture resets old open signatures"
    again = capture_n(env.conn, env.cfg, 1, message=MSG, start=NOW + timedelta(days=8, hours=1))[0]
    assert again.count == 1 and again.status == "open"
    assert sh.lane_muted(env.conn, LANE) is None


def test_failures_inside_a_week_still_add_up(sh, env):
    capture_n(env.conn, env.cfg, 1, message=MSG, start=NOW)
    capture_n(env.conn, env.cfg, 1, message=MSG, start=NOW + timedelta(days=3))
    last = capture_n(env.conn, env.cfg, 1, message=MSG, start=NOW + timedelta(days=6))[0]
    assert last.count == 3 and last.status == "muted"


# ---------------------------------------------------------------------------------------------------------
# resolve_sig
# ---------------------------------------------------------------------------------------------------------
def test_resolve_sig(sh, env):
    insert_signature(env.conn, "a1b2c3d4e5f6")
    insert_signature(env.conn, "a1b2c3ffffff")
    insert_signature(env.conn, "0f9e8d7c6b5a")
    assert sh.resolve_sig(env.conn, "a1b2c3d4e5f6") == "a1b2c3d4e5f6"
    assert sh.resolve_sig(env.conn, "a1b2c3d") == "a1b2c3d4e5f6"
    assert sh.resolve_sig(env.conn, "0f9e8d") == "0f9e8d7c6b5a"
    with pytest.raises(ValueError):
        sh.resolve_sig(env.conn, "a1b2c3")          # two matches
    with pytest.raises(ValueError):
        sh.resolve_sig(env.conn, "a1b2c")           # fewer than 6 characters
    with pytest.raises(KeyError):
        sh.resolve_sig(env.conn, "123456")


# ---------------------------------------------------------------------------------------------------------
# pruning at 200 bundle files
# ---------------------------------------------------------------------------------------------------------
def _seed_bundles(env, statuses):
    """200 old bundles, oldest first; `statuses(i)` gives the signature status of bundle i."""
    from datetime import datetime, timezone

    base = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    (env.home / "fixes").mkdir(parents=True, exist_ok=True)
    stems = []
    for i in range(200):
        when = base + timedelta(minutes=i)
        stem = when.strftime("%Y%m%dT%H%M%SZ") + "-post"
        sig = f"{i:012x}"
        path = env.home / "fixes" / f"{stem}.json"
        path.write_text(json.dumps({"schema": 1, "id": stem, "signature": sig}), encoding="utf-8")
        insert_signature(env.conn, sig, status=statuses(i), last_seen=when)
        env.conn.execute("INSERT INTO fix_bundles(id,sig,stage,path,created_at,attempt,git_sha) VALUES (?,?,?,?,?,?,?)",
                         (stem, sig, "post", str(path), when.isoformat(), 1, None))
        stems.append(stem)
    env.conn.commit()
    return stems


def test_pruning_removes_the_oldest_verified_bundle_first_and_never_a_stopped_lane(sh, env):
    stems = _seed_bundles(env, lambda i: "verified" if i < 10 else "muted" if i < 20 else "open")
    res = capture_n(env.conn, env.cfg, 1, message=MSG, start=NOW)[0]
    assert res.bundle_path is not None
    files = {p.stem for p in (env.home / "fixes").glob("*.json")}
    assert len(files) <= 200
    assert stems[0] not in files, "the oldest verified bundle goes first"
    assert all(s in files for s in stems[10:20]), "bundles of a muted signature are never pruned"
    assert res.bundle_path.stem in files


def test_pruning_never_touches_protected_statuses_even_over_the_limit(sh, env):
    protected = ["muted", "fixing", "ready", "fix_failed", "needs_owner", "promoted"]
    stems = _seed_bundles(env, lambda i: protected[i % len(protected)])
    res = capture_n(env.conn, env.cfg, 1, message=MSG, start=NOW)[0]
    files = {p.stem for p in (env.home / "fixes").glob("*.json")}
    assert set(stems) <= files, "nothing protected may be deleted"
    assert res.bundle_path is not None and res.bundle_path.stem in files


# ---------------------------------------------------------------------------------------------------------
# digest (AC 9, second half)
# ---------------------------------------------------------------------------------------------------------
@pytest.fixture
def clock(monkeypatch):
    return FakeClock(NOW + timedelta(hours=1)).install(monkeypatch)


def digest_lines(env):
    from autoclip import digest

    return digest.build(env.conn, env.cfg).splitlines()


def test_the_digest_says_nothing_captured_on_a_clean_install(env, clock):
    assert "Self-fix: nothing captured" in digest_lines(env)


def test_the_digest_counts_signatures_by_status_and_names_a_stopped_lane(env, clock):
    insert_signature(env.conn, "a1b2c3d4e5f6", lane="post:instagram", status="muted", count=3)
    insert_signature(env.conn, "b2c3d4e5f6a1", lane="submit:vyro", status="ready", count=3)
    insert_signature(env.conn, "c3d4e5f6a1b2", lane="scout:vyro", status="open", count=1)
    insert_signature(env.conn, "d4e5f6a1b2c3", lane="join:vyro", status="open", count=2)
    line = next(l for l in digest_lines(env) if l.startswith("Self-fix: "))
    for token in ("1 muted", "1 ready", "2 open"):
        assert token in line, line
    assert "post:instagram stopped, sig a1b2c3d4e5f6" in line
    assert EM_DASH not in line


def test_the_needs_owner_list_gains_a_line_per_ready_fix(env, sh):
    from autoclip import digest

    insert_signature(env.conn, "b2c3d4e5f6a1", lane="submit:vyro", status="ready", count=3)
    items = digest.needs_owner(env.conn, env.cfg, NOW)
    mine = [i for i in items if "b2c3d4e5f6a1" in i]
    assert len(mine) == 1
    assert "fix ready for submit:vyro" in mine[0] and "autoclip fixes promote b2c3d4e5f6a1" in mine[0]


def test_the_needs_owner_list_names_a_signature_that_needs_the_owner(env, sh):
    from autoclip import digest

    insert_signature(env.conn, "e5f6a1b2c3d4", lane="post:youtube", status="needs_owner", count=9)
    mine = [i for i in digest.needs_owner(env.conn, env.cfg, NOW) if "e5f6a1b2c3d4" in i]
    assert len(mine) == 1 and "post:youtube" in mine[0]


def test_the_needs_owner_list_names_a_muted_lane_waiting_for_a_fix(env, sh):
    from autoclip import digest

    insert_signature(env.conn, "a1b2c3d4e5f6", lane="post:instagram", status="muted", count=3, muted_at=NOW)
    mine = [i for i in digest.needs_owner(env.conn, env.cfg, NOW) if "a1b2c3d4e5f6" in i]
    assert len(mine) == 1
    assert "post:instagram stopped after 3 identical failures" in mine[0] and "autoclip fixes run" in mine[0]
    assert EM_DASH not in mine[0]


@pytest.mark.parametrize("status", ["open", "verified", "pending_verify", "promoted"])
def test_quiet_statuses_do_not_nag_the_owner(env, sh, status):
    from autoclip import digest

    insert_signature(env.conn, "f6a1b2c3d4e5", lane="post:instagram", status=status, count=1)
    assert not [i for i in digest.needs_owner(env.conn, env.cfg, NOW) if "f6a1b2c3d4e5" in i]
