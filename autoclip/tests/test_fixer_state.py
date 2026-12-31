"""The status machine of SELF_IMPROVE.md 4.8 across the public functions (acceptance 19).

A SQLite trigger records every change of `fix_signatures.status`, so the test does not depend on how the code
writes it. A long scenario drives capture, run, promote, sync_repos, record_success and unmute; every recorded
(old, new) pair must be an edge of the documented machine.
"""
from __future__ import annotations

import importlib
from datetime import timedelta

import pytest

from selfimprovekit import (AGENT_EDIT, INSTAGRAM_PATH, NOW, PATCHED_INSTAGRAM, FakeAgent, FixWorld, autoclip_type_error,
                            capture_n, insert_signature, sig_row)

ALL_STATUSES = ["open", "muted", "fixing", "ready", "fix_failed", "needs_owner", "promoted", "pending_verify", "verified",
                "regressed"]
EDGES = {
    ("open", "muted"), ("muted", "fixing"), ("fixing", "ready"), ("fixing", "fix_failed"),
    ("fix_failed", "fixing"), ("fix_failed", "needs_owner"), ("ready", "promoted"), ("promoted", "pending_verify"),
    ("pending_verify", "verified"), ("pending_verify", "regressed"), ("verified", "regressed"),
    ("regressed", "muted"), ("regressed", "needs_owner"),
    ("ready", "fixing"),        # refresh of a ready fix onto a moved base (4.9)
    ("needs_owner", "fixing"),  # `fixes run --sig` on a needs_owner signature (4.9)
} | {(s, "open") for s in ALL_STATUSES}                  # fixes unmute: any -> open
CREATED_AS = {"open", "muted"}                           # a new row: capture (open) or import (muted)

TRIGGERS = """
CREATE TABLE IF NOT EXISTS _status_log(id INTEGER PRIMARY KEY AUTOINCREMENT, sig TEXT, old TEXT, new TEXT);
CREATE TRIGGER IF NOT EXISTS _t_ins AFTER INSERT ON fix_signatures
BEGIN INSERT INTO _status_log(sig, old, new) VALUES (NEW.sig, NULL, NEW.status); END;
CREATE TRIGGER IF NOT EXISTS _t_upd AFTER UPDATE OF status ON fix_signatures WHEN OLD.status IS NOT NEW.status
BEGIN INSERT INTO _status_log(sig, old, new) VALUES (NEW.sig, OLD.status, NEW.status); END;
CREATE TRIGGER IF NOT EXISTS _t_del AFTER DELETE ON fix_signatures
BEGIN INSERT INTO _status_log(sig, old, new) VALUES (OLD.sig, OLD.status, NULL); END;
"""


@pytest.fixture
def fixer():
    return importlib.import_module("autoclip.fixer")


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def fw(tmp_path, make_env):
    return FixWorld(tmp_path, make_env())


def log(fw):
    return [(r["sig"], r["old"], r["new"]) for r in fw.conn.execute("SELECT * FROM _status_log ORDER BY id")]


def v2():
    return {INSTAGRAM_PATH: PATCHED_INSTAGRAM.replace("Share", "Post")}


def recapture(fw, n, day):
    return capture_n(fw.conn, fw.cfg, n, exc=autoclip_type_error(), start=NOW + timedelta(days=day))


