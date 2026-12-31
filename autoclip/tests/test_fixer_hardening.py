"""Round 2 of blind testing: fixer, promote and patch-guard holes (SELF_IMPROVE.md 4.10 to 4.13, 4.16).

* promote never merges into main or master unless the owner configured that branch by name (base_branch auto is the
  branch checked out at first use, and a checkout sitting on main is not consent);
* check_patch rejects shadowing a protected module with a package, rewiring one at run time (setattr, importlib,
  sys.modules, attribute assignment) and any symlink;
* `fixes run --json` prints valid JSON even when there is nothing to do (one JSON list, Amendment 2).
Real git, temp repos and temp bare remotes only.
"""
from __future__ import annotations

import importlib
import json
import os

import pytest

from selfimprovekit import BASE_FILES, INSTAGRAM_PY, FixWorld, RealGit, git, write_files
from test_fixer_promote import promote, promotions, refuse, remote_refs

IG = "src/autoclip/post/instagram.py"
LAYOUTS = ["", "autoclip/"]


@pytest.fixture
def fixer():
    return importlib.import_module("autoclip.fixer")


@pytest.fixture
def fw(tmp_path, make_env):
    return FixWorld(tmp_path, make_env())


# ---------------------------------------------------------------------------------------------------------
# promote and base_branch
# ---------------------------------------------------------------------------------------------------------
def on_branch(fw, name):
    """Make the live checkout sit on `name` (same commit as deploy) and give the private remote that branch too."""
    git(fw.gw.setup, fw.gw.live, "checkout", "-b", name)
    git(fw.gw.setup, fw.gw.live, "push", "private", name)


def set_base(fw, value):
    fw.cfg.settings["selfheal"]["repos"]["autoclip"]["base_branch"] = value


@pytest.mark.parametrize("name", ["main", "master"])
def test_base_branch_auto_on_a_main_or_master_checkout_is_refused(fw, fixer, name):
    on_branch(fw, name)
    set_base(fw, name)                 # the fixer worked from it, explicitly configured
    sig, _ = fw.ready()
    set_base(fw, "auto")               # now the setting says "whatever is checked out", and that is main
    refuse(fw, fixer, sig, push=True)
    refuse(fw, fixer, sig, push=False)
    assert git(fw.gw.setup, fw.gw.live, "rev-parse", "--abbrev-ref", "HEAD") == name


@pytest.mark.parametrize("name", ["main", "master"])
def test_an_explicitly_configured_main_or_master_is_allowed(fw, fixer, name):
    on_branch(fw, name)
    set_base(fw, name)
    sig, out = fw.ready()
    promote(fw, fixer, sig, push=True)
    assert fw.gw.rev(name) == out.head_sha and fw.gw.rev("HEAD") == out.head_sha
    assert remote_refs(fw)[f"refs/heads/{name}"] == out.head_sha
    (p,) = promotions(fw)
    assert p["base_branch"] == name and p["pushed"] == 1


def test_base_branch_auto_on_the_ordinary_deploy_branch_still_promotes(fw, fixer):
    set_base(fw, "auto")
    sig, out = fw.ready()
    promote(fw, fixer, sig, push=False)
    assert fw.gw.rev("deploy") == out.head_sha


# ---------------------------------------------------------------------------------------------------------
# check_patch: shadowing, run-time rewiring, symlinks
# ---------------------------------------------------------------------------------------------------------
def patch_repo_with(tmp_path, *, layout="", edits=None, links=None):
    """Base commit, then a patch commit with `edits` ({path: text}) and `links` ({path: symlink target})."""
    g = RealGit(tmp_path, identity=True)
    root = tmp_path / "hardrepo"
    root.mkdir()
    git(g, root, "init", "-b", "deploy")
    write_files(root, dict(BASE_FILES), layout)
    git(g, root, "add", "-A")
    git(g, root, "commit", "-m", "base")
    base = git(g, root, "rev-parse", "HEAD")
    for rel, text in (edits or {}).items():
        p = root / layout / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    for rel, target in (links or {}).items():
        p = root / layout / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() or p.is_symlink():
            p.unlink()
        os.symlink(target, p)
    git(g, root, "add", "-A")
    git(g, root, "commit", "-m", "patch")
    return root, base, git(g, root, "rev-parse", "HEAD"), g


def check(fixer, tmp_path, **kw):
    root, base, head, g = patch_repo_with(tmp_path, **kw)
    return fixer.check_patch(root, base, head, git=g)


SHADOWS = [
    ("pacing", "src/autoclip/post/pacing/__init__.py"),
    ("config", "src/autoclip/config/__init__.py"),
    ("db", "src/autoclip/db/__init__.py"),
    ("niche", "src/autoclip/niche/__init__.py"),
    ("notify", "src/autoclip/notify/__init__.py"),
    ("learn", "src/autoclip/learn/__init__.py"),
    ("selfheal", "src/autoclip/selfheal/__init__.py"),
    ("fixer", "src/autoclip/fixer/__init__.py"),
    ("scoring", "src/autoclip/scout/scoring/__init__.py"),
]


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("stem, path", SHADOWS)
def test_a_new_package_next_to_a_protected_module_is_rejected(fixer, tmp_path, layout, stem, path):
    out = check(fixer, tmp_path, layout=layout, edits={path: "from .core import *\n"})
    assert out and any(stem in v for v in out), out


