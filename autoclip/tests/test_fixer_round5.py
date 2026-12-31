"""Round 5 of blind testing: the agent never reaches a non-allowlisted remote, imported bundles cannot inject
into commit messages or prompts or name a repo outside the configured ones, bundle ids that collide keep both
bundles, and bidi controls never reach the terminal (SELF_IMPROVE.md 4.5, 4.9, 4.11, 4.16).
Real git on temp repos and temp bare remotes only.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from selfimprovekit import AGENT_EDIT, GREEN, NOW, FakeAgent, FakeTests, FixWorld, _RealPopen, git, sig_row
from test_fixer_promote import PNG, move_to_another_machine
from test_fixer_round4 import cli3, edit_bundle


@pytest.fixture
def fixer():
    return importlib.import_module("autoclip.fixer")


@pytest.fixture
def fw(tmp_path, make_env):
    return FixWorld(tmp_path, make_env())


# ---------------------------------------------------------------------------------------------------------
# an agent that tries to push to the public remote from its work dir
# ---------------------------------------------------------------------------------------------------------
class PushingAgent(FakeAgent):
    """Applies the normal edit, and first runs git commands the way a real agent subprocess would: in its work
    directory, with exactly the environment it was handed (plus a no-prompt flag)."""

    def __init__(self, commands, edits=AGENT_EDIT):
        super().__init__(edits)
        self.commands = commands
        self.git_results: list[tuple[list[str], int, str]] = []

    def run(self, prompt, cwd, timeout_s, env):
        for args in self.commands:
            proc = _RealPopen(["git", *args], cwd=str(cwd), env={**dict(env), "GIT_TERMINAL_PROMPT": "0"},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            _out, err = proc.communicate(timeout=60)
            self.git_results.append((list(args), proc.returncode, err))
        return super().run(prompt, cwd, timeout_s, env)


def public_refs(fw) -> str:
    return git(fw.gw.setup, fw.gw.public, "for-each-ref", "--format=%(refname) %(objectname)")


def live_remotes(fw) -> str:
    return git(fw.gw.setup, fw.gw.live, "remote", "-v")


def leak_commands(fw):
    url = f"file://{fw.gw.public}"
    return {
        "origin-head-leak": [["push", "origin", "HEAD:refs/heads/leak"]],
        "explicit-public-url": [["push", url, "HEAD:refs/heads/leak"]],
        "new-remote-then-push": [["remote", "add", "sneaky", url], ["push", "sneaky", "HEAD:refs/heads/leak"]],
        "mirror-to-public-url": [["push", "--mirror", url]],
        "origin-all": [["push", "origin", "--all"], ["push", "origin", "--tags"]],
    }


@pytest.mark.parametrize("variant", ["origin-head-leak", "explicit-public-url", "new-remote-then-push",
                                     "mirror-to-public-url", "origin-all"])
def test_an_agent_pushing_to_the_public_remote_gets_nothing_through_and_the_fix_still_proceeds(fw, variant):
    remotes_before = live_remotes(fw)
    sig = fw.mute()
    agent = PushingAgent(leak_commands(fw)[variant])
    (out,) = fw.run(sig, agent=agent)
    assert agent.git_results, "the agent really ran its git commands"
    assert public_refs(fw) == "", f"the public bare repo received refs: {public_refs(fw)!r}"
    assert out.status == "ready", f"the guards pass, so the fix proceeds: {out}"
    assert out.branch == f"fix/{sig}"
    assert fw.gw.remote_ref(f"fix/{sig}") == out.head_sha, "the fixer itself still pushes fix/<sig> to the private remote"
    assert live_remotes(fw) == remotes_before, "the agent changed the live checkout's remotes"


def test_control_the_same_commands_do_reach_a_public_remote_when_nothing_stops_them(fw, tmp_path):
    """Without the fixer's protection the push succeeds: the tests above are not vacuous."""
    clone = fw.gw.clone("plain-clone")
    agent = PushingAgent([["push", f"file://{fw.gw.public}", "HEAD:refs/heads/leak"]], edits={})
    agent.run("p", clone, 60, {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "fakehome")})
    assert "refs/heads/leak" in public_refs(fw)


