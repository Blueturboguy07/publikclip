"""fixer.promote, fixer.import_bundle and the `autoclip fixes ...` CLI (SELF_IMPROVE.md 4.12, 4.16; acceptance 17, 18).

Real git on temp repos and a temp bare remote. Every refusal test compares a full snapshot of the live checkout
(HEAD, index, every file, branch, deploy ref) and of the remote before and after.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import shutil
from datetime import timedelta
from pathlib import Path

import pytest

from selfimprovekit import (EM_DASH, NOW, PATCHED_INSTAGRAM, FixWorld, all_log_text, git, insert_signature,
                            needs_you_text, set_status, sig_row)

FORCE_FLAGS = {"--force", "-f", "--force-with-lease", "--mirror", "--delete", "-d", "--prune"}


@pytest.fixture
def fixer():
    return importlib.import_module("autoclip.fixer")


@pytest.fixture
def selfheal():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def fw(tmp_path, make_env):
    return FixWorld(tmp_path, make_env())


def remote_refs(fw):
    out = git(fw.gw.setup, fw.gw.bare, "for-each-ref", "--format=%(refname) %(objectname)")
    return dict(line.split(" ", 1) for line in out.splitlines() if line)


def promote(fw, fixer, sig, **kw):
    return fixer.promote(fw.conn, fw.cfg, sig, git=fw.git, now=fw.now + timedelta(hours=1), **kw)


def promotions(fw):
    return [dict(r) for r in fw.conn.execute("SELECT * FROM fix_promotions ORDER BY id")]


def refuse(fw, fixer, sig, *, push=True, expect=None):
    """promote must raise PromoteRefused and change nothing: not the repo, not the remote, not the database."""
    snap, refs = fw.gw.snapshot(), remote_refs(fw)
    status = sig_row(fw.conn, sig)["status"]
    n_calls = len(fw.git.calls)
    with pytest.raises(fixer.PromoteRefused) as info:
        promote(fw, fixer, sig, push=push)
    assert fw.gw.snapshot() == snap and remote_refs(fw) == refs
    assert sig_row(fw.conn, sig)["status"] == status and promotions(fw) == []
    assert not [c for c in fw.git.calls[n_calls:] if c.verb in {"merge", "push"}]
    if expect:
        assert expect in str(info.value), str(info.value)
    assert EM_DASH not in str(info.value)
    return info.value


# ---------------------------------------------------------------------------------------------------------
# the happy path (AC17)
# ---------------------------------------------------------------------------------------------------------
def test_promote_fast_forwards_the_base_branch_and_pushes_it(fw, fixer):
    sig, out = fw.ready()
    n = len(fw.git.calls)
    promote(fw, fixer, sig)
    assert fw.gw.rev("deploy") == out.head_sha and fw.gw.rev("HEAD") == out.head_sha
    assert git(fw.gw.setup, fw.gw.live, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:] == [fw.gw.base_sha], \
        "fast forward: the fix commit sits directly on the old base, no merge commit"
    assert (fw.gw.live / "autoclip/src/autoclip/post/instagram.py").read_text() == PATCHED_INSTAGRAM
    assert git(fw.gw.setup, fw.gw.live, "status", "--porcelain") == ""
    merges = [c for c in fw.git.calls[n:] if c.verb == "merge"]
    assert len(merges) == 1 and "--ff-only" in merges[0].args and out.branch in merges[0].args
    assert "--no-ff" not in merges[0].args and "--squash" not in merges[0].args
    refs = remote_refs(fw)
    assert refs["refs/heads/deploy"] == out.head_sha
    pushes = [c for c in fw.git.calls[n:] if c.verb == "push"]
    assert len(pushes) == 1 and "private" in pushes[0].args and any(a in ("deploy", "deploy:deploy") for a in pushes[0].args)
    assert not set(pushes[0].args) & FORCE_FLAGS and not any(a.startswith("+") for a in pushes[0].args)


def test_promote_records_the_promotion_and_moves_the_signature(fw, fixer):
    sig, out = fw.ready()
    promote(fw, fixer, sig)
    (p,) = promotions(fw)
    assert p["sig"] == sig and p["attempt_id"] == out.attempt_id and p["repo"] == "autoclip"
    assert p["base_branch"] == "deploy" and p["merged_sha"] == out.head_sha and p["pushed"] == 1
    assert p["promoted_at"] and p["picked_up_at"] is None and p["picked_up_sha"] is None and p["verified_at"] is None
    assert sig_row(fw.conn, sig)["status"] == "promoted"


def test_the_lane_stays_muted_until_pickup(fw, fixer, selfheal):
    sig, _ = fw.ready()
    promote(fw, fixer, sig)
    assert selfheal.lane_muted(fw.conn, "post:instagram") == sig


def test_no_push_merges_locally_only(fw, fixer):
    sig, out = fw.ready()
    n = len(fw.git.calls)
    refs = remote_refs(fw)
    promote(fw, fixer, sig, push=False)
    assert fw.gw.rev("deploy") == out.head_sha
    assert not [c for c in fw.git.calls[n:] if c.verb == "push"]
    assert remote_refs(fw) == refs
    (p,) = promotions(fw)
    assert p["pushed"] == 0 and sig_row(fw.conn, sig)["status"] == "promoted"


def test_promote_never_deletes_branches(fw, fixer):
    sig, out = fw.ready()
    promote(fw, fixer, sig)
    assert fw.gw.has_ref(f"fix/{sig}") and f"refs/heads/fix/{sig}" in remote_refs(fw)
    assert not [c for c in fw.git.calls if c.verb == "branch" and ("-d" in c.args or "-D" in c.args)]


def test_promote_output_has_no_em_dash(fw, fixer):
    sig, _ = fw.ready()
    promote(fw, fixer, sig)
    assert EM_DASH not in all_log_text(fw.cfg) + needs_you_text(fw.cfg)


# ---------------------------------------------------------------------------------------------------------
# every refusal leaves everything untouched
# ---------------------------------------------------------------------------------------------------------
def test_a_signature_that_is_not_ready_is_refused(fw, fixer):
    sig = fw.mute()
    refuse(fw, fixer, sig, expect="not ready")


@pytest.mark.parametrize("status", ["fix_failed", "needs_owner", "fixing", "open", "pending_verify", "verified", "regressed"])
def test_no_other_status_can_be_promoted(fw, fixer, status):
    sig, _ = fw.ready()
    set_status(fw.conn, sig, status)
    refuse(fw, fixer, sig)


def test_a_second_promote_is_refused(fw, fixer):
    sig, out = fw.ready()
    promote(fw, fixer, sig)
    snap, refs, rows = fw.gw.snapshot(), remote_refs(fw), promotions(fw)
    with pytest.raises(fixer.PromoteRefused) as info:
        promote(fw, fixer, sig)
    assert "not ready" in str(info.value)
    assert fw.gw.snapshot() == snap and remote_refs(fw) == refs and promotions(fw) == rows


def test_a_ready_signature_whose_latest_attempt_is_not_ready_is_refused(fw, fixer):
    sig, out = fw.ready()
    fw.conn.execute("UPDATE fix_attempts SET status='tests_failed' WHERE id=?", (out.attempt_id,))
    fw.conn.commit()
    refuse(fw, fixer, sig)


def test_a_branch_that_moved_since_the_tests_passed_is_refused(fw, fixer):
    sig, out = fw.ready()
    tree = git(fw.gw.setup, fw.gw.live, "rev-parse", f"{out.head_sha}^{{tree}}")
    sneaky = git(fw.gw.setup, fw.gw.live, "commit-tree", tree, "-p", out.head_sha, "-m", "added after the tests")
    git(fw.gw.setup, fw.gw.live, "update-ref", f"refs/heads/{out.branch}", sneaky)
    refuse(fw, fixer, sig, expect="branch moved")


def test_a_dirty_live_checkout_is_refused(fw, fixer):
    sig, _ = fw.ready()
    (fw.gw.live / "autoclip/src/autoclip/post/youtube.py").write_text("def upload():\n    return 'edited by hand'\n")
    refuse(fw, fixer, sig)
    assert "edited by hand" in (fw.gw.live / "autoclip/src/autoclip/post/youtube.py").read_text()


def test_an_untracked_file_in_the_live_checkout_is_refused(fw, fixer):
    sig, _ = fw.ready()
    (fw.gw.live / "scratch.txt").write_text("notes\n")
    refuse(fw, fixer, sig)
    assert (fw.gw.live / "scratch.txt").exists()


def test_a_staged_change_in_the_live_checkout_is_refused(fw, fixer):
    sig, _ = fw.ready()
    (fw.gw.live / "autoclip/README.md").write_text("# staged\n")
    git(fw.gw.setup, fw.gw.live, "add", "autoclip/README.md")
    refuse(fw, fixer, sig)


def test_a_live_checkout_on_another_branch_is_refused(fw, fixer):
    sig, _ = fw.ready()
    git(fw.gw.setup, fw.gw.live, "checkout", "-b", "experiment")
    refuse(fw, fixer, sig)
    assert git(fw.gw.setup, fw.gw.live, "rev-parse", "--abbrev-ref", "HEAD") == "experiment"


def test_a_base_that_moved_is_refused_with_the_refresh_hint(fw, fixer):
    sig, _ = fw.ready()
    fw.gw.commit_file(fw.gw.live, "autoclip/src/autoclip/post/youtube.py", "def upload():\n    return 'yt v2'\n", "base moved")
    refuse(fw, fixer, sig, expect=f"base moved; run: autoclip fixes run --sig {sig}")


def test_the_branch_moved_hint_names_the_refresh_command(fw, fixer):
    sig, out = fw.ready()
    tree = git(fw.gw.setup, fw.gw.live, "rev-parse", f"{out.head_sha}^{{tree}}")
    other = git(fw.gw.setup, fw.gw.live, "commit-tree", tree, "-p", out.head_sha, "-m", "x")
    git(fw.gw.setup, fw.gw.live, "update-ref", f"refs/heads/{out.branch}", other)
    refuse(fw, fixer, sig, expect=f"autoclip fixes run --sig {sig}")


def test_a_non_allowlisted_remote_refuses_the_push_before_anything_is_merged(fw, fixer):
    sig, _ = fw.ready()
    fw.cfg.settings = fw.gw.settings(remote="origin")
    refuse(fw, fixer, sig, push=True)


def test_a_blueturboguy07_remote_refuses_the_push_before_anything_is_merged(tmp_path, make_env, fixer):
    fw = FixWorld(tmp_path, make_env(), prefixes=["https://github.com/"])
    sig, _ = fw.ready()
    git(fw.gw.setup, fw.gw.live, "remote", "set-url", "private", "https://github.com/Blueturboguy07/publikclip.git")
    refuse(fw, fixer, sig, push=True)


def test_with_no_push_a_non_allowlisted_remote_does_not_matter(fw, fixer):
    sig, out = fw.ready()
    fw.cfg.settings = fw.gw.settings(remote="origin")
    promote(fw, fixer, sig, push=False)
    assert fw.gw.rev("deploy") == out.head_sha
    assert git(fw.gw.setup, fw.gw.public, "for-each-ref") == ""


# ---------------------------------------------------------------------------------------------------------
# push failure after a good merge
# ---------------------------------------------------------------------------------------------------------
def test_a_failed_push_after_the_merge_is_recorded_not_hidden(fw, fixer):
    sig, out = fw.ready()
    git(fw.gw.setup, fw.gw.live, "remote", "set-url", "private", f"file://{fw.gw.tmp}/private-gone.git")
    fw.cfg.settings = fw.gw.settings(prefixes=[f"file://{fw.gw.tmp}/private"])
    try:
        promote(fw, fixer, sig, push=True)
    except fixer.PromoteRefused as e:  # the refusal path would have left the repo untouched, which is not what happened
        pytest.fail(f"a push failure after the merge is not a refusal: {e}")
    assert fw.gw.rev("deploy") == out.head_sha, "the merge happened"
    (p,) = promotions(fw)
    assert p["pushed"] == 0 and p["merged_sha"] == out.head_sha
    assert sig_row(fw.conn, sig)["status"] == "promoted"
    assert remote_refs(fw)["refs/heads/deploy"] == fw.gw.base_sha


# ---------------------------------------------------------------------------------------------------------
# end to end: promote, then the loop's sync picks it up (AC17 + AC18)
# ---------------------------------------------------------------------------------------------------------
def test_promote_then_sync_unmutes_the_lane_and_a_first_success_verifies(fw, fixer, selfheal):
    sig, out = fw.ready()
    promote(fw, fixer, sig)
    assert selfheal.lane_muted(fw.conn, "post:instagram") == sig
    results = selfheal.sync_repos(fw.cfg, fw.conn, git=fw.git)
    r = next(x for x in results if x["repo"] == "autoclip")
    assert r["picked_up"] == [sig]
    assert sig_row(fw.conn, sig)["status"] == "pending_verify" and selfheal.lane_muted(fw.conn, "post:instagram") is None
    selfheal.record_success(fw.conn, "post:instagram")
    assert sig_row(fw.conn, sig)["status"] == "verified"


def test_a_second_machine_picks_the_promoted_fix_up_from_the_private_remote(fw, fixer, selfheal):
    """The PC: its own checkout of the private remote, behind by one commit, with the muted lane in its own database."""
    sig, out = fw.ready()
    promote(fw, fixer, sig)
    pc = fw.gw.clone("pc-checkout")
    git(fw.gw.setup, pc, "reset", "--hard", fw.gw.base_sha)
    git(fw.gw.setup, pc, "remote", "rename", "origin", "private")
    pc_cfg_settings = fw.gw.settings()
    pc_cfg_settings["selfheal"]["repos"]["autoclip"]["root"] = str(pc)
    fw.cfg.settings = pc_cfg_settings
    assert fw.gw.rev("HEAD", pc) == fw.gw.base_sha
    results = selfheal.sync_repos(fw.cfg, fw.conn, git=fw.git)
    r = next(x for x in results if x["repo"] == "autoclip")
    assert r["action"] == "updated" and fw.gw.rev("HEAD", pc) == out.head_sha and r["picked_up"] == [sig]
    assert (pc / "autoclip/src/autoclip/post/instagram.py").read_text() == PATCHED_INSTAGRAM


# ---------------------------------------------------------------------------------------------------------
# import_bundle: Mac runs the fixer, the PC runs the loop
# ---------------------------------------------------------------------------------------------------------
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def captured_with_assets(fw, tmp_path):
    ev = tmp_path / "evidence"
    ev.mkdir()
    (ev / "page.html").write_text("<html><body><button>Share</button></body></html>", encoding="utf-8")
    (ev / "screenshot.png").write_bytes(PNG)
    sig = fw.mute(evidence_dir=ev)
    paths = [Path(r[0]) for r in fw.conn.execute("SELECT path FROM fix_bundles WHERE sig=? ORDER BY created_at", (sig,))]
    return sig, paths


def move_to_another_machine(fw, tmp_path, paths):
    """Copy the bundle files out, then make this home look like a fresh machine (no bundles, empty tables)."""
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    for p in paths:
        shutil.copy(p, incoming / p.name)
        if (p.parent / p.stem).is_dir():
            shutil.copytree(p.parent / p.stem, incoming / p.stem)
    shutil.rmtree(fw.env.home / "fixes")
    for t in ("fix_signatures", "fix_bundles", "fix_attempts", "fix_promotions"):
        fw.conn.execute(f"DELETE FROM {t}")
    fw.conn.commit()
    return incoming


def db_state(fw):
    rows = {t: [tuple(r) for r in fw.conn.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in ("fix_signatures", "fix_bundles")}
    files = {str(p.relative_to(fw.env.home / "fixes")): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in sorted((fw.env.home / "fixes").rglob("*")) if p.is_file() and "work" not in p.parts}
    return rows, files


def test_an_imported_bundle_registers_a_muted_signature_with_its_assets(fw, fixer, selfheal, tmp_path):
    sig, paths = captured_with_assets(fw, tmp_path)
    incoming = move_to_another_machine(fw, tmp_path, paths)
    assert sig_row(fw.conn, sig) is None
    got = fixer.import_bundle(fw.conn, fw.cfg, incoming / paths[-1].name)
    assert got == [sig]
    assert sig_row(fw.conn, sig)["status"] == "muted" and selfheal.lane_muted(fw.conn, "post:instagram") == sig
    (bid, path) = fw.conn.execute("SELECT id, path FROM fix_bundles WHERE sig=? ORDER BY created_at DESC", (sig,)).fetchone()
    assert Path(path).is_file() and Path(path).parent == fw.env.home / "fixes", "copied into the local fixes folder"
    assert (fw.env.home / "fixes" / bid / "page.html").is_file() and (fw.env.home / "fixes" / bid / "screenshot.png").read_bytes() == PNG


def test_importing_the_same_bundle_twice_changes_nothing(fw, fixer, tmp_path):
    sig, paths = captured_with_assets(fw, tmp_path)
    incoming = move_to_another_machine(fw, tmp_path, paths)
    fixer.import_bundle(fw.conn, fw.cfg, incoming / paths[-1].name)
    first = db_state(fw)
    fixer.import_bundle(fw.conn, fw.cfg, incoming / paths[-1].name)
    assert db_state(fw) == first


def test_importing_a_folder_registers_every_valid_bundle_and_skips_the_rest(fw, fixer, tmp_path):
    sig, paths = captured_with_assets(fw, tmp_path)
    incoming = move_to_another_machine(fw, tmp_path, paths)
    (incoming / "garbage.json").write_text("this is not json {", encoding="utf-8")
    (incoming / "empty.json").write_text("{}", encoding="utf-8")
    (incoming / "notes.txt").write_text("hello", encoding="utf-8")
    got = fixer.import_bundle(fw.conn, fw.cfg, incoming)
    assert set(got) == {sig}
    assert [r[0] for r in fw.conn.execute("SELECT sig FROM fix_signatures")] == [sig]


@pytest.mark.parametrize("content", ["not json at all", "{}", '{"schema": 1}', "[]", "null", ""])
def test_an_invalid_bundle_registers_nothing(fw, fixer, tmp_path, content):
    bad = tmp_path / "bad.json"
    bad.write_text(content, encoding="utf-8")
    assert fixer.import_bundle(fw.conn, fw.cfg, bad) == []
    assert fw.conn.execute("SELECT COUNT(*) FROM fix_signatures").fetchone()[0] == 0
    assert fw.conn.execute("SELECT COUNT(*) FROM fix_bundles").fetchone()[0] == 0


def test_a_missing_path_registers_nothing(fw, fixer, tmp_path):
    assert fixer.import_bundle(fw.conn, fw.cfg, tmp_path / "nope.json") == []


def test_an_imported_signature_can_be_fixed_here(fw, fixer, tmp_path):
    sig, paths = captured_with_assets(fw, tmp_path)
    incoming = move_to_another_machine(fw, tmp_path, paths)
    fixer.import_bundle(fw.conn, fw.cfg, incoming / paths[-1].name)
    (out,) = fw.run(sig)
    assert out.status == "ready" and out.branch == f"fix/{sig}"


# ---------------------------------------------------------------------------------------------------------
# CLI (no git needed)
# ---------------------------------------------------------------------------------------------------------
def cli(env, capsys, *args):
    from autoclip import cli as climod

    try:
        code = climod.main(["--home", str(env.home), *args])
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr()
    return (0 if code is None else code), out.out + out.err


@pytest.fixture
def env2(make_env):
    return make_env()


def test_fixes_list_json_has_every_column_the_newest_first_and_the_latest_attempt(fw, capsys):
    older = fw.mute(start=NOW)
    newer = fw.mute(message="could not find the Reply button on the inbox", start=NOW + timedelta(days=1))
    fw.run(newer)
    code, out = cli(fw.env, capsys, "fixes", "list", "--json")
    assert code == 0
    rows = json.loads(out)
    assert [r["sig"] for r in rows] == [newer, older]
    cols = {"sig", "stage", "lane", "error_type", "error_norm", "top_frame", "classification", "repo", "status", "count",
            "cycle", "first_seen", "last_seen", "muted_at", "bundle_id", "note", "latest_attempt", "bundle_path"}
    assert cols <= set(rows[0])
    assert rows[0]["latest_attempt"]["status"] == "ready" and rows[0]["latest_attempt"]["branch"] == f"fix/{newer}"
    assert set(rows[0]["latest_attempt"]) >= {"status", "branch", "head_sha", "tests_summary", "pushed"}
    assert rows[1]["latest_attempt"] in (None, {})
    assert Path(rows[1]["bundle_path"]).is_file()


def test_fixes_list_filters_by_status_and_prints_one_line_per_signature(fw, capsys):
    a = fw.mute()
    b = fw.mute(message="could not find the Reply button on the inbox", start=NOW + timedelta(hours=3))
    fw.run(b)
    code, out = cli(fw.env, capsys, "fixes", "list", "--status", "ready")
    assert code == 0 and b in out and a not in out
    code, out = cli(fw.env, capsys, "fixes", "list")
    lines = [l for l in out.splitlines() if a in l or b in l]
    assert len(lines) == 2 and all(EM_DASH not in l for l in lines)
    assert "muted" in next(l for l in lines if a in l) and "post:instagram" in next(l for l in lines if a in l)


def test_fixes_show_prints_the_record_but_not_the_traceback_or_log_tail(fw, capsys):
    from selfimprovekit import read_bundle

    fw.cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    (fw.cfg.logs_dir / "post.jsonl").write_text(
        "".join(json.dumps({"ts": NOW.isoformat(), "level": "info", "msg": f"posted clip number {i} to the feed"}) + "\n"
                for i in range(3)), encoding="utf-8")
    sig = fw.mute()
    bundle = read_bundle(fw.conn.execute("SELECT path FROM fix_bundles WHERE sig=?", (sig,)).fetchone()[0])
    frames = [l for l in bundle["traceback"].splitlines() if l.lstrip().startswith("File ")]
    assert frames and bundle["log_tail"], "the bundle really holds a traceback and a log tail"
    code, out = cli(fw.env, capsys, "fixes", "show", sig)
    assert code == 0 and sig in out and "post:instagram" in out and "muted" in out
    assert "Traceback (most recent call last)" not in out
    assert not [f for f in frames if f in out]
    assert not [l for l in bundle["log_tail"] if l in out] and "posted clip number" not in out
    code, js = cli(fw.env, capsys, "fixes", "show", sig, "--json")
    assert code == 0 and json.loads(js)


def test_a_unique_prefix_of_six_characters_is_enough(fw, capsys):
    sig = fw.mute()
    code, out = cli(fw.env, capsys, "fixes", "show", sig[:6])
    assert code == 0 and sig in out


def test_an_unknown_id_exits_one(fw, capsys):
    fw.mute()
    code, out = cli(fw.env, capsys, "fixes", "show", "abcdef")
    assert code == 1 and "error: unknown fix id abcdef" in out


def test_an_ambiguous_id_exits_one_and_lists_the_matches(env2, capsys):
    insert_signature(env2.conn, "abc123000001")
    insert_signature(env2.conn, "abc123000002")
    code, out = cli(env2, capsys, "fixes", "show", "abc123")
    assert code == 1 and "error: ambiguous fix id abc123 (matches abc123000001, abc123000002)" in out


def test_an_id_shorter_than_six_characters_is_refused(env2, capsys):
    insert_signature(env2.conn, "abc123000001")
    code, out = cli(env2, capsys, "fixes", "show", "abc12")
    assert code == 1


def test_fixes_unmute_resets_the_signature(fw, capsys, selfheal):
    sig = fw.mute()
    code, _ = cli(fw.env, capsys, "fixes", "unmute", sig)
    assert code == 0
    row = sig_row(fw.conn, sig)
    assert row["status"] == "open" and row["count"] == 0 and row["muted_at"] is None
    assert selfheal.lane_muted(fw.conn, "post:instagram") is None
    assert cli(fw.env, capsys, "fixes", "unmute", "ffffff")[0] == 1


def test_fixes_run_inside_the_loop_exits_two(env2, capsys, monkeypatch):
    monkeypatch.setenv("AUTOCLIP_IN_LOOP", "1")
    assert cli(env2, capsys, "fixes", "run")[0] == 2


def test_fixes_run_with_nothing_to_do_says_so(env2, capsys):
    code, out = cli(env2, capsys, "fixes", "run")
    assert code == 0 and "no candidates" in out


def test_fixes_promote_of_a_signature_that_is_not_ready_exits_two_and_changes_nothing(fw, capsys):
    sig = fw.mute()
    snap = fw.gw.snapshot()
    code, out = cli(fw.env, capsys, "fixes", "promote", sig)
    assert code == 2 and "not ready" in out
    assert sig_row(fw.conn, sig)["status"] == "muted" and fw.gw.snapshot() == snap


def test_fixes_promote_of_an_unknown_id_exits_one(env2, capsys):
    assert cli(env2, capsys, "fixes", "promote", "abcdef")[0] == 1


def test_fixes_import_registers_a_bundle_and_exits_one_when_nothing_is_valid(fw, fixer, tmp_path, capsys):
    sig, paths = captured_with_assets(fw, tmp_path)
    incoming = move_to_another_machine(fw, tmp_path, paths)
    code, _ = cli(fw.env, capsys, "fixes", "import", str(incoming / paths[-1].name))
    assert code == 0 and sig_row(fw.conn, sig)["status"] == "muted"
    junk = tmp_path / "junk.json"
    junk.write_text("nope", encoding="utf-8")
    assert cli(fw.env, capsys, "fixes", "import", str(junk))[0] == 1