def test_every_status_change_in_a_long_scenario_is_an_edge_of_the_machine(fw, fixer, sh):
    fw.conn.executescript(TRIGGERS)
    # signature A: the full life, including two regressions
    a = fw.mute()
    fw.run(a, agent=FakeAgent({}))                                   # muted -> fixing -> fix_failed
    fw.run(a)                                                        # fix_failed -> fixing -> ready
    fw.gw.commit_file(fw.gw.live, "autoclip/src/autoclip/post/youtube.py", "def upload():\n    return 'v2'\n", "base moved")
    fw.run(a)                                                        # ready -> fixing -> ready (refresh)
    fixer.promote(fw.conn, fw.cfg, a, git=fw.git, now=fw.now)        # ready -> promoted
    sh.sync_repos(fw.cfg, fw.conn, git=fw.git)                       # promoted -> pending_verify
    assert sig_row(fw.conn, a)["status"] == "pending_verify"
    recapture(fw, 1, 1)                                              # pending_verify -> regressed (cycle 2)
    assert sig_row(fw.conn, a)["status"] == "regressed" and sig_row(fw.conn, a)["cycle"] == 2
    recapture(fw, 2, 1)                                              # regressed -> muted
    assert sig_row(fw.conn, a)["status"] == "muted"
    fw.run(a, agent=FakeAgent(v2()))                                 # muted -> fixing -> ready
    fixer.promote(fw.conn, fw.cfg, a, git=fw.git, now=fw.now)
    sh.sync_repos(fw.cfg, fw.conn, git=fw.git)
    sh.record_success(fw.conn, "post:instagram")                     # pending_verify -> verified
    assert sig_row(fw.conn, a)["status"] == "verified"
    recapture(fw, 1, 2)                                              # verified -> regressed (cycle 3)
    recapture(fw, 2, 2)                                              # cycle 3 > max_fix_cycles: straight to needs_owner
    assert sig_row(fw.conn, a)["status"] == "needs_owner"
    assert sh.unmute(fw.conn, a) is True                             # needs_owner -> open

    # signature B: two failed fixes end with the owner, then an unmute
    b = fw.mute(message="could not find the Reply button on the inbox", start=NOW + timedelta(days=5))
    fw.run(b, agent=FakeAgent({}))
    fw.run(b, agent=FakeAgent({}))
    fw.run(agent=FakeAgent(AGENT_EDIT))                              # fix_failed -> needs_owner, no attempt
    assert sig_row(fw.conn, b)["status"] == "needs_owner"
    sh.unmute(fw.conn, b)

    seen = log(fw)
    bad = [(s, o, n) for s, o, n in seen if (o, n) not in EDGES and not (o is None and n in CREATED_AS)]
    assert bad == [], f"transitions outside the machine: {bad}"
    walked = {(o, n) for _, o, n in seen if o is not None}
    for edge in [("open", "muted"), ("muted", "fixing"), ("fixing", "fix_failed"), ("fix_failed", "fixing"),
                 ("fixing", "ready"), ("ready", "fixing"), ("ready", "promoted"), ("promoted", "pending_verify"),
                 ("pending_verify", "regressed"), ("regressed", "muted"), ("pending_verify", "verified"),
                 ("verified", "regressed"), ("regressed", "needs_owner"), ("fix_failed", "needs_owner"),
                 ("needs_owner", "open")]:
        assert edge in walked, f"the scenario never walked {edge}"
    assert not [e for e in seen if e[2] is None], "a signature row was deleted"


@pytest.mark.parametrize("status", ALL_STATUSES)
def test_record_success_only_moves_pending_verify_to_verified(fw, sh, status):
    insert_signature(fw.conn, "aaaaaaaaaaaa", status=status, count=3)
    insert_signature(fw.conn, "bbbbbbbbbbbb", status=status, lane="post:youtube", count=3)
    sh.record_success(fw.conn, "post:instagram")
    assert sig_row(fw.conn, "aaaaaaaaaaaa")["status"] == ("verified" if status == "pending_verify" else status)
    assert sig_row(fw.conn, "bbbbbbbbbbbb")["status"] == status, "another lane is not touched"
    assert sig_row(fw.conn, "aaaaaaaaaaaa")["count"] == 3, "a success does not reset the count"


@pytest.mark.parametrize("status", ALL_STATUSES)
def test_unmute_resets_any_status_to_open(fw, sh, status):
    from selfimprovekit import NOW as T

    insert_signature(fw.conn, "cccccccccccc", status=status, count=5, muted_at=T)
    assert sh.unmute(fw.conn, "cccccccccccc") is True
    row = sig_row(fw.conn, "cccccccccccc")
    assert row["status"] == "open" and row["count"] == 0 and row["muted_at"] is None


def test_unmuting_an_unknown_signature_changes_nothing(fw, sh):
    assert sh.unmute(fw.conn, "ffffffffffff") is False


@pytest.mark.parametrize("status", [s for s in ALL_STATUSES if s not in ("muted", "fix_failed")])
def test_the_fixer_does_not_pick_up_signatures_in_other_statuses(fw, status):
    insert_signature(fw.conn, "dddddddddddd", status=status, muted_at=NOW)
    assert fw.run(limit=5) == []
    assert sig_row(fw.conn, "dddddddddddd")["status"] == status
    assert fw.agent.calls == []


def test_sync_only_moves_promoted_signatures_that_have_a_merged_promotion(fw, sh):
    for i, status in enumerate(["ready", "fix_failed", "muted", "needs_owner", "verified"]):
        insert_signature(fw.conn, f"00000000000{i}", status=status, muted_at=NOW)
    sh.sync_repos(fw.cfg, fw.conn, git=fw.git)
    got = {r["sig"]: r["status"] for r in fw.conn.execute("SELECT sig, status FROM fix_signatures")}
    assert got == {f"00000000000{i}": s for i, s in enumerate(["ready", "fix_failed", "muted", "needs_owner", "verified"])}