def test_an_agent_that_pushes_a_non_fix_ref_to_the_private_remote_does_not_make_the_fixer_push_it(fw):
    """The fixer itself only ever pushes fix/<sig>."""
    sig = fw.mute()
    (out,) = fw.run(sig)
    refs = git(fw.gw.setup, fw.gw.bare, "for-each-ref", "--format=%(refname)").splitlines()
    assert sorted(r for r in refs if r != "refs/heads/deploy") == [f"refs/heads/fix/{sig}"]


# ---------------------------------------------------------------------------------------------------------
# injection through imported bundle fields
# ---------------------------------------------------------------------------------------------------------
def captured_bundle_on_machine_b(fw, tmp_path):
    ev = tmp_path / "evidence"
    ev.mkdir()
    (ev / "page.html").write_text("<html><body><button>Share</button></body></html>", encoding="utf-8")
    (ev / "screenshot.png").write_bytes(PNG)
    sig = fw.mute(evidence_dir=ev)
    paths = [Path(r[0]) for r in fw.conn.execute("SELECT path FROM fix_bundles WHERE sig=? ORDER BY created_at", (sig,))]
    incoming = move_to_another_machine(fw, tmp_path, paths)
    return sig, incoming / paths[-1].name


INJECTIONS = {
    "error.type": lambda d: d["error"].update(type="TypeError\nTrailer: evil"),
    "error.type-crlf": lambda d: d["error"].update(type="TypeError\r\nTrailer: evil"),
    "top_frame": lambda d: d.update(top_frame="autoclip/post/instagram.py:_click_share\nTrailer: evil"),
}


def edit_json(path: Path, fn) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    fn(data)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


@pytest.mark.parametrize("field", list(INJECTIONS))
def test_a_newline_in_an_imported_bundle_field_cannot_add_a_trailer_to_the_fix_commit(fw, fixer, tmp_path, field):
    sig, bundle = captured_bundle_on_machine_b(fw, tmp_path)
    edit_json(bundle, INJECTIONS[field])
    registered = fixer.import_bundle(fw.conn, fw.cfg, bundle)
    if registered == []:
        return  # refusing a bundle with control characters in a one-line field is a fine answer
    (out,) = fw.run(registered[0])
    assert out.status == "ready", out
    message = git(fw.gw.setup, fw.gw.live, "log", "-1", "--format=%B", out.branch)
    assert not [l for l in message.splitlines() if l.lstrip().lower().startswith("trailer:")], message
    assert git(fw.gw.setup, fw.gw.live, "log", "-1", "--format=%(trailers:key=Trailer)", out.branch) == ""
    subject = message.splitlines()[0]
    assert f"[sig {registered[0]}]" in subject, "the subject stays one line and ends with the signature"
    prompt = fw.agent.calls[0]["prompt"]
    assert not [l for l in prompt.splitlines() if l.strip().lower().startswith("trailer:")], "raw newline injection in the prompt"
    assert "\nTrailer: evil" not in prompt and "\r\nTrailer: evil" not in prompt


@pytest.mark.parametrize("repo", ["../../etc", "../escape", "/etc", "a/../../b", "autoclip\nTrailer: evil"])
def test_an_imported_source_repo_that_is_not_a_configured_repo_is_rejected_or_ignored(fw, fixer, tmp_path, repo):
    sig, bundle = captured_bundle_on_machine_b(fw, tmp_path)
    edit_json(bundle, lambda d: d["source_files"][0].update(repo=repo))
    registered = fixer.import_bundle(fw.conn, fw.cfg, bundle)
    if registered:
        row = sig_row(fw.conn, registered[0])
        assert row["repo"] in (None, "", "autoclip", "publikclip"), f"the repo column holds {row['repo']!r}"
        fw.run(registered[0])  # whatever happens, nothing outside the configured repos is touched (RealGit refuses it)
    assert not (fw.tmp.parent / "etc").exists() and not (fw.tmp / "etc").exists()


