"""Holes a blind tester found in the fixer and promote (SELF_IMPROVE.md 4.10 to 4.12; acceptance 15 to 17).

The push destination is whatever git would really use (pushurl, pushInsteadOf), so a private-looking remote that is
rewritten to a public repo must never receive a push, at the fixer or at promote. check_patch must see a rename as
a removal of the old path plus a new path, so moving a protected file out of its place is as forbidden as editing it.
Real git, temp repos and temp bare remotes only.
"""
from __future__ import annotations

import importlib

import pytest

from selfimprovekit import BASE_FILES, FixWorld, RealGit, git, write_files
from test_fixer_promote import promote, promotions, refuse, remote_refs


@pytest.fixture
def fixer():
    return importlib.import_module("autoclip.fixer")


@pytest.fixture
def fw(tmp_path, make_env):
    return FixWorld(tmp_path, make_env())


def poison_pushurl(fw):
    git(fw.gw.setup, fw.gw.live, "config", "remote.private.pushurl", f"file://{fw.gw.public}")


def poison_pushinsteadof(fw):
    git(fw.gw.setup, fw.gw.live, "config", f"url.file://{fw.gw.public}.pushInsteadOf", fw.gw.bare_url)


POISONS = {"pushurl": poison_pushurl, "pushInsteadOf": poison_pushinsteadof}


def public_is_untouched(fw):
    return git(fw.gw.setup, fw.gw.public, "for-each-ref") == ""


# ---------------------------------------------------------------------------------------------------------
# the fixer
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("poison", sorted(POISONS))
def test_the_fixer_does_not_push_when_the_real_destination_is_public(fw, poison):
    POISONS[poison](fw)
    sig = fw.mute()
    (out,) = fw.run(sig)
    assert out.status == "ready" and out.pushed == 0, "ready locally, never pushed"
    assert not fw.git.calls_with("push")
    assert public_is_untouched(fw)
    assert remote_refs(fw) == {"refs/heads/deploy": fw.gw.base_sha}
    assert fw.attempts(sig)[0]["pushed"] == 0 and fw.gw.has_ref(out.branch)


# ---------------------------------------------------------------------------------------------------------
# promote
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("poison", sorted(POISONS))
def test_promote_refuses_before_merging_when_the_real_destination_is_public(fw, fixer, poison):
    sig, _ = fw.ready()
    POISONS[poison](fw)
    refuse(fw, fixer, sig, push=True)
    assert public_is_untouched(fw)


@pytest.mark.parametrize("poison", sorted(POISONS))
def test_promote_without_push_still_merges_locally_and_never_touches_the_public_repo(fw, fixer, poison):
    sig, out = fw.ready()
    POISONS[poison](fw)
    n = len(fw.git.calls)
    promote(fw, fixer, sig, push=False)
    assert fw.gw.rev("deploy") == out.head_sha
    assert not [c for c in fw.git.calls[n:] if c.verb == "push"]
    assert public_is_untouched(fw) and promotions(fw)[0]["pushed"] == 0


# ---------------------------------------------------------------------------------------------------------
# check_patch and renames
# ---------------------------------------------------------------------------------------------------------
def rename_repo(tmp_path, moves, *, layout="", edits=None):
    """A temp repo with a base commit, then a commit that `git mv`s each (old, new) pair and optionally rewrites files."""
    g = RealGit(tmp_path, identity=True)
    root = tmp_path / "renamerepo"
    root.mkdir()
    git(g, root, "init", "-b", "deploy")
    write_files(root, dict(BASE_FILES), layout)
    git(g, root, "add", "-A")
    git(g, root, "commit", "-m", "base")
    base = git(g, root, "rev-parse", "HEAD")
    for old, new in moves:
        (root / layout / new).parent.mkdir(parents=True, exist_ok=True)
        git(g, root, "mv", f"{layout}{old}", f"{layout}{new}")
    for rel, text in (edits or {}).items():
        (root / layout / rel).write_text(text, encoding="utf-8")
    git(g, root, "add", "-A")
    git(g, root, "commit", "-m", "rename")
    return root, base, git(g, root, "rev-parse", "HEAD"), g


