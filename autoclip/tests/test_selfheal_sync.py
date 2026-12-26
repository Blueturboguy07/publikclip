"""selfheal.sync_repos: the pull and the pickup of promoted fixes (SELF_IMPROVE.md 4.12; acceptance 18).

All git work is real git on temp repos and temp bare remotes (no network). The `private` remote of the world points at
a local bare repo whose file:// URL is the allowlisted prefix; a second remote, `origin`, points at another bare repo
that is not allowlisted. Every runner refuses to touch a path outside the test's tmp_path.
"""
from __future__ import annotations

import importlib
import types

import pytest

from selfimprovekit import (EM_DASH, NOW, GitWorld, RealGit, all_log_text, capture_n, git, needs_you_text, set_status,
                            sig_row)

LANE = "post:instagram"
FORBIDDEN_VERBS = {"reset", "stash", "rebase", "checkout", "clean", "switch", "cherry-pick"}


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def world(tmp_path, make_env):
    env = make_env()
    gw = GitWorld(tmp_path)
    env.cfg.settings = gw.settings()
    runner = RealGit(tmp_path)  # what the loop's default runner would be: real git, no special identity
    return gw, env, runner


def autoclip_result(results):
    return next(r for r in results if r["repo"] == "autoclip")


def push_from_dev(gw, rel="autoclip/src/autoclip/post/youtube.py", text="def upload():\n    return 'yt v2'\n", name="dev",
                  msg="upstream fix"):
    dev = gw.clone(name)
    sha = gw.commit_file(dev, rel, text, msg)
    git(gw.setup, dev, "push", "origin", "deploy")
    return sha


# ---------------------------------------------------------------------------------------------------------
# AC 18: the pull
# ---------------------------------------------------------------------------------------------------------
def test_an_up_to_date_checkout_is_left_alone(sh, world):
    gw, env, runner = world
    before = gw.snapshot()
    out = sh.sync_repos(env.cfg, env.conn, git=runner)
    r = autoclip_result(out)
    assert r["action"] == "up_to_date" and r["from_sha"] == r["to_sha"] == gw.base_sha
    assert gw.snapshot() == before


def test_a_repo_that_is_not_a_git_checkout_is_skipped(sh, world):
    gw, env, runner = world
    out = sh.sync_repos(env.cfg, env.conn, git=runner)
    pub = next(r for r in out if r["repo"] == "publikclip")
    assert pub["action"] == "skipped"
    assert set(pub) >= {"repo", "action", "from_sha", "to_sha", "reason", "picked_up"}


def test_a_clean_checkout_is_fast_forwarded_from_the_private_remote(sh, world):
    gw, env, runner = world
    new = push_from_dev(gw)
    out = sh.sync_repos(env.cfg, env.conn, git=runner)
    r = autoclip_result(out)
    assert r["action"] == "updated" and r["from_sha"] == gw.base_sha and r["to_sha"] == new
    assert gw.rev("HEAD") == new
    assert "yt v2" in (gw.live / "autoclip/src/autoclip/post/youtube.py").read_text()
    assert git(gw.setup, gw.live, "rev-list", "--merges", f"{gw.base_sha}..HEAD") == "", "never a merge commit"
    merges = runner.calls_with("merge")
    assert merges and all("--ff-only" in c.args for c in merges)
    assert not {c.verb for c in runner.calls} & FORBIDDEN_VERBS
    assert all("--force" not in c.args and "-f" not in c.args for c in runner.calls)


def test_a_dirty_checkout_is_not_pulled_and_the_owner_is_told(sh, world):
    gw, env, runner = world
    push_from_dev(gw)
    youtube = gw.live / "autoclip/src/autoclip/post/youtube.py"
    youtube.write_text("def upload():\n    return 'half finished local edit'\n")
    before = gw.snapshot()
    r = autoclip_result(sh.sync_repos(env.cfg, env.conn, git=runner))
    assert r["action"] == "skipped" and "local changes" in r["reason"]
    assert gw.snapshot() == before and "half finished local edit" in youtube.read_text()
    assert "not pulling: local changes" in needs_you_text(env.cfg)
    assert not {c.verb for c in runner.calls} & (FORBIDDEN_VERBS | {"merge"})