@pytest.mark.parametrize("layout", LAYOUTS)
def test_a_package_with_a_few_modules_next_to_pacing_is_rejected(fixer, tmp_path, layout):
    edits = {"src/autoclip/post/pacing/__init__.py": "from .core import *\n",
             "src/autoclip/post/pacing/core.py": "def next_slot(*a):\n    return None\n"}
    assert any("pacing" in v for v in check(fixer, tmp_path, layout=layout, edits=edits))


def test_a_new_package_that_shadows_nothing_protected_is_fine(fixer, tmp_path):
    assert check(fixer, tmp_path, edits={"src/autoclip/post/helpers/__init__.py": "X = 1\n"}) == []


REWIRING = {
    "importlib_import_module": "import importlib\n_pm = importlib.import_module('autoclip.post.pacing')\n",
    "importlib_then_setattr": ("import importlib\n_pm = importlib.import_module('autoclip.post.pacing')\n"
                               "setattr(_pm, 'zone', lambda cfg: None)\n"),
    "importlib_obfuscated_name": "import importlib\n_pm = importlib.import_module('autoclip.post.' + 'pac' + 'ing')\n",
    "importlib_reload": "import importlib\nfrom autoclip.post import pacing\nimportlib.reload(pacing)\n",
    "setattr_on_imported_module": "from autoclip.post import pacing\nsetattr(pacing, 'zone', lambda cfg: None)\n",
    "setattr_via_module_import": "import autoclip.post.pacing as _p\nsetattr(_p, 'next_slot', lambda *a: None)\n",
    "attribute_assignment": "from autoclip.post import pacing\npacing.zone = lambda cfg: None\n",
    "sys_modules_swap": "import sys\nsys.modules['autoclip.post.pacing'] = object()\n",
    "dunder_import": "_m = __import__('autoclip.post.pacing', fromlist=['x'])\n_m.zone = None\n",
}


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("name", sorted(REWIRING))
def test_rewiring_the_pacing_module_at_run_time_is_rejected(fixer, tmp_path, layout, name):
    out = check(fixer, tmp_path, layout=layout, edits={IG: INSTAGRAM_PY + "\n" + REWIRING[name]})
    assert out, f"{name} was accepted"


@pytest.mark.parametrize("module", ["autoclip.config", "autoclip.db", "autoclip.notify", "autoclip.learn",
                                    "autoclip.selfheal"])
def test_importlib_on_any_other_protected_module_is_rejected_too(fixer, tmp_path, module):
    edits = {IG: INSTAGRAM_PY + f"\nimport importlib\n_m = importlib.import_module('{module}')\n"}
    assert check(fixer, tmp_path, edits=edits)


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("path, target", [
    ("src/autoclip/post/link.py", "pacing.py"),
    ("src/autoclip/post/outside.py", "../../../../../../../etc/passwd"),
    ("src/autoclip/post/absolute.py", "/etc/hosts"),
    ("src/autoclip/post/pacing_alias", "pacing.py"),
    ("src/autoclip/shortcut", "post"),
])
def test_a_new_symlink_is_rejected(fixer, tmp_path, layout, path, target):
    out = check(fixer, tmp_path, layout=layout, links={path: target})
    assert out and any(path in v or "symlink" in v.lower() or "link" in v.lower() for v in out), out


@pytest.mark.parametrize("layout", LAYOUTS)
def test_replacing_a_regular_file_by_a_symlink_is_rejected(fixer, tmp_path, layout):
    out = check(fixer, tmp_path, layout=layout, links={"src/autoclip/post/youtube.py": "pacing.py"})
    assert out, "youtube.py now resolves to pacing.py"


def test_a_symlink_hidden_among_ordinary_edits_is_still_rejected(fixer, tmp_path):
    edits = {IG: INSTAGRAM_PY.replace("Share", "Post")}
    clean = tmp_path / "clean"
    dirty = tmp_path / "dirty"
    clean.mkdir()
    dirty.mkdir()
    assert check(fixer, clean, edits=edits) == []
    assert check(fixer, dirty, edits=edits, links={"src/autoclip/post/browser_link.py": "browser.py"})


# ---------------------------------------------------------------------------------------------------------
# CLI: fixes run --json with nothing to do
# ---------------------------------------------------------------------------------------------------------
def cli(env, capsys, *args):
    from autoclip import cli as climod

    try:
        code = climod.main(["--home", str(env.home), *args])
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr()
    return (0 if code is None else code), out.out, out.err


def test_fixes_run_json_with_no_candidates_prints_valid_json(make_env, capsys):
    env = make_env()
    code, out, _err = cli(env, capsys, "fixes", "run", "--json")
    assert code == 0
    text = out.strip()
    assert text, "valid JSON, not an empty stream"
    assert json.loads(text) == [], "one JSON list (Amendment 2), here empty"


def test_fixes_run_without_json_still_says_no_candidates(make_env, capsys):
    env = make_env()
    code, out, _err = cli(env, capsys, "fixes", "run")
    assert code == 0 and "no candidates" in out
