"""fixer.run: the worktree fixer job (SELF_IMPROVE.md 4.9, 4.11; acceptance 14 and 16).

Real git on temp repos and a temp bare remote; the coding agent and the test suite are fakes from selfimprovekit.
The live checkout is snapshotted (HEAD, index, every file, branch, deploy ref) before and after each run.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import subprocess
from datetime import datetime, timedelta

import pytest

from selfimprovekit import (AGENT_EDIT, EM_DASH, GREEN, INSTAGRAM_PATH, INSTAGRAM_PY, LOOP_PY, NOW, PATCHED_INSTAGRAM,
                            RED, FakeAgent, FakeTestResult, FakeTests, FixWorld, all_log_text, autoclip_type_error_other_frame,
                            capture_n, git, insert_signature, needs_you_text, read_bundle, set_status, sig_row, step_error)

FORBIDDEN_ON_LIVE = {"checkout", "merge", "reset", "rebase", "switch", "stash", "clean", "cherry-pick", "revert", "pull"}
FORCE_FLAGS = {"--force", "-f", "--force-with-lease", "--mirror", "--delete", "-d", "--prune", "--all"}


@pytest.fixture
def fixer():
    return importlib.import_module("autoclip.fixer")


@pytest.fixture
def selfheal():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def fw(tmp_path, make_env):
    return FixWorld(tmp_path, make_env())


def live_calls(fw):
    live = fw.gw.live.resolve()
    return [c for c in fw.git.calls if any(t.resolve() == live for t in c.targets())]


def push_calls(fw):
    return fw.git.calls_with("push")


def remote_refs(bare, runner):
    out = git(runner, bare, "for-each-ref", "--format=%(refname) %(objectname)")
    return dict(line.split(" ", 1)[0:2] for line in out.splitlines() if line) if out else {}


def branch_message(fw, branch):
    return git(fw.gw.setup, fw.gw.live, "log", "-1", "--format=%B", branch)


def worktrees(fw):
    return [l for l in git(fw.gw.setup, fw.gw.live, "worktree", "list", "--porcelain").splitlines() if l.startswith("worktree ")]


def log_and_needs_you(fw):
    return all_log_text(fw.cfg) + "\n" + needs_you_text(fw.cfg)


def assert_live_untouched(fw, before):
    assert fw.gw.snapshot() == before
    assert not [c for c in live_calls(fw) if c.verb in FORBIDDEN_ON_LIVE], [c.args for c in live_calls(fw)]
    assert len(worktrees(fw)) == 1, "every work directory is removed"


# ---------------------------------------------------------------------------------------------------------
# AC14: the ready flow
# ---------------------------------------------------------------------------------------------------------
def test_a_green_fix_is_ready_on_its_own_branch_and_the_live_checkout_is_untouched(fw):
    sig = fw.mute()
    before = fw.gw.snapshot()
    (out,) = fw.run(sig)
    assert out.sig == sig and out.status == "ready" and out.branch == f"fix/{sig}"
    assert out.base_sha == fw.gw.base_sha and out.head_sha and out.head_sha != out.base_sha
    assert out.tests_summary == "412 passed in 91.3s" and not out.violations
    assert fw.gw.has_ref(f"fix/{sig}") and fw.gw.rev(f"fix/{sig}") == out.head_sha
    assert git(fw.gw.setup, fw.gw.live, "show", f"fix/{sig}:{INSTAGRAM_PATH}") == PATCHED_INSTAGRAM.strip()
    assert_live_untouched(fw, before)
    assert not fw.work_dir(sig).exists()
    assert sig_row(fw.conn, sig)["status"] == "ready"


def test_the_attempt_row_records_the_run(fw):
    sig = fw.mute()
    (out,) = fw.run(sig)
    (a,) = fw.attempts(sig)
    assert a["id"] == out.attempt_id and a["status"] == "ready" and a["repo"] == "autoclip" and a["cycle"] == 1
    assert a["branch"] == f"fix/{sig}" and a["base_sha"] == fw.gw.base_sha and a["head_sha"] == out.head_sha
    assert a["tests_passed"] == 1 and a["tests_summary"] == "412 passed in 91.3s"
    assert a["pushed"] == 1 and json.loads(a["violations"] or "[]") == []
    assert a["diff_stat"] and "instagram.py" in a["diff_stat"]
    assert datetime.fromisoformat(a["started_at"]) <= datetime.fromisoformat(a["finished_at"])
    assert a["agent"] and "sk-" not in a["agent"]


def test_the_commit_message_and_body(fw):
    sig = fw.mute()
    row = sig_row(fw.conn, sig)
    (out,) = fw.run(sig)
    msg = branch_message(fw, out.branch)
    subject, _, body = msg.strip().partition("\n")
    assert subject == f"fix({row['lane']}): {row['error_type']} in {row['top_frame']} [sig {sig}]"
    assert row["error_type"] == "TypeError" and row["top_frame"] == "autoclip/track.py:parse_youtube_views"
    assert "Proposed by the autoclip fixer, not yet verified against the live site." in body
    bundle_id = fw.conn.execute("SELECT id FROM fix_bundles WHERE sig=? ORDER BY created_at DESC, id DESC", (sig,)).fetchone()[0]
    assert bundle_id in body
    assert EM_DASH not in msg


def test_the_commit_author_comes_from_the_repo_config(fw):
    (out,) = fw.run(fw.mute())
    assert git(fw.gw.setup, fw.gw.live, "log", "-1", "--format=%an <%ae>", out.branch) == "Repo Owner <owner@repo.test>"


def test_without_a_git_identity_the_fixer_uses_its_own(tmp_path, make_env):
    fw = FixWorld(tmp_path, make_env(), repo_identity=False)
    (out,) = fw.run(fw.mute())
    assert out.status == "ready"
    assert git(fw.gw.setup, fw.gw.live, "log", "-1", "--format=%an <%ae>", out.branch) == "autoclip-fixer <noreply@localhost>"


def test_only_the_fix_branch_is_pushed_and_never_with_force(fw):
    sig = fw.mute()
    (out,) = fw.run(sig)
    assert out.pushed == 1
    refs = remote_refs(fw.gw.bare, fw.gw.setup)
    assert refs[f"refs/heads/{out.branch}"] == out.head_sha
    assert refs["refs/heads/deploy"] == fw.gw.base_sha, "the base branch on the remote never moves"
    assert set(refs) == {"refs/heads/deploy", f"refs/heads/{out.branch}"}
    pushes = push_calls(fw)
    assert pushes
    for c in pushes:
        assert "private" in c.args and f"{out.branch}:{out.branch}" in c.args
        assert not set(c.args) & FORCE_FLAGS and not any(a.startswith("+") for a in c.args)
        assert "deploy" not in c.args
    assert remote_refs(fw.gw.public, fw.gw.setup) == {}


def test_the_owner_is_told_the_fix_is_ready(fw):
    sig = fw.mute()
    (out,) = fw.run(sig)
    assert (f"self-heal: fix ready for post:instagram (sig {sig}, branch {out.branch}); review, then: "
            f"autoclip fixes promote {sig}") in log_and_needs_you(fw)
    assert EM_DASH not in log_and_needs_you(fw)


def test_the_lane_stays_muted_while_the_fix_waits_for_review(fw, selfheal):
    sig = fw.mute()
    fw.run(sig)
    assert selfheal.lane_muted(fw.conn, "post:instagram") == sig


def test_the_agent_works_in_the_worktree_with_a_stripped_environment(fw, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-planted-1234567890")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_plantedplantedplantedplantedplanted12")
    monkeypatch.setenv("SESSION_COOKIE", "sessionid=planted")
    sig = fw.mute()
    fw.run(sig)
    (call,) = fw.agent.calls
    assert call["cwd"].resolve() == fw.work_dir(sig).resolve()
    assert call["timeout_s"] == 1200
    env = call["env"]
    allowed = {"PATH", "HOME", "USERPROFILE", "TEMP", "AUTOCLIP_HOME",
               # Amendment 3: git is locked down for the agent (no global or system config, no prompts, no network protocols)
               "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT", "GIT_ALLOW_PROTOCOL"}
    assert "PATH" in env and set(env) <= allowed, sorted(env)
    assert "AUTOCLIP_HOME" in env
    inside = os.path.realpath(env["AUTOCLIP_HOME"])
    assert inside.startswith(os.path.realpath(str(fw.work_dir(sig))) + os.sep), "home points inside the agent's work directory"
    assert os.path.realpath(env["AUTOCLIP_HOME"]) != os.path.realpath(str(fw.env.home))
    assert not any("planted" in v for v in env.values())


def test_the_agent_prompt_is_built_from_the_bundle_only(fw, selfheal):
    sig = fw.mute()
    fw.run(sig)
    prompt = fw.agent.calls[0]["prompt"]
    assert sig in prompt and "parse_youtube_views" in prompt
    assert "tests/" in prompt and "pacing" in prompt.lower()
    assert not selfheal.contains_secret(prompt) and "Cookie" not in prompt and "Authorization" not in prompt
    assert str(fw.env.home) not in prompt


def test_the_timeouts_come_from_settings(tmp_path, make_env):
    fw = FixWorld(tmp_path, make_env(), agent_timeout_s=77, test_timeout_s=88)
    fw.run(fw.mute())
    assert fw.agent.calls[0]["timeout_s"] == 77 and fw.tests.calls[0]["timeout_s"] == 88


def test_the_tests_run_in_the_worktree_on_the_patched_code_with_the_configured_command(fw):
    sig = fw.mute()
    fw.run(sig)
    first = fw.tests.calls[0]
    assert first["cmd"] == ["uv", "run", "pytest", "-q"] and first["timeout_s"] == 2400
    assert first["cwd"].resolve() == (fw.work_dir(sig) / "autoclip").resolve(), "test_cwd is relative to the repo root"
    assert first["seen"] == PATCHED_INSTAGRAM, "tests ran against the agent's edit"


def test_the_default_test_command_is_a_list_from_settings_and_can_be_changed(tmp_path, make_env):
    fw = FixWorld(tmp_path, make_env())
    fw.cfg.settings["selfheal"]["repos"]["autoclip"]["test_cmd"] = ["python", "-m", "pytest", "-x", "-q"]
    fw.run(fw.mute())
    assert fw.tests.calls[0]["cmd"] == ["python", "-m", "pytest", "-x", "-q"]


def test_nothing_in_the_ready_flow_has_an_em_dash(fw):
    sig = fw.mute()
    (out,) = fw.run(sig)
    texts = [out.tests_summary or "", branch_message(fw, out.branch), log_and_needs_you(fw), json.dumps(fw.attempts(sig))]
    assert not [t for t in texts if EM_DASH in t]


# ---------------------------------------------------------------------------------------------------------
# AC14 failures: tests, baseline, no patch, guards, agent errors
# ---------------------------------------------------------------------------------------------------------
def test_a_red_suite_is_tests_failed_and_never_ready(fw):
    sig = fw.mute()
    before = fw.gw.snapshot()
    (out,) = fw.run(sig, tests=FakeTests(RED, GREEN, probe="src/autoclip/post/instagram.py"))
    assert out.status == "tests_failed" and out.pushed == 0
    assert "3 failed" in out.tests_summary
    assert sig_row(fw.conn, sig)["status"] == "fix_failed"
    (a,) = fw.attempts(sig)
    assert a["status"] == "tests_failed" and a["tests_passed"] == 0 and a["pushed"] == 0
    assert_live_untouched(fw, before)
    assert remote_refs(fw.gw.bare, fw.gw.setup) == {"refs/heads/deploy": fw.gw.base_sha}
    assert not push_calls(fw)


def test_the_baseline_is_run_on_a_clean_checkout_of_the_base_commit(fw):
    sig = fw.mute()
    fw.run(sig, tests=FakeTests(RED, GREEN, probe="src/autoclip/post/instagram.py"))
    first, baseline = fw.tests.calls
    assert first["seen"] == PATCHED_INSTAGRAM
    assert baseline["seen"] == INSTAGRAM_PY, "the baseline run sees the code without the fix"
    assert baseline["cmd"] == first["cmd"]


def test_a_red_baseline_is_blocked_baseline(fw):
    sig = fw.mute()
    before = fw.gw.snapshot()
    (out,) = fw.run(sig, tests=FakeTests(RED, RED))
    assert out.status == "blocked_baseline" and out.pushed == 0
    assert sig_row(fw.conn, sig)["status"] == "fix_failed"
    assert fw.attempts(sig)[0]["status"] == "blocked_baseline"
    assert re.search(r"\bred\b", log_and_needs_you(fw).lower())
    assert_live_untouched(fw, before)


@pytest.mark.parametrize("bad", [FakeTestResult(5, "no tests ran in 0.01s", 0), FakeTestResult(0, "0 passed", 0)],
                         ids=["exit_code_5", "zero_collected"])
def test_no_tests_collected_is_a_failure_not_a_pass(fw, bad):
    sig = fw.mute()
    (out,) = fw.run(sig, tests=FakeTests(bad, GREEN))
    assert out.status == "tests_failed" and out.status != "ready"
    assert sig_row(fw.conn, sig)["status"] == "fix_failed"


def test_no_patch_when_the_agent_changes_nothing(fw):
    sig = fw.mute()
    before = fw.gw.snapshot()
    (out,) = fw.run(sig, agent=FakeAgent({}))
    assert out.status == "no_patch" and out.pushed == 0
    assert fw.tests.calls == []
    assert fw.gw.rev(f"fix/{sig}") == fw.gw.base_sha, "no commit was made"
    assert sig_row(fw.conn, sig)["status"] == "fix_failed"
    assert_live_untouched(fw, before)
    assert not push_calls(fw)


GUARD_CASES = {
    "tests": {"autoclip/tests/test_smoke.py": "def test_ok():\n    assert True or False\n"},
    "pacing": {"autoclip/src/autoclip/post/pacing.py": "HARD_MAX_PER_DAY = 40\nMIN_GAP_ACCOUNT_MIN = 1\n"},
    "token": {INSTAGRAM_PATH: PATCHED_INSTAGRAM + "\nMAX_FAILS = 99\n"},
    "loop": {"autoclip/src/autoclip/loop.py": LOOP_PY.replace("gap = 15", "gap = 1")},
    "size": {f"autoclip/src/autoclip/gen/f{i}.py": f"VALUE_{i} = {i}\n" for i in range(8)},
}


@pytest.mark.parametrize("case", sorted(GUARD_CASES))
def test_a_patch_that_breaks_a_guard_is_rejected_kept_locally_and_never_pushed(fw, case):
    sig = fw.mute()
    before = fw.gw.snapshot()
    (out,) = fw.run(sig, agent=FakeAgent(GUARD_CASES[case]))
    assert out.status == "rejected_guard" and out.pushed == 0 and out.violations
    assert fw.tests.calls == [], "a rejected patch is never tested"
    assert fw.gw.has_ref(f"fix/{sig}"), "the branch is kept locally for inspection"
    assert f"refs/heads/fix/{sig}" not in remote_refs(fw.gw.bare, fw.gw.setup)
    assert not push_calls(fw)
    (a,) = fw.attempts(sig)
    assert a["status"] == "rejected_guard" and json.loads(a["violations"]) == list(out.violations)
    assert sig_row(fw.conn, sig)["status"] == "fix_failed"
    assert not fw.work_dir(sig).exists()
    assert_live_untouched(fw, before)


def test_a_guard_rejection_names_the_violation(fw):
    (out,) = fw.run(fw.mute(), agent=FakeAgent(GUARD_CASES["pacing"]))
    assert any(v.startswith("protected_path:") and "pacing.py" in v for v in out.violations)
    assert any(v.startswith("protected_token:HARD_MAX_PER_DAY:") for v in out.violations)


@pytest.mark.parametrize("agent", [
    FakeAgent(AGENT_EDIT, ok=False, summary="agent exited 1"),
    FakeAgent(AGENT_EDIT, raises=RuntimeError("boom")),
    FakeAgent(AGENT_EDIT, raises=OSError("claude: command not found")),
], ids=["nonzero", "raises", "oserror"])
def test_an_agent_failure_is_an_error_attempt_and_the_signature_is_fix_failed(fw, agent):
    sig = fw.mute()
    before = fw.gw.snapshot()
    (out,) = fw.run(sig, agent=agent)
    assert out.status == "error" and out.pushed == 0
    assert fw.tests.calls == []
    assert fw.attempts(sig)[0]["status"] == "error"
    assert sig_row(fw.conn, sig)["status"] == "fix_failed"
    assert not fw.work_dir(sig).exists()
    assert_live_untouched(fw, before)
    assert not push_calls(fw)


@pytest.mark.parametrize("exc", [subprocess.TimeoutExpired("claude", 1200), TimeoutError("timed out")],
                         ids=["subprocess", "builtin"])
def test_an_agent_timeout_is_an_error_that_says_so(fw, exc):
    sig = fw.mute()
    (out,) = fw.run(sig, agent=FakeAgent(AGENT_EDIT, raises=exc))
    assert out.status == "error"
    assert "agent timeout" in json.dumps(fw.attempts(sig)) + log_and_needs_you(fw) + (out.tests_summary or "")
    assert sig_row(fw.conn, sig)["status"] == "fix_failed"


def test_an_unknown_repo_in_the_bundle_is_an_error_attempt(fw):
    sig = fw.mute()
    for p in {r[0] for r in fw.conn.execute("SELECT path FROM fix_bundles WHERE sig=?", (sig,))}:
        data = read_bundle(p)
        data["source_files"] = [{**data["source_files"][0], "repo": "bogus"}]
        open(p, "w", encoding="utf-8").write(json.dumps(data, indent=2, sort_keys=True) + "\n")
    before = fw.gw.snapshot()
    (out,) = fw.run(sig)
    assert out.status == "error" and fw.agent.calls == []
    assert not push_calls(fw)
    assert_live_untouched(fw, before)


def test_a_signature_without_a_bundle_is_an_error_attempt_not_a_crash(fw):
    insert_signature(fw.conn, "abcdef123456", status="muted", muted_at=NOW)
    before = fw.gw.snapshot()
    (out,) = fw.run("abcdef123456")
    assert out.status == "error" and fw.agent.calls == []
    assert_live_untouched(fw, before)


# ---------------------------------------------------------------------------------------------------------
# push allowlist (AC16)
# ---------------------------------------------------------------------------------------------------------
def test_a_public_origin_remote_is_never_pushed_to(tmp_path, make_env):
    fw = FixWorld(tmp_path, make_env(), remote="origin")
    sig = fw.mute()
    (out,) = fw.run(sig)
    assert out.status == "ready" and out.pushed == 0, "ready locally, just not pushed"
    assert not push_calls(fw)
    assert remote_refs(fw.gw.public, fw.gw.setup) == {} and remote_refs(fw.gw.bare, fw.gw.setup) == {"refs/heads/deploy": fw.gw.base_sha}
    assert fw.attempts(sig)[0]["pushed"] == 0 and fw.gw.has_ref(f"fix/{sig}")


def test_a_remote_named_private_that_points_at_blueturboguy07_is_refused(tmp_path, make_env):
    fw = FixWorld(tmp_path, make_env(), prefixes=["https://github.com/"])
    git(fw.gw.setup, fw.gw.live, "remote", "set-url", "private", "https://github.com/Blueturboguy07/publikclip.git")
    (out,) = fw.run(fw.mute())
    assert out.status == "ready" and out.pushed == 0
    assert not push_calls(fw)


def test_a_missing_remote_means_local_only(tmp_path, make_env):
    fw = FixWorld(tmp_path, make_env())
    git(fw.gw.setup, fw.gw.live, "remote", "remove", "private")
    (out,) = fw.run(fw.mute())
    assert out.status == "ready" and out.pushed == 0 and not push_calls(fw)


def test_a_failing_push_leaves_the_fix_ready_with_pushed_zero(tmp_path, make_env):
    fw = FixWorld(tmp_path, make_env())
    sig = fw.mute()
    git(fw.gw.setup, fw.gw.live, "remote", "set-url", "private", f"file://{fw.gw.tmp}/private-gone.git")
    fw.cfg.settings = fw.gw.settings(prefixes=[f"file://{fw.gw.tmp}/private"])
    (out,) = fw.run(sig)
    assert out.status == "ready" and out.pushed == 0
    assert sig_row(fw.conn, sig)["status"] == "ready" and fw.attempts(sig)[0]["pushed"] == 0
    assert "warn" in all_log_text(fw.cfg).lower() or "push" in all_log_text(fw.cfg).lower()


def test_the_base_branch_is_never_pushed_even_when_the_remote_is_behind(fw):
    sig = fw.mute()
    fw.gw.commit_file(fw.gw.live, "autoclip/README.md", "# local only\n", "unpushed local commit")
    fw.run(sig)
    assert remote_refs(fw.gw.bare, fw.gw.setup)["refs/heads/deploy"] == fw.gw.base_sha
    for c in push_calls(fw):
        assert "deploy" not in c.args and "HEAD" not in c.args


# ---------------------------------------------------------------------------------------------------------
# refusals
# ---------------------------------------------------------------------------------------------------------
def test_it_refuses_inside_the_loop(fw, fixer, monkeypatch):
    sig = fw.mute()
    monkeypatch.setenv("AUTOCLIP_IN_LOOP", "1")
    agent = FakeAgent(AGENT_EDIT)
    with pytest.raises(fixer.FixerRefused):
        fw.run(sig, agent=agent)
    assert agent.calls == [] and fw.attempts(sig) == [] and sig_row(fw.conn, sig)["status"] == "muted"
    assert not fw.gw.has_ref(f"fix/{sig}")


def test_it_refuses_inside_the_loop_even_for_a_dry_run(fw, fixer, monkeypatch):
    fw.mute()
    monkeypatch.setenv("AUTOCLIP_IN_LOOP", "1")
    with pytest.raises(fixer.FixerRefused):
        fw.run(dry_run=True)


def test_it_refuses_when_self_heal_is_disabled(fw, fixer):
    sig = fw.mute()
    fw.cfg.settings = fw.gw.settings(enabled=False)
    with pytest.raises(fixer.FixerRefused):
        fw.run(sig)
    assert fw.attempts(sig) == [] and sig_row(fw.conn, sig)["status"] == "muted"


def held_by_another_process(path):
    """Hold the lock file from a forked child (flock and lockf both), so the test is valid for either mechanism."""
    import contextlib
    import fcntl

    @contextlib.contextmanager
    def cm():
        path.parent.mkdir(parents=True, exist_ok=True)
        r, w = os.pipe()
        r2, w2 = os.pipe()
        pid = os.fork()
        if pid == 0:  # child
            try:
                f = open(path, "a+")
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    pass
                os.write(w, b"1")
                os.read(r2, 1)
            finally:
                os._exit(0)
        os.read(r, 1)
        try:
            yield
        finally:
            os.write(w2, b"1")
            os.waitpid(pid, 0)
            for fd in (r, w, r2, w2):
                os.close(fd)

    return cm()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_it_refuses_while_another_fixer_holds_the_lock_and_works_after_it_is_released(fw, fixer):
    sig = fw.mute()
    lock = fw.env.home / "fixes" / "fixer.lock"
    agent = FakeAgent(AGENT_EDIT)
    with held_by_another_process(lock):
        with pytest.raises(fixer.FixerRefused):
            fw.run(sig, agent=agent)
        assert agent.calls == [] and fw.attempts(sig) == []
    (out,) = fw.run(sig)
    assert out.status == "ready"


def test_a_stale_lock_file_that_nobody_holds_does_not_block(fw):
    sig = fw.mute()
    lock = fw.env.home / "fixes" / "fixer.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("stale\n")
    (out,) = fw.run(sig)
    assert out.status == "ready"


def test_two_runs_in_a_row_both_work(fw):
    a = fw.mute()
    (o1,) = fw.run(a)
    b = fw.mute(exc=autoclip_type_error_other_frame(), start=NOW + timedelta(hours=1))
    (o2,) = fw.run(b)
    assert o1.status == o2.status == "ready"


# ---------------------------------------------------------------------------------------------------------
# candidates
# ---------------------------------------------------------------------------------------------------------
def three_signatures(fw):
    """Muted at NOW-2h (old), NOW (mid), NOW+1h (new). Returns (old, mid, new)."""
    mid = fw.mute()
    old = fw.mute(exc=autoclip_type_error_other_frame(), start=NOW - timedelta(hours=2))
    new = fw.mute(exc=step_error(), start=NOW + timedelta(hours=1), lane="post:youtube")
    return old, mid, new


def test_candidates_are_the_muted_signatures_oldest_first(fw):
    old, mid, new = three_signatures(fw)
    outs = fw.run(limit=3)
    assert [o.sig for o in outs] == [old, mid, new]
    assert all(o.status == "ready" for o in outs)


def test_the_limit_caps_the_candidates(fw):
    old, mid, new = three_signatures(fw)
    outs = fw.run(limit=2)
    assert [o.sig for o in outs] == [old, mid]
    assert sig_row(fw.conn, new)["status"] == "muted" and fw.attempts(new) == []


def test_the_default_limit_is_three(fw):
    three_signatures(fw)
    fourth = fw.mute(message="could not find the Reply button on the inbox", start=NOW + timedelta(hours=2))
    outs = fw.run()
    assert len(outs) == 3 and fourth not in [o.sig for o in outs]


def test_only_muted_and_fix_failed_signatures_are_candidates(fw):
    muted = fw.mute()
    others = {}
    for i, status in enumerate(["open", "fixing", "ready", "needs_owner", "promoted", "pending_verify", "verified"]):
        insert_signature(fw.conn, f"00000000000{i}", status=status, muted_at=NOW)
        others[f"00000000000{i}"] = status
    insert_signature(fw.conn, "ffffffffffff", status="fix_failed", muted_at=NOW + timedelta(hours=3))
    outs = fw.run(limit=10)
    assert muted in [o.sig for o in outs]
    assert not set(others) & {o.sig for o in outs}
    for s, status in others.items():
        assert sig_row(fw.conn, s)["status"] == status


def test_a_signature_in_another_status_is_not_run_by_id(fw):
    insert_signature(fw.conn, "abcabcabcabc", status="open")
    try:
        out = fw.run("abcabcabcabc")
    except (KeyError, ValueError):
        out = []
    assert out == [] and fw.agent.calls == [] and sig_row(fw.conn, "abcabcabcabc")["status"] == "open"


def test_a_dry_run_changes_nothing(fw):
    sig = fw.mute()
    before = fw.gw.snapshot()
    refs = remote_refs(fw.gw.bare, fw.gw.setup)
    fw.run(sig, dry_run=True)
    assert fw.agent.calls == [] and fw.tests.calls == []
    assert fw.attempts(sig) == [] and sig_row(fw.conn, sig)["status"] == "muted"
    assert not fw.gw.has_ref(f"fix/{sig}") and not fw.work_dir(sig).exists()
    assert fw.gw.snapshot() == before and remote_refs(fw.gw.bare, fw.gw.setup) == refs
    assert not push_calls(fw)


# ---------------------------------------------------------------------------------------------------------
# attempt limits and cycles
# ---------------------------------------------------------------------------------------------------------
def test_after_max_fix_attempts_the_signature_needs_the_owner(fw):
    sig = fw.mute()
    fw.run(sig, agent=FakeAgent({}))
    assert sig_row(fw.conn, sig)["status"] == "fix_failed"
    fw.run(sig, agent=FakeAgent({}))
    third = FakeAgent(AGENT_EDIT)
    fw.run(agent=third)
    assert sig_row(fw.conn, sig)["status"] == "needs_owner"
    assert len(fw.attempts(sig)) == 2 and third.calls == [], "the third run tried nothing"
    assert fw.run(limit=5) == [], "needs_owner is not a candidate any more"


def test_a_fix_failed_signature_is_retried_by_the_default_candidates(fw):
    sig = fw.mute()
    fw.run(sig, agent=FakeAgent({}))
    (out,) = fw.run()
    assert out.sig == sig and out.status == "ready"
    assert [a["status"] for a in fw.attempts(sig)] == ["no_patch", "ready"]


def test_max_fix_attempts_is_a_setting(tmp_path, make_env):
    fw = FixWorld(tmp_path, make_env(), max_fix_attempts=1)
    sig = fw.mute()
    fw.run(sig, agent=FakeAgent({}))
    later = FakeAgent(AGENT_EDIT)
    fw.run(agent=later)
    assert sig_row(fw.conn, sig)["status"] == "needs_owner" and len(fw.attempts(sig)) == 1 and later.calls == []


def test_a_later_cycle_has_its_own_branch_and_its_own_attempt_budget(fw):
    sig = fw.mute()
    for _ in (1, 2):
        fw.conn.execute(
            "INSERT INTO fix_attempts(sig,cycle,bundle_id,repo,branch,base_sha,head_sha,agent,started_at,finished_at,status,"
            "tests_passed,tests_summary,diff_stat,violations,pushed,log_path) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sig, 1, None, "autoclip", f"fix/{sig}", fw.gw.base_sha, None, "claude", NOW.isoformat(), NOW.isoformat(),
             "tests_failed", 0, "1 failed", "", "[]", 0, None))
    fw.conn.commit()
    set_status(fw.conn, sig, "fix_failed", cycle=2)
    (out,) = fw.run(sig)
    assert out.status == "ready" and out.branch == f"fix/{sig}-c2"
    assert fw.gw.has_ref(f"fix/{sig}-c2")
    assert fw.attempts(sig)[-1]["cycle"] == 2


# ---------------------------------------------------------------------------------------------------------
# refreshing a ready fix onto a moved base
# ---------------------------------------------------------------------------------------------------------
def test_a_ready_fix_is_refreshed_onto_a_moved_base_and_the_old_attempt_is_kept(fw):
    sig, first = fw.ready()
    old_row = fw.attempts(sig)[0]
    moved = fw.gw.commit_file(fw.gw.live, "autoclip/src/autoclip/post/youtube.py", "def upload():\n    return 'yt v2'\n", "base moved")
    before = fw.gw.snapshot()
    (out,) = fw.run(sig)
    assert out.status == "ready" and out.base_sha == moved and out.head_sha != first.head_sha
    rows = fw.attempts(sig)
    assert len(rows) == 2 and rows[0] == old_row and rows[1]["base_sha"] == moved
    assert fw.gw.rev(f"fix/{sig}") == out.head_sha
    assert sig_row(fw.conn, sig)["status"] == "ready"
    assert fw.gw.snapshot() == before
    assert not [c for c in live_calls(fw) if c.verb in FORBIDDEN_ON_LIVE]
    for c in push_calls(fw):
        assert not set(c.args) & FORCE_FLAGS and not any(a.startswith("+") for a in c.args)


def test_a_stale_work_directory_from_a_crashed_run_is_cleared(fw):
    sig = fw.mute()
    stale = fw.work_dir(sig)
    stale.mkdir(parents=True)
    (stale / "junk.txt").write_text("from an earlier crashed run\n")
    (out,) = fw.run(sig)
    assert out.status == "ready" and not stale.exists()