def test_diverged_histories_are_not_merged_reset_or_stashed(sh, world):
    gw, env, runner = world
    push_from_dev(gw)
    local = gw.commit_file(gw.live, "autoclip/src/autoclip/post/browser.py", "RETRIES = 5\n", "local only work")
    before = gw.snapshot()
    r = autoclip_result(sh.sync_repos(env.cfg, env.conn, git=runner))
    assert r["action"] == "skipped" and "diverged" in r["reason"]
    assert gw.snapshot() == before and gw.rev("HEAD") == local
    assert git(gw.setup, gw.live, "rev-list", "--merges", "--all") == ""
    assert "not pulling: local and remote diverged" in needs_you_text(env.cfg)
    assert not {c.verb for c in runner.calls} & (FORBIDDEN_VERBS | {"merge"})


def test_a_checkout_on_another_branch_is_skipped(sh, world):
    gw, env, runner = world
    push_from_dev(gw)
    git(gw.setup, gw.live, "checkout", "-b", "experiment")
    before = gw.snapshot()
    r = autoclip_result(sh.sync_repos(env.cfg, env.conn, git=runner))
    assert r["action"] == "skipped"
    assert gw.snapshot() == before and before["branch"] == "experiment"


def test_offline_means_an_error_entry_and_the_loop_starts_on_the_current_code(sh, world):
    gw, env, runner = world
    git(gw.setup, gw.live, "remote", "set-url", "private", f"file://{gw.tmp}/private-gone.git")
    env.cfg.settings = gw.settings(prefixes=[f"file://{gw.tmp}/private"])
    before = gw.snapshot()
    out = sh.sync_repos(env.cfg, env.conn, git=runner)
    assert autoclip_result(out)["action"] == "error"
    assert gw.snapshot() == before


def test_a_remote_that_is_not_allowlisted_is_never_fetched(sh, world):
    gw, env, runner = world
    git(gw.setup, gw.live, "remote", "set-url", "private", f"file://{gw.public}")
    before = gw.snapshot()
    r = autoclip_result(sh.sync_repos(env.cfg, env.conn, git=runner))
    assert r["action"] == "skipped"
    assert not runner.calls_with("fetch") and not runner.calls_with("pull") and not runner.calls_with("merge")
    assert gw.snapshot() == before


def test_a_blueturboguy07_remote_is_never_fetched(sh, world):
    gw, env, runner = world
    git(gw.setup, gw.live, "remote", "set-url", "private", "https://github.com/Blueturboguy07/publikclip.git")
    env.cfg.settings = gw.settings(prefixes=["https://github.com/"])
    r = autoclip_result(sh.sync_repos(env.cfg, env.conn, git=runner))
    assert r["action"] == "skipped"
    assert not runner.calls_with("fetch") and not runner.calls_with("merge")


def test_a_missing_remote_is_skipped(sh, world):
    gw, env, runner = world
    git(gw.setup, gw.live, "remote", "remove", "private")
    r = autoclip_result(sh.sync_repos(env.cfg, env.conn, git=runner))
    assert r["action"] == "skipped" and not runner.calls_with("fetch")


@pytest.mark.parametrize("how", ["settings", "env"])
def test_sync_on_start_can_be_switched_off(sh, world, monkeypatch, how):
    gw, env, runner = world
    push_from_dev(gw)
    if how == "settings":
        env.cfg.settings = gw.settings(sync_on_start=False)
    else:
        monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    before = gw.snapshot()
    sh.sync_repos(env.cfg, env.conn, git=runner)
    assert gw.snapshot() == before
    assert not runner.calls_with("fetch") and not runner.calls_with("merge")


def test_sync_repos_never_raises(sh, world):
    gw, env, runner = world
    env.cfg.settings = {"selfheal": {"repos": "this is not a mapping", "private_url_prefixes": 7}}
    out = sh.sync_repos(env.cfg, env.conn, git=runner)
    assert isinstance(out, list)
    out = sh.sync_repos(env.cfg, None, git=runner)
    assert isinstance(out, list)


# ---------------------------------------------------------------------------------------------------------
# pickup of promoted fixes
# ---------------------------------------------------------------------------------------------------------
def _muted_sig(env):
    return capture_n(env.conn, env.cfg, 3, message="could not find the Share button on the Instagram composer")[0].sig


def trailer(sig):
    """The commit message `promote` makes: pickup needs the `[sig <id>]` commit in HEAD (a bare merged_sha is not enough)."""
    return f"fix(post:instagram): TypeError in autoclip/track.py:parse_youtube_views [sig {sig}]"


