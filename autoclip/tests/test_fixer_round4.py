"""Round 4 of blind testing: bundle asset paths, cross-machine pickup, terminal control characters and the JSON
shape of `fixes run --json` (SELF_IMPROVE.md 4.5, 4.9, 4.12, 4.16 and Amendment 2).

* `page_html` and `screenshot` are confined to the bundle's own asset folder. An import of a bundle whose asset
  path escapes (../accounts.yaml, ../state.db, an absolute path, a symlink) is rejected. A row planted straight
  into the database never makes the fixer copy those files into the agent's work directory.
* A fix promoted on clone A reaches clone B through the remote: B imports the bundle, syncs, and the `[sig <id>]`
  commit in HEAD unmutes the lane even though B has no promotion row.
* Stored error text never reaches the terminal with control characters.
* `fixes run --json` prints one JSON list.
Real git on temp repos and temp bare remotes only.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import time
from datetime import timedelta
from pathlib import Path

import pytest

from selfimprovekit import NOW, FakeAgent, FixWorld, RealGit, all_log_text, git, sig_row
from test_fixer_promote import PNG, captured_with_assets, move_to_another_machine, promote

SENTINEL = "SENTINEL-outside-the-bundle-0xC0FFEE-do-not-copy"


@pytest.fixture
def fixer():
    return importlib.import_module("autoclip.fixer")


@pytest.fixture
def selfheal():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def fw(tmp_path, make_env):
    return FixWorld(tmp_path, make_env())


def cli3(env, capsys, *args):
    from autoclip import cli as climod

    try:
        code = climod.main(["--home", str(env.home), *args])
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr()
    return (0 if code is None else code), out.out, out.err


# ---------------------------------------------------------------------------------------------------------
# asset paths: import
# ---------------------------------------------------------------------------------------------------------
def plant_outside_files(tmp_path):
    """Sentinel files where a naive importer would look: next to the incoming bundle's parent and in the home."""
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text(SENTINEL, encoding="utf-8")
    for name in ("accounts.yaml", "state.db"):
        (tmp_path / name).write_text(SENTINEL, encoding="utf-8")  # what "../<name>" is from incoming/<id>.json
    return secret


def edit_bundle(path: Path, **fields) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(fields)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def home_secret_markers(env) -> list[bytes]:
    out = [(env.home / "accounts.yaml").read_bytes()]
    return out


def leaked_into(root: Path, env) -> list[str]:
    """Files under `root` that hold a copy of something outside the bundle: the sentinel, accounts.yaml or a sqlite db."""
    markers = home_secret_markers(env)
    bad = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or ".git" in p.relative_to(root).parts:
            continue
        data = p.read_bytes()
        if SENTINEL.encode() in data or data.startswith(b"SQLite format 3") or data in markers:
            bad.append(str(p.relative_to(root)))
    return bad


ESCAPES = [
    ("page_html", "../accounts.yaml"), ("page_html", "../state.db"),
    ("screenshot", "../accounts.yaml"), ("screenshot", "../state.db"),
    ("page_html", "{bid}/../../accounts.yaml"), ("screenshot", "{bid}/../../state.db"),
    ("page_html", "{abs}"), ("screenshot", "{abs}"),
]


@pytest.mark.parametrize("field, value", ESCAPES)
def test_importing_a_bundle_with_an_escaping_asset_path_is_rejected(fw, fixer, tmp_path, capsys, field, value):
    sig, paths = captured_with_assets(fw, tmp_path)
    incoming = move_to_another_machine(fw, tmp_path, paths)
    secret = plant_outside_files(tmp_path)
    bundle = incoming / paths[-1].name
    edit_bundle(bundle, **{field: value.format(bid=bundle.stem, abs=str(secret))})
    assert fixer.import_bundle(fw.conn, fw.cfg, bundle) == []
    assert sig_row(fw.conn, sig) is None
    assert fw.conn.execute("SELECT COUNT(*) FROM fix_bundles").fetchone()[0] == 0
    assert leaked_into(fw.env.home / "fixes", fw.env) == []
    code, _out, _err = cli3(fw.env, capsys, "fixes", "import", str(bundle))
    assert code == 1, "the CLI says nothing valid was imported"
    assert sig_row(fw.conn, sig) is None


