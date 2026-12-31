"""autoclip.autopromote: which self-fixes go live alone, how they are watched, and how a bad one is taken back.
Real git on temp repos (selfimprovekit)."""

from datetime import timedelta

import pytest

from autoclip import autopromote as ap
from autoclip import db, fixer, selfheal
from selfimprovekit import AGENT_EDIT, INSTAGRAM_PATH, PATCHED_INSTAGRAM, FakeAgent, FakeTestResult, FakeTests, FixWorld, git, sig_row

TESTFILE = "autoclip/tests/test_instagram_page.py"


@pytest.fixture
def fw(tmp_path, make_env):
    w = FixWorld(tmp_path, make_env(), auto_promote=True)
    w.gw.base_sha = w.gw.commit_file(w.gw.live, TESTFILE, "from autoclip.post import instagram\n", "a test")
    return w


def fix(w, agent=None, tests=None):
    sig = w.mute()
    (out,) = w.run(sig, agent=agent, tests=tests)
    return sig, out


def go(w, sig, check=lambda *a: (True, "imports fine")):
    return ap.try_promote(w.conn, w.cfg, sig, w.now, git=w.git, check=check)


def live_text(w):
    return (w.gw.live / INSTAGRAM_PATH).read_text(encoding="utf-8")


def picked_up(w, sig, at):
    w.conn.execute("UPDATE fix_promotions SET picked_up_at=? WHERE sig=?", (at.isoformat(), sig))
    w.conn.commit()
    db.kv_set(w.conn, "heartbeat", at.isoformat())


def test_a_page_fix_goes_live_is_watched_then_pushed(fw, monkeypatch):
    sig, out = fix(fw)
    assert out.status == "ready" and "relevant test files" in out.tests_summary
    assert go(fw, sig) == "live, being watched"
    assert live_text(fw) == PATCHED_INSTAGRAM
    pushes = []
    monkeypatch.setattr(selfheal, "resolve_push_remote", lambda *a, **k: "private")
    monkeypatch.setattr(selfheal, "push_allowed", lambda *a, **k: True)
    real = ap._git
    monkeypatch.setattr(ap, "_git", lambda g, args, cwd, timeout=120: (pushes.append(args) or (True, "")) if args[0] == "push" else real(g, args, cwd, timeout))
    assert ap.follow_up(fw.conn, fw.cfg, fw.now + timedelta(minutes=5), git=fw.git) == "not loaded yet"
    t = fw.now + timedelta(minutes=10)
    picked_up(fw, sig, t)
    assert ap.follow_up(fw.conn, fw.cfg, t + timedelta(minutes=20), git=fw.git) == "being watched"
    assert pushes == []  # nothing leaves the PC before the watch is over
    db.kv_set(fw.conn, "heartbeat", (t + timedelta(minutes=49)).isoformat())
    assert ap.follow_up(fw.conn, fw.cfg, t + timedelta(minutes=50), git=fw.git) == "good, pushed"
    assert pushes == [["push", "private", "deploy"]]
    assert ap.follow_up(fw.conn, fw.cfg, t + timedelta(minutes=55), git=fw.git) is None


@pytest.mark.parametrize("trouble", ["import", "same_error", "heartbeat", "never_loaded"])
def test_trouble_takes_the_fix_back_without_rewriting_history(fw, trouble):
    sig, _ = fix(fw)
    before = live_text(fw)
    base = fw.gw.rev("HEAD")
    if trouble == "import":
        assert go(fw, sig, check=lambda *a: (False, "SyntaxError")) == "rolled back"
    else:
        go(fw, sig)
        t = fw.now + timedelta(minutes=10)
        if trouble == "never_loaded":
            when = fw.now + timedelta(hours=4)
            db.kv_set(fw.conn, "heartbeat", when.isoformat())
        else:
            picked_up(fw, sig, t)
            when = t + timedelta(minutes=35)
        if trouble == "same_error":
            db.kv_set(fw.conn, "heartbeat", when.isoformat())
            fw.conn.execute("UPDATE fix_signatures SET last_seen=? WHERE sig=?", ((t + timedelta(minutes=5)).isoformat(), sig))
        assert ap.follow_up(fw.conn, fw.cfg, when, git=fw.git) == "rolled back"
    assert live_text(fw) == before
    assert git(fw.gw.setup, fw.gw.live, "merge-base", base, "HEAD") == base  # a revert commit on top
    assert int(git(fw.gw.setup, fw.gw.live, "rev-list", "--count", f"{base}..HEAD")) == 2
    row = sig_row(fw.conn, sig)
    assert row["status"] == "needs_owner" and "taken back" in row["note"]


