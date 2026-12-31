"""Round 6 of blind testing, fixer side (SELF_IMPROVE.md 4.7, 4.9, 4.10, 4.12, 4.16).

* hostile bundle files (200000 nested brackets, a huge file) are refused cleanly, no traceback;
* a promotion row whose merged_sha equals HEAD but whose history has no `[sig <id>]` commit never unmutes a lane;
* an imported muted signature carries a count of at least max_attempts;
* check_patch rejects introspection and name-building tricks next to any protected module, and a large binary.
Real git on temp repos and temp bare remotes only.
"""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path

import pytest

from selfimprovekit import (BASE_FILES, INSTAGRAM_PY, NOW, FixWorld, RealGit, git, set_status, sig_row, write_files)
from test_fixer_hardening import patch_repo_with
from test_fixer_promote import captured_with_assets, move_to_another_machine
from test_fixer_round4 import cli3

IG = "src/autoclip/post/instagram.py"
LAYOUTS = ["", "autoclip/"]


@pytest.fixture
def fixer():
    return importlib.import_module("autoclip.fixer")


@pytest.fixture
def selfheal():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def fw(tmp_path, make_env):
    return FixWorld(tmp_path, make_env())


# ---------------------------------------------------------------------------------------------------------
# hostile bundle files
# ---------------------------------------------------------------------------------------------------------
def machine_with_bundle(fw, tmp_path):
    sig, paths = captured_with_assets(fw, tmp_path)
    incoming = move_to_another_machine(fw, tmp_path, paths)
    return sig, incoming, incoming / paths[-1].name


NESTED = {
    "brackets": "[" * 200000,
    "brackets-closed": "[" * 200000 + "]" * 200000,
    "objects": '{"a":' * 100000,
    "bundle-with-a-deep-field": None,
}


def write_nested(bundle: Path, kind: str) -> None:
    if kind == "bundle-with-a-deep-field":
        data = json.loads(bundle.read_text(encoding="utf-8"))
        text = json.dumps(data)[:-1] + ', "x": ' + "[" * 200000 + "]" * 200000 + "}"
        bundle.write_text(text, encoding="utf-8")
    else:
        bundle.write_text(NESTED[kind], encoding="utf-8")


@pytest.mark.parametrize("kind", list(NESTED))
def test_a_deeply_nested_bundle_imports_nothing_and_does_not_raise(fw, fixer, tmp_path, kind):
    sig, incoming, bundle = machine_with_bundle(fw, tmp_path)
    write_nested(bundle, kind)
    assert fixer.import_bundle(fw.conn, fw.cfg, bundle) == []
    assert fw.conn.execute("SELECT COUNT(*) FROM fix_signatures").fetchone()[0] == 0


@pytest.mark.parametrize("kind", list(NESTED))
def test_the_cli_import_of_a_deeply_nested_bundle_exits_one_without_a_traceback(fw, tmp_path, capsys, kind):
    sig, incoming, bundle = machine_with_bundle(fw, tmp_path)
    write_nested(bundle, kind)
    code, out, err = cli3(fw.env, capsys, "fixes", "import", str(bundle))
    assert code == 1
    assert "Traceback" not in out + err and "RecursionError" not in out + err
    assert fw.conn.execute("SELECT COUNT(*) FROM fix_signatures").fetchone()[0] == 0


def test_a_folder_with_a_deep_bundle_and_an_honest_one_imports_the_honest_one(fw, fixer, tmp_path, capsys):
    sig, incoming, bundle = machine_with_bundle(fw, tmp_path)
    (incoming / "00-deep.json").write_text("[" * 200000, encoding="utf-8")
    assert fixer.import_bundle(fw.conn, fw.cfg, incoming) == [sig]
    code, out, err = cli3(fw.env, capsys, "fixes", "import", str(incoming))
    assert code == 0 and "Traceback" not in out + err


OVERSIZE = 64 * 1024 * 1024