@pytest.mark.parametrize("field, asset", [("page_html", "page.html"), ("screenshot", "screenshot.png")])
def test_importing_a_bundle_whose_asset_is_a_symlink_is_rejected(fw, fixer, tmp_path, field, asset):
    sig, paths = captured_with_assets(fw, tmp_path)
    incoming = move_to_another_machine(fw, tmp_path, paths)
    secret = plant_outside_files(tmp_path)
    link = incoming / paths[-1].stem / asset
    link.unlink()
    try:
        os.symlink(secret, link)
    except OSError:
        pytest.skip("symlinks are not available here")
    assert fixer.import_bundle(fw.conn, fw.cfg, incoming / paths[-1].name) == []
    assert sig_row(fw.conn, sig) is None
    assert leaked_into(fw.env.home / "fixes", fw.env) == []


def test_a_bundle_with_honest_assets_is_still_imported(fw, fixer, tmp_path):
    """Control: the confinement check must not reject the normal layout."""
    sig, paths = captured_with_assets(fw, tmp_path)
    incoming = move_to_another_machine(fw, tmp_path, paths)
    plant_outside_files(tmp_path)
    assert fixer.import_bundle(fw.conn, fw.cfg, incoming / paths[-1].name) == [sig]


def test_a_folder_import_skips_the_escaping_bundle_and_keeps_the_honest_one(fw, fixer, tmp_path):
    sig, paths = captured_with_assets(fw, tmp_path)
    other = fw.mute(message="could not find the Reply button on the inbox", start=NOW + timedelta(hours=5))
    bundles = [Path(r[0]) for r in fw.conn.execute("SELECT path FROM fix_bundles WHERE sig=?", (other,))]
    incoming = move_to_another_machine(fw, tmp_path, paths + bundles)
    plant_outside_files(tmp_path)
    bad = next(p for p in incoming.glob("*.json") if json.loads(p.read_text())["signature"] == other)
    edit_bundle(bad, page_html="../accounts.yaml")
    assert set(fixer.import_bundle(fw.conn, fw.cfg, incoming)) == {sig}
    assert sig_row(fw.conn, other) is None
    assert leaked_into(fw.env.home / "fixes", fw.env) == []


# ---------------------------------------------------------------------------------------------------------
# asset paths: planted in the database, then `fixes run`
# ---------------------------------------------------------------------------------------------------------
class ProbeAgent(FakeAgent):
    """Looks at the work directory the moment the agent is started."""

    def __init__(self, env, outside: Path):
        super().__init__({})
        self.env, self.outside = env, outside
        self.leaks: list[str] = []
        self.names: list[str] = []  # what sits in the asset folder or is named like an asset

    def run(self, prompt, cwd, timeout_s, env):
        cwd = Path(cwd)
        self.leaks = leaked_into(cwd, self.env)
        self.names = sorted(str(p.relative_to(cwd)) for p in cwd.rglob("*")
                            if p.is_file() and ".git" not in p.relative_to(cwd).parts
                            and (".fix_assets" in p.relative_to(cwd).parts or p.name in {"page.html", "screenshot.png", "state.db"}))
        self.prompt = prompt
        return super().run(prompt, cwd, timeout_s, env)


PLANTED = ["../accounts.yaml", "../state.db", "{bid}/../../accounts.yaml", "{abs}", "{link}"]