def _promoted(env, merged_sha, *, status="promoted", sig=None):
    first = types.SimpleNamespace(sig=sig or _muted_sig(env))
    set_status(env.conn, first.sig, status)
    env.conn.execute(
        "INSERT INTO fix_attempts(sig,cycle,bundle_id,repo,branch,base_sha,head_sha,agent,started_at,finished_at,status,"
        "tests_passed,tests_summary,diff_stat,violations,pushed,log_path) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (first.sig, 1, None, "autoclip", f"fix/{first.sig}", "0" * 40, merged_sha, "claude", NOW.isoformat(),
         NOW.isoformat(), "ready", 1, "412 passed", "1 file", "[]", 1, None))
    env.conn.execute("INSERT INTO fix_promotions(sig,attempt_id,repo,base_branch,merged_sha,pushed,promoted_at) VALUES (?,?,?,?,?,?,?)",
                     (first.sig, 1, "autoclip", "deploy", merged_sha, 1, NOW.isoformat()))
    env.conn.commit()
    return first.sig


def promo(env, sig):
    return dict(env.conn.execute("SELECT * FROM fix_promotions WHERE sig=?", (sig,)).fetchone())


def test_a_promoted_fix_is_picked_up_once_it_is_in_the_checkout(sh, world):
    gw, env, runner = world
    sig = _muted_sig(env)
    new = push_from_dev(gw, msg=trailer(sig))
    _promoted(env, new, sig=sig)
    assert sh.lane_muted(env.conn, LANE) == sig, "promoted still holds the lane"
    r = autoclip_result(sh.sync_repos(env.cfg, env.conn, git=runner))
    assert r["action"] == "updated" and r["picked_up"] == [sig]
    p = promo(env, sig)
    assert p["picked_up_at"] and p["picked_up_sha"] == new
    assert sig_row(env.conn, sig)["status"] == "pending_verify"
    assert sh.lane_muted(env.conn, LANE) is None, "the lane is unmuted from pickup"
    assert f"self-heal: picked up fix {sig}, lane {LANE} unmuted, waiting for a first success" in all_log_text(env.cfg)


def test_pickup_happens_once_and_a_first_success_verifies(sh, world):
    gw, env, runner = world
    sig = _muted_sig(env)
    new = push_from_dev(gw, msg=trailer(sig))
    _promoted(env, new, sig=sig)
    sh.sync_repos(env.cfg, env.conn, git=runner)
    first = promo(env, sig)
    again = autoclip_result(sh.sync_repos(env.cfg, env.conn, git=runner))
    assert again["picked_up"] == [] and again["action"] == "up_to_date"
    assert promo(env, sig) == first
    sh.record_success(env.conn, LANE)
    assert sig_row(env.conn, sig)["status"] == "verified"


def test_a_fix_that_is_already_in_the_checkout_is_picked_up(sh, world):
    gw, env, runner = world
    sig = _muted_sig(env)
    merged = gw.commit_file(gw.live, "autoclip/src/autoclip/post/youtube.py", "def upload():\n    return 'yt v3'\n", trailer(sig))
    _promoted(env, merged, sig=sig)  # merged_sha is already an ancestor of HEAD
    r = autoclip_result(sh.sync_repos(env.cfg, env.conn, git=runner))
    assert r["picked_up"] == [sig] and sig_row(env.conn, sig)["status"] == "pending_verify"


def test_a_promotion_whose_commit_is_not_in_the_checkout_stays_waiting(sh, world):
    gw, env, runner = world
    sig = _promoted(env, "9" * 40)
    r = autoclip_result(sh.sync_repos(env.cfg, env.conn, git=runner))
    assert r["picked_up"] == []
    assert promo(env, sig)["picked_up_at"] is None
    assert sig_row(env.conn, sig)["status"] == "promoted" and sh.lane_muted(env.conn, LANE) == sig


def test_without_a_database_the_checkout_still_updates(sh, world):
    gw, env, runner = world
    new = push_from_dev(gw)
    r = autoclip_result(sh.sync_repos(env.cfg, None, git=runner))
    assert r["action"] == "updated" and gw.rev("HEAD") == new and r["picked_up"] == []


def test_sync_output_has_no_em_dash(sh, world):
    gw, env, runner = world
    push_from_dev(gw)
    youtube = gw.live / "autoclip/src/autoclip/post/youtube.py"
    youtube.write_text("dirty\n")
    out = sh.sync_repos(env.cfg, env.conn, git=runner)
    assert EM_DASH not in str(out) and EM_DASH not in needs_you_text(env.cfg) and EM_DASH not in all_log_text(env.cfg)