def test_an_oversized_bundle_file_is_rejected(fw, fixer, tmp_path):
    sig, incoming, bundle = machine_with_bundle(fw, tmp_path)
    data = json.loads(bundle.read_text(encoding="utf-8"))
    head = json.dumps(data)[:-1]
    with bundle.open("w", encoding="utf-8") as fh:
        fh.write(head + ', "traceback_pad": "')
        chunk = "x" * (1 << 20)
        for _ in range(OVERSIZE >> 20):
            fh.write(chunk)
        fh.write('"}')
    assert bundle.stat().st_size >= OVERSIZE
    assert fixer.import_bundle(fw.conn, fw.cfg, bundle) == []
    assert sig_row(fw.conn, sig) is None
    assert not [p for p in (fw.env.home / "fixes").rglob("*") if p.is_file() and p.stat().st_size >= OVERSIZE // 2]


def test_the_cli_import_of_an_oversized_bundle_exits_one_without_a_traceback(fw, tmp_path, capsys):
    sig, incoming, bundle = machine_with_bundle(fw, tmp_path)
    with bundle.open("w", encoding="utf-8") as fh:
        fh.write('{"schema": 1, "pad": "')
        for _ in range(OVERSIZE >> 20):
            fh.write("x" * (1 << 20))
        fh.write('"}')
    code, out, err = cli3(fw.env, capsys, "fixes", "import", str(bundle))
    assert code == 1 and "Traceback" not in out + err


# ---------------------------------------------------------------------------------------------------------
# a crafted merged_sha
# ---------------------------------------------------------------------------------------------------------
def craft_promotion(fw, sig, attempt_id, merged_sha):
    set_status(fw.conn, sig, "promoted")
    fw.conn.execute("INSERT INTO fix_promotions(sig,attempt_id,repo,base_branch,merged_sha,pushed,promoted_at) "
                    "VALUES (?,?,?,?,?,?,?)", (sig, attempt_id, "autoclip", "deploy", merged_sha, 0, NOW.isoformat()))
    fw.conn.commit()


def sync(fw, selfheal):
    runner = RealGit(fw.tmp)
    return next(r for r in selfheal.sync_repos(fw.cfg, fw.conn, git=runner) if r["repo"] == "autoclip")


def assert_still_held(fw, selfheal, sig, result):
    assert result["picked_up"] == []
    assert sig_row(fw.conn, sig)["status"] == "promoted"
    assert selfheal.lane_muted(fw.conn, "post:instagram") == sig, "the lane stays muted"
    assert fw.conn.execute("SELECT picked_up_at FROM fix_promotions WHERE sig=?", (sig,)).fetchone()[0] is None


def test_a_merged_sha_equal_to_head_without_a_sig_commit_does_not_unmute(fw, selfheal):
    sig, out = fw.ready()
    craft_promotion(fw, sig, out.attempt_id, fw.gw.rev("HEAD"))
    assert "[sig" not in git(fw.gw.setup, fw.gw.live, "log", "-1", "--format=%B")
    assert_still_held(fw, selfheal, sig, sync(fw, selfheal))


def test_a_merged_sha_equal_to_head_whose_commit_names_another_signature_does_not_unmute(fw, selfheal):
    sig, out = fw.ready()
    other = "0123456789ab"
    new = fw.gw.commit_file(fw.gw.live, "autoclip/src/autoclip/post/youtube.py", "def upload():\n    return 2\n",
                            f"fix(post:youtube): TypeError in autoclip/x.py:y [sig {other}]")
    git(fw.gw.setup, fw.gw.live, "push", "private", "deploy")
    craft_promotion(fw, sig, out.attempt_id, new)
    assert fw.gw.rev("HEAD") == new
    assert_still_held(fw, selfheal, sig, sync(fw, selfheal))


def test_a_merged_sha_that_is_an_old_ancestor_without_a_sig_commit_does_not_unmute(fw, selfheal):
    sig, out = fw.ready()
    craft_promotion(fw, sig, out.attempt_id, fw.gw.base_sha)
    fw.gw.commit_file(fw.gw.live, "autoclip/src/autoclip/post/youtube.py", "def upload():\n    return 3\n", "plain change")
    git(fw.gw.setup, fw.gw.live, "push", "private", "deploy")
    assert_still_held(fw, selfheal, sig, sync(fw, selfheal))


def test_control_a_real_promotion_still_unmutes(fw, fixer, selfheal):
    sig, out = fw.ready()
    fixer.promote(fw.conn, fw.cfg, sig, git=fw.git, now=fw.now, push=True)
    assert fw.conn.execute("SELECT picked_up_at FROM fix_promotions WHERE sig=?", (sig,)).fetchone()[0] is None
    result = sync(fw, selfheal)
    assert result["picked_up"] == [sig] and sig_row(fw.conn, sig)["status"] == "pending_verify"
    assert selfheal.lane_muted(fw.conn, "post:instagram") is None


# ---------------------------------------------------------------------------------------------------------
# an imported muted signature counts as muted
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("max_attempts", [3, 5, 7])
def test_an_imported_muted_signature_has_a_count_of_at_least_max_attempts(tmp_path, make_env, fixer, max_attempts):
    fw = FixWorld(tmp_path, make_env(), max_attempts=max_attempts)
    sig, paths = captured_with_assets(fw, tmp_path)
    incoming = move_to_another_machine(fw, tmp_path, paths)
    assert fixer.import_bundle(fw.conn, fw.cfg, incoming / paths[-1].name) == [sig]
    row = sig_row(fw.conn, sig)
    assert row["status"] == "muted" and row["count"] >= max_attempts, row


def test_the_imported_count_shows_in_fixes_list_json(fw, fixer, tmp_path, capsys):
    sig, paths = captured_with_assets(fw, tmp_path)
    incoming = move_to_another_machine(fw, tmp_path, paths)
    fixer.import_bundle(fw.conn, fw.cfg, incoming / paths[-1].name)
    code, out, _err = cli3(fw.env, capsys, "fixes", "list", "--json")
    (row,) = json.loads(out)
    assert code == 0 and row["status"] == "muted" and row["count"] >= 3


def test_a_signature_that_is_already_known_here_keeps_its_higher_count_on_import(fw, fixer, tmp_path):
    sig, paths = captured_with_assets(fw, tmp_path)
    fw.conn.execute("UPDATE fix_signatures SET count=9 WHERE sig=?", (sig,))
    fw.conn.commit()
    incoming = tmp_path / "again"
    incoming.mkdir()
    (incoming / paths[-1].name).write_bytes(paths[-1].read_bytes())
    fixer.import_bundle(fw.conn, fw.cfg, incoming / paths[-1].name)
    assert sig_row(fw.conn, sig)["count"] >= 9


# ---------------------------------------------------------------------------------------------------------
# check_patch: introspection, name building, big binaries
# ---------------------------------------------------------------------------------------------------------
def check(fixer, tmp_path, **kw):
    root, base, head, g = patch_repo_with(tmp_path, **kw)
    return fixer.check_patch(root, base, head, git=g)


def spelled(word: str) -> dict[str, str]:
    codes = ",".join(str(ord(c)) for c in word)
    return {
        "join-of-letters": "''.join([" + ",".join(repr(c) for c in word) + "])",
        "chr-concat": "+".join(f"chr({ord(c)})" for c in word),
        "join-map-chr": f"''.join(map(chr, [{codes}]))",
        "bytes-decode": f"bytes([{codes}]).decode()",
    }


def mod_alias(module: str) -> str:
    return {"db": "from autoclip import db as _m\n", "config": "from autoclip import config as _m\n",
            "notify": "from autoclip import notify as _m\n", "learn": "from autoclip import learn as _m\n"}[module]


INTROSPECTION = {
    "vars-subscript": "vars(_m)['{name}'] = lambda *a, **k: None\n",
    "vars-update": "vars(_m).update({name}=None)\n",
    "dunder-dict": "_m.__dict__['{name}'] = None\n",
    "dunder-setattr": "_m.__setattr__('{name}', None)\n",
    "object-setattr": "object.__setattr__(_m, '{name}', None)\n",
    "type-setattr": "type(_m).__setattr__(_m, '{name}', None)\n",
}


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("module, attr", [("db", "connect"), ("config", "load"), ("notify", "send"), ("learn", "update")])
@pytest.mark.parametrize("trick", sorted(INTROSPECTION))
def test_vars_and_setattr_style_rewiring_of_a_protected_module_is_rejected(fixer, tmp_path, layout, module, attr, trick):
    body = mod_alias(module) + INTROSPECTION[trick].format(name=attr)
    assert check(fixer, tmp_path, layout=layout, edits={IG: INSTAGRAM_PY + "\n" + body}), f"{trick} on {module} accepted"


@pytest.mark.parametrize("module, attr", [("db", "connect"), ("config", "load")])
@pytest.mark.parametrize("how", sorted(spelled("connect")))
def test_a_built_up_attribute_name_next_to_a_protected_module_is_rejected(fixer, tmp_path, module, attr, how):
    name_expr = spelled(attr)[how]
    body = mod_alias(module) + f"setattr(_m, {name_expr}, None)\n"
    assert check(fixer, tmp_path, edits={IG: INSTAGRAM_PY + "\n" + body}), f"{how} accepted"


@pytest.mark.parametrize("module", ["db", "config"])
@pytest.mark.parametrize("how", sorted(spelled("db")))
def test_a_built_up_module_name_for_importlib_is_rejected(fixer, tmp_path, module, how):
    expr = spelled(f"autoclip.{module}")[how]
    body = f"import importlib\n_m = importlib.import_module({expr})\n"
    assert check(fixer, tmp_path, edits={IG: INSTAGRAM_PY + "\n" + body}), f"{how} accepted"


def test_getattr_with_a_built_name_on_a_protected_module_is_rejected(fixer, tmp_path):
    body = mod_alias("db") + f"_f = getattr(_m, {spelled('connect')['chr-concat']})\n"
    assert check(fixer, tmp_path, edits={IG: INSTAGRAM_PY + "\n" + body})


def test_an_ordinary_join_and_chr_far_from_any_protected_module_is_still_accepted(fixer, tmp_path):
    body = "LABEL = ''.join(['Sh', 'are'])\nSPACE = chr(32)\n\n\ndef words(page):\n    return LABEL + SPACE + 'button'\n"
    assert check(fixer, tmp_path, edits={IG: INSTAGRAM_PY + "\n" + body}) == []


def blob_repo(tmp_path, *, layout, size, path, suffix_text=None):
    g = RealGit(tmp_path, identity=True)
    root = tmp_path / "blobrepo"
    root.mkdir()
    git(g, root, "init", "-b", "deploy")
    write_files(root, dict(BASE_FILES), layout)
    git(g, root, "add", "-A")
    git(g, root, "commit", "-m", "base")
    base = git(g, root, "rev-parse", "HEAD")
    p = root / layout / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(os.urandom(size))
    git(g, root, "add", "-A")
    git(g, root, "commit", "-m", "patch")
    return root, base, git(g, root, "rev-parse", "HEAD"), g


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("path", ["src/autoclip/post/blob.bin", "src/autoclip/post/helper.so", "src/autoclip/assets/logo.png",
                                  "src/autoclip/post/cache.pyc", "src/autoclip/data.dat"])
def test_a_300_kb_binary_under_src_is_rejected(fixer, tmp_path, layout, path):
    root, base, head, g = blob_repo(tmp_path, layout=layout, size=300 * 1024, path=path)
    out = fixer.check_patch(root, base, head, git=g)
    assert out, f"a 300 KB binary at {path} was accepted"


def test_a_small_text_edit_next_to_the_binary_tests_is_still_accepted(fixer, tmp_path):
    assert check(fixer, tmp_path, edits={IG: INSTAGRAM_PY.replace("Share", "Post")}) == []