@pytest.mark.parametrize("value", PLANTED)
@pytest.mark.parametrize("field", ["page_html", "screenshot"])
def test_a_planted_escaping_asset_path_is_never_copied_into_the_agent_workdir(fw, fixer, tmp_path, field, value):
    secret = plant_outside_files(tmp_path)
    sig = fw.mute()
    (bid, bpath) = fw.conn.execute("SELECT id, path FROM fix_bundles WHERE sig=?", (sig,)).fetchone()
    assets = fw.env.home / "fixes" / bid
    assets.mkdir(parents=True, exist_ok=True)
    link = f"{bid}/{'page.html' if field == 'page_html' else 'screenshot.png'}"
    if "{link}" in value:
        try:
            os.symlink(secret, fw.env.home / "fixes" / link)
        except OSError:
            pytest.skip("symlinks are not available here")
    edit_bundle(Path(bpath), **{field: value.format(bid=bid, abs=str(secret), link=link)})
    agent = ProbeAgent(fw.env, secret)
    fw.run(sig, agent=agent)  # the run itself must not blow up on the hostile bundle
    assert agent.calls or sig_row(fw.conn, sig)["status"] in {"fix_failed", "needs_owner", "muted"}
    if agent.calls:
        assert agent.leaks == [], f"the work directory holds copies of files outside the bundle: {agent.leaks}"
        assert agent.names == [], f"assets were copied into the work directory: {agent.names}"
        prompt = agent.calls[0]["prompt"]
        for forbidden in (SENTINEL, str(secret), "../accounts.yaml", "../state.db",
                          str(fw.env.home / "accounts.yaml"), str(fw.env.home / "state.db")):
            assert forbidden not in prompt, f"the prompt points the agent at {forbidden}"
    assert (fw.env.home / "accounts.yaml").is_file() and (tmp_path / "outside" / "secret.txt").read_text() == SENTINEL


def test_the_honest_bundle_still_runs_and_the_agent_gets_paths_not_copies(fw, fixer, tmp_path):
    """Control for the test above: the normal layout is not copied either (the prompt gives paths, 4.9 step 3)."""
    ev = tmp_path / "evidence"
    ev.mkdir()
    (ev / "page.html").write_text("<html><body><button>Share</button></body></html>", encoding="utf-8")
    (ev / "screenshot.png").write_bytes(PNG)
    sig = fw.mute(evidence_dir=ev)
    secret = plant_outside_files(tmp_path)
    agent = ProbeAgent(fw.env, secret)
    fw.run(sig, agent=agent)
    assert agent.calls and agent.leaks == []
    assert set(agent.names) <= {".fix_assets/page.html", ".fix_assets/screenshot.png"}, agent.names


# ---------------------------------------------------------------------------------------------------------
# cross-machine pickup
# ---------------------------------------------------------------------------------------------------------
def machine_b(fw, tmp_path, name="machine-b"):
    """A second checkout of the same remote with its own runner, as another computer would have it."""
    clone = fw.gw.clone(name)
    git(fw.gw.setup, clone, "remote", "add", "private", fw.gw.bare_url)  # the remote name the repo settings use
    return clone, RealGit(tmp_path)


def switch_to_machine_b(fw, clone: Path, paths):
    """Copy A's bundle files out, make this home look like machine B's (fresh tables, no bundles) and point the
    repo settings at B's checkout."""
    # In real life machine B imports the bundle minutes or hours after the promotion on A, so the signature there
    # is muted LATER than the fix commit was made. Make that gap real (the commit time has one second resolution).
    time.sleep(1.3)
    incoming = move_to_another_machine(fw, fw.tmp, paths)
    fw.cfg.settings["selfheal"]["repos"]["autoclip"]["root"] = str(clone)
    return incoming