def check(fixer, tmp_path, moves, **kw):
    root, base, head, g = rename_repo(tmp_path, moves, **kw)
    return fixer.check_patch(root, base, head, git=g)


def named(violations, kind, suffix=None):
    return [v for v in violations if v.startswith(kind + ":") and (suffix is None or suffix in v)]


LAYOUTS = ["", "autoclip/"]


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("new", ["src/autoclip/smoke_helper.py", "tests/unit/test_smoke.py", "scripts/test_smoke.py"])
def test_moving_a_test_file_out_of_tests_is_a_protected_path_change(fixer, tmp_path, layout, new):
    out = check(fixer, tmp_path, [("tests/test_smoke.py", new)], layout=layout)
    assert named(out, "protected_path", "tests/test_smoke.py"), out


@pytest.mark.parametrize("layout", LAYOUTS)
def test_moving_a_test_file_and_gutting_it_is_rejected(fixer, tmp_path, layout):
    out = check(fixer, tmp_path, [("tests/test_smoke.py", "src/autoclip/smoke_helper.py")], layout=layout,
                edits={"src/autoclip/smoke_helper.py": "def test_ok():\n    pass\n"})
    assert named(out, "protected_path", "tests/test_smoke.py"), out


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("new", ["src/autoclip/post/pace.py", "src/autoclip/pacing_moved.py", "docs/pacing.py"])
def test_moving_pacing_py_is_a_protected_path_change(fixer, tmp_path, layout, new):
    out = check(fixer, tmp_path, [("src/autoclip/post/pacing.py", new)], layout=layout)
    assert named(out, "protected_path", "post/pacing.py"), out


@pytest.mark.parametrize("layout", LAYOUTS)
def test_moving_pacing_py_and_editing_it_is_rejected(fixer, tmp_path, layout):
    out = check(fixer, tmp_path, [("src/autoclip/post/pacing.py", "src/autoclip/post/pace.py")], layout=layout,
                edits={"src/autoclip/post/pace.py": "HARD_MAX_PER_DAY = 40\nMIN_GAP_ACCOUNT_MIN = 1\n"})
    assert named(out, "protected_path", "post/pacing.py") and named(out, "protected_token")


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("new", ["src/autoclip/loop_moved.py", "src/autoclip/core/loop.py"])
def test_moving_loop_py_is_rejected(fixer, tmp_path, layout, new):
    out = check(fixer, tmp_path, [("src/autoclip/loop.py", new)], layout=layout)
    assert [v for v in out if "loop.py" in v], out


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("old, new", [
    ("src/autoclip/post/browser.py", "tests/test_browser.py"),
    ("src/autoclip/post/browser.py", ".env.local"),
    ("src/autoclip/post/browser.py", "deploy/server.pem"),
    ("src/autoclip/post/browser.py", ".github/workflows/browser.yml"),
])
def test_moving_a_file_into_a_protected_place_is_rejected(fixer, tmp_path, layout, old, new):
    out = check(fixer, tmp_path, [(old, new)], layout=layout)
    assert named(out, "protected_path", new), out


@pytest.mark.parametrize("layout", LAYOUTS)
def test_moving_an_unprotected_file_inside_src_is_fine(fixer, tmp_path, layout):
    assert check(fixer, tmp_path, [("src/autoclip/post/browser.py", "src/autoclip/post/browser2.py")], layout=layout) == []


@pytest.mark.parametrize("layout", LAYOUTS)
def test_moving_an_unprotected_file_out_of_src_is_a_new_file_outside_src(fixer, tmp_path, layout):
    out = check(fixer, tmp_path, [("src/autoclip/post/youtube.py", "scripts/youtube.py")], layout=layout)
    assert out and any("scripts/youtube.py" in v for v in out), out