def test_switched_off_or_paused_means_manual(fw):
    sig, _ = fix(fw)
    fw.cfg.pause_file.write_text("x")
    assert go(fw, sig) == "off"
    fw.cfg.pause_file.unlink()
    fw.cfg.settings["selfheal"]["auto_promote"] = False
    assert go(fw, sig) == "off"


def test_a_fix_no_test_names_waits_for_the_owner(tmp_path, make_env):
    w = FixWorld(tmp_path, make_env(), auto_promote=True)
    sig, out = fix(w)
    assert out.status == "ready"
    assert go(w, sig).startswith("manual: no test")


@pytest.mark.parametrize("path,text,why", [
    ("autoclip/src/autoclip/post/browser.py", "X = 2\n", "login"),
    ("autoclip/src/autoclip/compliance.py", "X = 2\n", "campaign rules"),
    ("autoclip/src/autoclip/loop.py", "X = 2\n", "posting and campaign rules"),
    ("autoclip/src/autoclip/marketplace_api.py", "X = 2\n", "money"),
    ("autoclip/src/autoclip/autopromote.py", "X = 2\n", "gate"),
    ("autoclip/tests/test_x.py", "X = 2\n", "a test"),
    ("autoclip/src/autoclip/fetch.py", "daily_limit = 9\n", "touches 'daily'"),
    ("autoclip/src/autoclip/fetch.py", "PASSWORD = 1\n", "touches 'PASSWORD'"),
    ("autoclip/src/autoclip/brand_new.py", "X = 2\n", "added or removed"),
])
def test_what_stays_with_the_owner(fw, path, text, why):
    if "brand_new" not in path:
        fw.gw.commit_file(fw.gw.live, path, "X = 1\n", "before")
    base = fw.gw.rev("HEAD")
    head = fw.gw.commit_file(fw.gw.live, path, text, "after")
    assert why in "; ".join(ap.manual_reasons(fw.git, fw.gw.live, base, head, "autoclip"))


def test_unreadable_change_is_manual(fw):
    assert ap.manual_reasons(fw.git, fw.gw.live, "0" * 40, "1" * 40, "autoclip")


def red(*names):
    r = FakeTestResult(1, f"{len(names)} failed, 400 passed in 90s", 400 + len(names))
    r.failed = frozenset(names)
    return r


def test_a_suite_that_was_red_before_passes_only_without_a_new_failure(fw):
    ok = FakeTestResult(0, "7 passed in 1s", 7)
    sig = fw.mute()
    (out,) = fw.run(sig, agent=FakeAgent(AGENT_EDIT), tests=FakeTests(red("t::a"), red("t::a", "t::b"), ok))
    assert out.status == "ready" and "no new failure" in out.tests_summary
    set_back = "UPDATE fix_signatures SET status='muted' WHERE sig=?"
    for results in ((red("t::new"), red("t::a")), (red("t::a"), red("t::a"), red("t::a")),
                    (FakeTestResult(124, "test timeout", 0), FakeTestResult(124, "test timeout", 0))):
        fw.conn.execute(set_back, (sig,))
        fw.conn.commit()
        (out,) = fw.run(sig, agent=FakeAgent(AGENT_EDIT), tests=FakeTests(*results))
        assert out.status == "blocked_baseline"


def test_the_gate_is_unchanged_when_auto_promote_is_off(fw):
    fw.cfg.settings["selfheal"]["auto_promote"] = False
    sig = fw.mute()
    (out,) = fw.run(sig, tests=FakeTests(red("t::a"), red("t::a")))
    assert out.status == "blocked_baseline"


def test_pytest_runner_names_the_failing_tests(tmp_path, monkeypatch):
    class Done:
        returncode, stdout, stderr = 1, "F.\nFAILED tests/test_a.py::test_x - boom\nERROR tests/test_b.py\n1 failed, 1 passed, 1 error in 1s\n", ""

    monkeypatch.setattr(fixer.subprocess, "run", lambda *a, **k: Done)
    r = fixer.PytestRunner().run(["pytest"], tmp_path, 5)
    assert r.failed == {"tests/test_a.py::test_x", "tests/test_b.py"}