@pytest.mark.parametrize("clone_first", [True, False], ids=["B behind the remote", "B already has the commit"])
def test_a_fix_promoted_on_one_clone_is_picked_up_on_another(fw, fixer, selfheal, tmp_path, clone_first):
    ev = tmp_path / "evidence"
    ev.mkdir()
    (ev / "page.html").write_text("<html><body><button>Share</button></body></html>", encoding="utf-8")
    (ev / "screenshot.png").write_bytes(PNG)
    lane = "post:instagram"
    clone = runner = None
    if clone_first:
        clone, runner = machine_b(fw, tmp_path)
        assert fw.gw.rev("HEAD", clone) == fw.gw.base_sha
    sig = fw.mute(evidence_dir=ev)
    (out,) = fw.run(sig)
    assert out.status == "ready"
    paths = [Path(r[0]) for r in fw.conn.execute("SELECT path FROM fix_bundles WHERE sig=? ORDER BY created_at", (sig,))]
    promote(fw, fixer, sig)  # clone A: merges into the live checkout and pushes to the private remote
    promoted_sha = fw.gw.rev("HEAD")
    assert fw.gw.remote_ref("deploy") == promoted_sha
    if not clone_first:
        clone, runner = machine_b(fw, tmp_path)
    incoming = switch_to_machine_b(fw, clone, paths)

    assert fixer.import_bundle(fw.conn, fw.cfg, incoming / paths[-1].name) == [sig]
    assert sig_row(fw.conn, sig)["status"] == "muted" and selfheal.lane_muted(fw.conn, lane) == sig
    assert fw.conn.execute("SELECT COUNT(*) FROM fix_promotions").fetchone()[0] == 0, "B has no promotion row"

    results = selfheal.sync_repos(fw.cfg, fw.conn, git=runner)
    r = next(x for x in results if x["repo"] == "autoclip")
    assert r["action"] == ("updated" if clone_first else "up_to_date"), r
    assert fw.gw.rev("HEAD", clone) == promoted_sha, "B now sits on the promoted commit"
    assert f"[sig {sig}]" in git(fw.gw.setup, clone, "log", "-1", "--format=%B")
    assert r["picked_up"] == [sig]
    assert sig_row(fw.conn, sig)["status"] == "pending_verify"
    assert selfheal.lane_muted(fw.conn, lane) is None, "the lane is unmuted on machine B"
    assert re.search(rf"self-heal: picked up fix {sig}\b.*lane {lane} unmuted, waiting for a first success",
                     all_log_text(fw.cfg))
    again = next(x for x in selfheal.sync_repos(fw.cfg, fw.conn, git=runner) if x["repo"] == "autoclip")
    assert again["picked_up"] == [] and sig_row(fw.conn, sig)["status"] == "pending_verify"
    selfheal.record_success(fw.conn, lane)
    assert sig_row(fw.conn, sig)["status"] == "verified"
    assert not [c for c in runner.calls if c.verb in {"reset", "stash", "rebase"} or "--force" in c.args]


def test_pickup_on_another_machine_only_unmutes_the_signature_named_in_the_commit(fw, fixer, selfheal, tmp_path):
    clone, runner = machine_b(fw, tmp_path)
    fixed = fw.mute()
    other = fw.mute(message="could not find the Reply button on the inbox", lane="post:youtube",
                    start=NOW + timedelta(hours=5))
    (out,) = fw.run(fixed)
    assert out.status == "ready"
    paths = [Path(r[0]) for r in fw.conn.execute("SELECT path FROM fix_bundles ORDER BY created_at")]
    promote(fw, fixer, fixed)
    incoming = switch_to_machine_b(fw, clone, paths)
    assert set(fixer.import_bundle(fw.conn, fw.cfg, incoming)) == {fixed, other}
    selfheal.sync_repos(fw.cfg, fw.conn, git=runner)
    assert sig_row(fw.conn, fixed)["status"] == "pending_verify"
    assert sig_row(fw.conn, other)["status"] == "muted" and selfheal.lane_muted(fw.conn, "post:youtube") == other


def test_a_signature_whose_commit_never_reached_machine_b_stays_muted(fw, fixer, selfheal, tmp_path):
    clone, runner = machine_b(fw, tmp_path)
    sig = fw.mute()
    (out,) = fw.run(sig)
    paths = [Path(r[0]) for r in fw.conn.execute("SELECT path FROM fix_bundles WHERE sig=?", (sig,))]
    # not promoted: the fix branch exists only on A (and on the remote as fix/<sig>), B's base branch has no [sig ...] commit
    incoming = switch_to_machine_b(fw, clone, paths)
    fixer.import_bundle(fw.conn, fw.cfg, incoming / paths[-1].name)
    results = selfheal.sync_repos(fw.cfg, fw.conn, git=runner)
    assert next(x for x in results if x["repo"] == "autoclip")["picked_up"] == []
    assert sig_row(fw.conn, sig)["status"] == "muted" and selfheal.lane_muted(fw.conn, "post:instagram") == sig