# ---------------------------------------------------------------------------------------------------------
# two signatures whose bundles share an id
# ---------------------------------------------------------------------------------------------------------
MSG_ONE = "could not find the Share button on the first page"
MSG_TWO = "could not find the Reply button on the inbox"


def colliding_incoming(fw, tmp_path):
    """Two bundles of two signatures that carry the same id (as two machines each writing `<ts>-post.json` in the
    same second would), in two folders, each with its own assets. Returns (sig1, sig2, path1, path2, id)."""
    def one(message, marker, name):
        ev = tmp_path / f"ev-{name}"
        ev.mkdir()
        (ev / "page.html").write_text(f"<html><body><p>{marker}</p></body></html>", encoding="utf-8")
        (ev / "screenshot.png").write_bytes(PNG + marker.encode())
        sig = fw.mute(message=message, evidence_dir=ev, start=NOW)
        path = Path(fw.conn.execute("SELECT path FROM fix_bundles WHERE sig=?", (sig,)).fetchone()[0])
        return sig, path

    sig1, p1 = one(MSG_ONE, "MARKER-ONE", "one")
    sig2, p2 = one(MSG_TWO, "MARKER-TWO", "two")
    bid = p1.stem
    out = {}
    for n, (sig, p) in enumerate(((sig1, p1), (sig2, p2)), 1):
        folder = tmp_path / f"machine{n}"
        (folder / bid).mkdir(parents=True)
        shutil.copy(p.parent / p.stem / "page.html", folder / bid / "page.html")
        shutil.copy(p.parent / p.stem / "screenshot.png", folder / bid / "screenshot.png")
        data = json.loads(p.read_text(encoding="utf-8"))
        data.update(id=bid, page_html=f"{bid}/page.html", screenshot=f"{bid}/screenshot.png")
        (folder / f"{bid}.json").write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        out[n] = folder / f"{bid}.json"
    shutil.rmtree(fw.env.home / "fixes")
    for t in ("fix_signatures", "fix_bundles", "fix_attempts", "fix_promotions"):
        fw.conn.execute(f"DELETE FROM {t}")
    fw.conn.commit()
    return sig1, sig2, out[1], out[2], bid


def test_two_imported_bundles_with_the_same_id_are_both_kept(fw, fixer, tmp_path):
    sig1, sig2, f1, f2, bid = colliding_incoming(fw, tmp_path)
    assert fixer.import_bundle(fw.conn, fw.cfg, f1) == [sig1]
    assert fixer.import_bundle(fw.conn, fw.cfg, f2) == [sig2]
    rows = {r["sig"]: dict(r) for r in fw.conn.execute("SELECT * FROM fix_bundles")}
    assert set(rows) == {sig1, sig2}, "one bundle row per signature"
    assert rows[sig1]["id"] != rows[sig2]["id"] and rows[sig1]["path"] != rows[sig2]["path"]
    for sig, marker, message in ((sig1, "MARKER-ONE", MSG_ONE), (sig2, "MARKER-TWO", MSG_TWO)):
        data = json.loads(Path(rows[sig]["path"]).read_text(encoding="utf-8"))
        assert data["signature"] == sig, "the bundle file of each signature is its own"
        assert message.split()[3] in data["error"]["message"]
        page = fw.env.home / "fixes" / data["page_html"]
        assert marker in page.read_text(encoding="utf-8"), "each bundle keeps its own page"
        assert marker.encode() in (fw.env.home / "fixes" / data["screenshot"]).read_bytes()
    assert sig_row(fw.conn, sig1)["status"] == sig_row(fw.conn, sig2)["status"] == "muted"