# ---------------------------------------------------------------------------------------------------------
# control characters in stored error text
# ---------------------------------------------------------------------------------------------------------
HOSTILE = "Timeout\x1b[2J\x1b]0;pwned\x07 waiting\rfor\x08\x08 selector \x7f\x9b31m\x85 end\x00z\x1b[31m"
BAD = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # anything but tab and newline


def plant_hostile_text(fw):
    sig, out = fw.ready()
    fw.conn.execute("UPDATE fix_signatures SET error_type=?, error_norm=?, top_frame=?, note=? WHERE sig=?",
                    (HOSTILE, HOSTILE, "post/instagram.py:" + HOSTILE, HOSTILE, sig))
    fw.conn.execute("UPDATE fix_attempts SET tests_summary=?, diff_stat=? WHERE sig=?", (HOSTILE, HOSTILE, sig))
    fw.conn.commit()
    return sig


@pytest.mark.parametrize("args", [("fixes", "list"), ("fixes", "list", "--json"), ("fixes", "list", "--status", "ready"),
                                  ("fixes", "show", "{sig}"), ("fixes", "show", "{sig}", "--json")],
                         ids=lambda a: " ".join(a))
def test_stored_control_characters_never_reach_the_terminal(fw, capsys, args):
    sig = plant_hostile_text(fw)
    code, out, err = cli3(fw.env, capsys, *[a.format(sig=sig) for a in args])
    assert code == 0
    for stream in (out, err):
        found = sorted({hex(ord(c)) for c in BAD.findall(stream)})
        assert not found, f"control characters in the output: {found}"
    assert "Timeout" in out or "--json" in args or sig in out, "the readable part is still shown"


def test_the_readable_text_around_the_control_characters_is_kept(fw, capsys):
    sig = plant_hostile_text(fw)
    _code, out, _err = cli3(fw.env, capsys, "fixes", "list")
    line = next(l for l in out.splitlines() if sig in l)
    assert "Timeout" in line and not BAD.search(line)
    _code, out, _err = cli3(fw.env, capsys, "fixes", "show", sig)
    assert "Timeout" in out and "waiting" in out


# ---------------------------------------------------------------------------------------------------------
# fixes run --json is one JSON list
# ---------------------------------------------------------------------------------------------------------
def fake_outcomes(fixer, *sigs):
    return [fixer.FixOutcome(sig=s, attempt_id=i + 1, status="ready", branch=f"fix/{s}", base_sha="a" * 40,
                             head_sha="b" * 40, tests_summary="412 passed in 91.3s", violations=[], pushed=True)
            for i, s in enumerate(sigs)]


@pytest.mark.parametrize("n", [1, 2, 3])
def test_fixes_run_json_prints_one_list_with_one_object_per_candidate(make_env, fixer, monkeypatch, capsys, n):
    env = make_env()
    sigs = [f"{i:012x}" for i in range(1, n + 1)]
    monkeypatch.setattr(fixer, "run", lambda *a, **k: fake_outcomes(fixer, *sigs))
    code, out, _err = cli3(env, capsys, "fixes", "run", "--json")
    assert code == 0
    data = json.loads(out)  # the whole stdout is ONE document, not one object per line
    assert isinstance(data, list) and [d["sig"] for d in data] == sigs
    for d, o in zip(data, fake_outcomes(fixer, *sigs)):
        assert d["status"] == "ready" and d["branch"] == o.branch and d["pushed"] in (True, 1)


def test_fixes_run_json_with_nothing_to_do_is_an_empty_list(make_env, capsys):
    env = make_env()
    code, out, _err = cli3(env, capsys, "fixes", "run", "--json")
    assert code == 0 and json.loads(out) == []


def test_fixes_run_text_still_prints_one_line_per_candidate(make_env, fixer, monkeypatch, capsys):
    env = make_env()
    monkeypatch.setattr(fixer, "run", lambda *a, **k: fake_outcomes(fixer, "000000000001", "000000000002"))
    code, out, _err = cli3(env, capsys, "fixes", "run")
    lines = [l for l in out.splitlines() if "000000000001" in l or "000000000002" in l]
    assert code == 0 and len(lines) == 2 and all("branch=fix/" in l and "pushed=" in l for l in lines)