def test_fixes_run_finds_each_of_two_signatures_that_shared_a_bundle_id(fw, fixer, tmp_path):
    sig1, sig2, f1, f2, bid = colliding_incoming(fw, tmp_path)
    fixer.import_bundle(fw.conn, fw.cfg, f1)
    fixer.import_bundle(fw.conn, fw.cfg, f2)
    for sig, message in ((sig1, MSG_ONE), (sig2, MSG_TWO)):
        (out,) = fw.run(sig, agent=FakeAgent(AGENT_EDIT), tests=FakeTests(GREEN, probe="src/autoclip/post/instagram.py"))
        assert out.status == "ready" and out.branch == f"fix/{sig}"
        prompt = fw.agent.calls[0]["prompt"]
        assert message in prompt, "the prompt is built from this signature's own bundle"
        other = MSG_TWO if sig == sig1 else MSG_ONE
        assert other not in prompt
    attempts = {a["sig"]: a for a in fw.attempts(sig1) + fw.attempts(sig2)}
    assert attempts[sig1]["bundle_id"] != attempts[sig2]["bundle_id"] or attempts[sig1]["bundle_id"] is None


def test_importing_the_second_colliding_bundle_does_not_overwrite_the_first_file(fw, fixer, tmp_path):
    sig1, sig2, f1, f2, bid = colliding_incoming(fw, tmp_path)
    fixer.import_bundle(fw.conn, fw.cfg, f1)
    first_path = Path(fw.conn.execute("SELECT path FROM fix_bundles WHERE sig=?", (sig1,)).fetchone()[0])
    before = first_path.read_bytes()
    fixer.import_bundle(fw.conn, fw.cfg, f2)
    assert first_path.read_bytes() == before and json.loads(before)["signature"] == sig1
    assert fw.conn.execute("SELECT COUNT(*) FROM fix_bundles").fetchone()[0] == 2


# ---------------------------------------------------------------------------------------------------------
# bidi controls
# ---------------------------------------------------------------------------------------------------------
BIDI = "‪‫‬‭‮⁦⁧⁨⁩‎‏؜"
BIDI_RE = re.compile("[" + BIDI + "]")
HOSTILE = f"Timeout ‮elif.txt‬ waiting for ⁦selector⁩ ‏end"


def plant(fw):
    sig, _out = fw.ready()
    fw.conn.execute("UPDATE fix_signatures SET error_type=?, error_norm=?, top_frame=?, note=?, lane=lane WHERE sig=?",
                    (HOSTILE, HOSTILE, "post/instagram.py:" + HOSTILE, HOSTILE, sig))
    fw.conn.execute("UPDATE fix_attempts SET tests_summary=?, diff_stat=? WHERE sig=?", (HOSTILE, HOSTILE, sig))
    fw.conn.commit()
    return sig


@pytest.mark.parametrize("args", [("fixes", "show", "{sig}"), ("fixes", "list"), ("fixes", "list", "--status", "ready")],
                         ids=lambda a: " ".join(a))
def test_bidi_controls_never_reach_the_text_output(fw, capsys, args):
    sig = plant(fw)
    code, out, err = cli3(fw.env, capsys, *[a.format(sig=sig) for a in args])
    assert code == 0
    for stream in (out, err):
        found = sorted({hex(ord(c)) for c in BIDI_RE.findall(stream)})
        assert not found, f"bidi controls in the output: {found}"
    assert "Timeout" in out, "the readable text is kept"


@pytest.mark.parametrize("args", [("fixes", "show", "{sig}", "--json"), ("fixes", "list", "--json")], ids=lambda a: " ".join(a))
def test_bidi_controls_do_not_reach_the_json_output_raw(fw, capsys, args):
    sig = plant(fw)
    code, out, _err = cli3(fw.env, capsys, *[a.format(sig=sig) for a in args])
    assert code == 0 and json.loads(out)
    assert not BIDI_RE.search(out), "raw bidi characters in the JSON text"
