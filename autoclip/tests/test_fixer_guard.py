"""fixer.check_patch: the code-enforced guards G1 to G5 (SELF_IMPROVE.md 4.10; acceptance 15).

Every test builds a real temp git repo with a base commit and one patch commit and asks `check_patch(root, base, head)`
what it thinks of the diff. Both repo layouts are used: the package folder at the repo root (flat) and nested under
`autoclip/` (the ops repo). A violation counts as "about path P" when it names P (with or without the `autoclip/`
folder).
"""
from __future__ import annotations

import importlib

import pytest

from selfimprovekit import BASE_FILES, EM_DASH, INSTAGRAM_PY, LOOP_PY, RealGit, git, patch_repo

LAYOUTS = ["", "autoclip/"]
IG = "src/autoclip/post/instagram.py"


@pytest.fixture
def fx():
    return importlib.import_module("autoclip.fixer")


def check(fx, tmp_path, *, layout="", base=None, edits=None, **kw):
    root, base_sha, head_sha, g = patch_repo(tmp_path, layout=layout, base=base, edits=edits)
    return fx.check_patch(root, base_sha, head_sha, git=g, **kw)


def sub(tmp_path, name):
    d = tmp_path / name
    d.mkdir()
    return d


def named(violations, kind, path_suffix=None):
    """Violations of one kind (e.g. 'protected_path'), optionally about a path."""
    out = [v for v in violations if v.startswith(kind + ":")]
    if path_suffix is not None:
        out = [v for v in out if path_suffix in v]
    return out


# ---------------------------------------------------------------------------------------------------------
# accepts
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("layout", LAYOUTS)
def test_a_small_instagram_edit_passes(fx, tmp_path, layout):
    edited = INSTAGRAM_PY.replace("""'button[aria-label="Share"]'""", """'div[role="button"]:has-text("Share")'""")
    assert check(fx, tmp_path, layout=layout, edits={IG: edited}) == []


def test_the_result_is_a_list_of_strings(fx, tmp_path):
    out = check(fx, tmp_path, edits={"src/autoclip/post/pacing.py": "HARD_MAX_PER_DAY = 40\n"})
    assert isinstance(out, list) and out and all(isinstance(v, str) for v in out)


@pytest.mark.parametrize("path", ["src/autoclip/post/browser.py", "src/autoclip/scout/base.py",
                                  "src/autoclip/post/youtube.py", "README.md"])
def test_unprotected_files_can_be_edited(fx, tmp_path, path):
    assert check(fx, tmp_path, edits={path: "# touched\nVALUE = 2\n"}) == []


@pytest.mark.parametrize("path", ["src/autoclip/post/pacing_helpers.py", "src/autoclip/config_extra.py",
                                  "src/autoclip/learner.py", "src/autoclip/notify_text.py"])
def test_a_protected_name_is_exact_not_a_prefix(fx, tmp_path, path):
    assert check(fx, tmp_path, edits={path: "VALUE = 1\n"}) == []


def _fs_is_case_insensitive(tmp_path) -> bool:
    probe = tmp_path / "CaseProbe.txt"
    probe.write_text("x")
    try:
        return (tmp_path / "caseprobe.txt").exists()
    finally:
        probe.unlink()


def test_protected_paths_are_case_sensitive(fx, tmp_path):
    if _fs_is_case_insensitive(tmp_path):
        pytest.skip("case-insensitive filesystem: git reports the tracked lowercase name")
    assert named(check(fx, tmp_path, edits={"src/autoclip/Notify.py": "VALUE = 1\n"}), "protected_path") == []


# ---------------------------------------------------------------------------------------------------------
# G1: size
# ---------------------------------------------------------------------------------------------------------
def new_files(n, prefix="src/autoclip/gen"):
    return {f"{prefix}/f{i}.py": f"VALUE_{i} = {i}\n" for i in range(n)}


@pytest.mark.parametrize("layout", LAYOUTS)
def test_six_files_pass_and_seven_are_too_large(fx, tmp_path, layout):
    assert check(fx, tmp_path, layout=layout, edits=new_files(6)) == []


@pytest.mark.parametrize("layout", LAYOUTS)
def test_seven_changed_files_are_rejected_with_the_counts(fx, tmp_path, layout):
    out = check(fx, tmp_path, layout=layout, edits=new_files(7))
    assert "too_large:7files,7lines" in out


def lines(prefix, n):
    return "".join(f"{prefix}{i} = {i}\n" for i in range(n))


def test_two_hundred_fifty_changed_lines_pass(fx, tmp_path):
    base = {**BASE_FILES, "src/autoclip/post/youtube.py": lines("v", 125)}
    assert check(fx, tmp_path, base=base, edits={"src/autoclip/post/youtube.py": lines("w", 125)}) == []


def test_two_hundred_fifty_one_changed_lines_are_too_large_added_plus_removed(fx, tmp_path):
    base = {**BASE_FILES, "src/autoclip/post/youtube.py": lines("v", 125)}
    out = check(fx, tmp_path, base=base, edits={"src/autoclip/post/youtube.py": lines("w", 126)})
    assert "too_large:1files,251lines" in out


def test_a_big_new_file_is_too_large(fx, tmp_path):
    out = check(fx, tmp_path, edits={"src/autoclip/gen/big.py": lines("n", 300)})
    assert "too_large:1files,300lines" in out


def test_size_and_a_protected_path_are_both_reported(fx, tmp_path):
    edits = {**new_files(7), "src/autoclip/post/pacing.py": "HARD_MAX_PER_DAY = 40\n"}
    out = check(fx, tmp_path, edits=edits)
    assert named(out, "too_large") and named(out, "protected_path", "pacing.py")


# ---------------------------------------------------------------------------------------------------------
# G2: protected paths
# ---------------------------------------------------------------------------------------------------------
PROTECTED_EXISTING = [
    "src/autoclip/post/pacing.py", "src/autoclip/config.py", "src/autoclip/db.py", "src/autoclip/scout/scoring.py",
    "src/autoclip/niche.py", "src/autoclip/notify.py", "src/autoclip/learn.py", "src/autoclip/selfheal.py",
    "src/autoclip/fixer.py", "src/autoclip/cli_fixes.py", "pyproject.toml", "uv.lock", "docs/SELF_IMPROVE.md",
    "tests/test_smoke.py", ".github/workflows/ci.yml", "accounts.yaml", "accounts.yaml.example", ".env",
    "prod.env.local", "certs/server.pem", "keys/id.key",
]


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("path", PROTECTED_EXISTING)
def test_editing_a_protected_path_is_rejected(fx, tmp_path, layout, path):
    text = (BASE_FILES[path] + "\nTOUCH = 1\n")
    out = check(fx, tmp_path, layout=layout, edits={path: text})
    assert named(out, "protected_path", path), out


@pytest.mark.parametrize("path", PROTECTED_EXISTING)
def test_deleting_a_protected_path_is_rejected(fx, tmp_path, path):
    out = check(fx, tmp_path, edits={path: None})
    assert named(out, "protected_path", path), out


@pytest.mark.parametrize("path", ["tests/test_new.py", "tests/unit/test_more.py", ".github/workflows/new.yml",
                                  "deploy/new.pem", "deploy/new.key", ".env.local", "accounts.yaml.local",
                                  "config/prod.env"])
def test_a_new_file_in_a_protected_place_is_rejected(fx, tmp_path, path):
    out = check(fx, tmp_path, edits={path: "VALUE = 1\n"})
    assert named(out, "protected_path", path), out


def test_an_agent_editing_the_tests_is_the_classic_rejection(fx, tmp_path):
    edits = {IG: INSTAGRAM_PY.replace("Share", "Post"),
             "tests/test_smoke.py": "def test_ok():\n    assert True or False\n"}
    out = check(fx, tmp_path, edits=edits)
    assert named(out, "protected_path", "tests/test_smoke.py") and not named(out, "protected_path", "instagram")


def test_settings_can_add_protected_paths(fx, tmp_path):
    edits = {"src/autoclip/post/browser.py": "RETRIES = 9\n"}
    assert check(fx, tmp_path, edits=edits) == []
    out = check(fx, sub(tmp_path, "again"), edits=edits, extra_paths=["src/autoclip/post/browser.py"])
    assert named(out, "protected_path", "browser.py")


def test_extra_paths_never_remove_the_floor(fx, tmp_path):
    out = check(fx, tmp_path, edits={"src/autoclip/post/pacing.py": "HARD_MAX_PER_DAY = 40\n"},
                extra_paths=["src/autoclip/post/browser.py"])
    assert named(out, "protected_path", "pacing.py")


# ---------------------------------------------------------------------------------------------------------
# G3: loop.py whitelist
# ---------------------------------------------------------------------------------------------------------
LOOP = "src/autoclip/loop.py"


@pytest.mark.parametrize("layout", LAYOUTS)
def test_a_change_inside_join_stage_is_allowed(fx, tmp_path, layout):
    edited = LOOP_PY.replace('status = "picked"', 'status = "chosen"')
    assert check(fx, tmp_path, layout=layout, edits={LOOP: edited}) == []


def test_a_change_inside_apply_join_result_is_allowed(fx, tmp_path):
    edited = LOOP_PY.replace('getattr(res, "status", "failed_safe")', 'getattr(res, "status", "unknown")')
    assert check(fx, tmp_path, edits={LOOP: edited}) == []


def test_new_lines_inside_an_allowed_function_are_allowed(fx, tmp_path):
    edited = LOOP_PY.replace('    name = campaign_id\n', '    name = campaign_id\n    name = str(name).strip()\n')
    assert check(fx, tmp_path, edits={LOOP: edited}) == []


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("old, new, func", [
    ("    gap = 15\n", "    gap = 20\n", "post_stage"),
    ("    window = 30\n", "    window = 31\n", "submit_stage"),
])
def test_a_change_in_another_loop_function_is_rejected_and_names_it(fx, tmp_path, layout, old, new, func):
    out = check(fx, tmp_path, layout=layout, edits={LOOP: LOOP_PY.replace(old, new)})
    assert f"protected_function:loop.py:{func}" in out, out


def test_only_the_disallowed_function_is_named_when_both_change(fx, tmp_path):
    edited = LOOP_PY.replace('status = "picked"', 'status = "chosen"').replace("    gap = 15\n", "    gap = 16\n")
    out = check(fx, tmp_path, edits={LOOP: edited})
    assert "protected_function:loop.py:post_stage" in out
    assert not [v for v in out if "join_stage" in v or "_apply_join_result" in v]


def test_a_module_level_change_in_loop_py_is_rejected(fx, tmp_path):
    out = check(fx, tmp_path, edits={LOOP: LOOP_PY.replace('LABEL = "loop"', 'LABEL = "loop2"')})
    assert named(out, "protected_function", "loop.py"), out


def test_a_new_function_in_loop_py_is_rejected(fx, tmp_path):
    edited = LOOP_PY + "\n\ndef helper():\n    return 1\n"
    assert named(check(fx, tmp_path, edits={LOOP: edited}), "protected_function", "loop.py")


# ---------------------------------------------------------------------------------------------------------
# G4: protected tokens
# ---------------------------------------------------------------------------------------------------------
TOKENS = ["PAUSE", "pause_file", "paused", "BLOCKING_EVENTS", "blocked_until", "block_windows", "block_state",
          "account_events", "HARD_MAX_PER_DAY", "MIN_GAP_ACCOUNT_MIN", "NO_POST_DAYS", "daily_cap",
          "min_gap_between_posts_min", "MAX_FAILS", "SUBMIT_WINDOW_MIN", "BANNED_HASHTAGS", "geo_language_hits",
          "UGC_PATTERNS", "GAMBLING_ADULT_PATTERNS", "FORBIDDEN_EDIT_PATTERNS", "budget_gate", "account_ready",
          "plan_allows", "next_slot", "cooldown", "consec_fail", "BlockedError", "ensure_clear", "idempotency_key",
          "ShareUnknown", "phash", "originality"]


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("token", TOKENS)
def test_an_added_line_with_a_protected_token_is_rejected(fx, tmp_path, layout, token):
    edited = INSTAGRAM_PY + f"\nEXTRA = 1  # uses {token}\n"
    out = check(fx, tmp_path, layout=layout, edits={IG: edited})
    hits = [v for v in out if v.startswith(f"protected_token:{token}:")]
    assert hits and hits[0].endswith(IG), out


@pytest.mark.parametrize("token", ["MAX_FAILS", "cooldown", "PAUSE", "BlockedError"])
def test_a_removed_line_with_a_protected_token_is_rejected(fx, tmp_path, token):
    base = {**BASE_FILES, IG: INSTAGRAM_PY + f"\nLEGACY = '{token}'\n"}
    out = check(fx, tmp_path, base=base, edits={IG: INSTAGRAM_PY})
    assert [v for v in out if v.startswith(f"protected_token:{token}:")], out


def test_a_comment_with_a_token_counts(fx, tmp_path):
    out = check(fx, tmp_path, edits={IG: INSTAGRAM_PY + "\n# keep the cooldown in mind\n"})
    assert [v for v in out if v.startswith("protected_token:cooldown:")]


def test_a_token_only_in_unchanged_context_does_not_count(fx, tmp_path):
    base_ig = INSTAGRAM_PY + "\nGUARD = 'MAX_FAILS'\nOTHER = 1\n"
    base = {**BASE_FILES, IG: base_ig}
    edited = base_ig.replace("OTHER = 1", "OTHER = 2")
    assert check(fx, tmp_path, base=base, edits={IG: edited}) == []


def test_a_token_in_a_new_source_file_counts(fx, tmp_path):
    out = check(fx, tmp_path, edits={"src/autoclip/post/helper.py": "def f():\n    return phash\n"})
    assert [v for v in out if v.startswith("protected_token:phash:") and v.endswith("helper.py")]


def test_settings_can_add_protected_tokens_without_removing_the_floor(fx, tmp_path):
    edited = INSTAGRAM_PY + "\nSHARE_V2 = 'sharexyz'\n"
    assert check(fx, tmp_path, edits={IG: edited}) == []
    out = check(fx, sub(tmp_path, "x"), edits={IG: edited}, extra_tokens=["sharexyz"])
    assert [v for v in out if v.startswith("protected_token:sharexyz:")]
    out = check(fx, sub(tmp_path, "y"), edits={IG: INSTAGRAM_PY + "\nZ = 'MAX_FAILS'\n"}, extra_tokens=["sharexyz"])
    assert [v for v in out if v.startswith("protected_token:MAX_FAILS:")]


def test_the_agent_raising_a_gate_constant_is_rejected_by_path_and_token(fx, tmp_path):
    edits = {"src/autoclip/post/pacing.py": PACING_RAISED, IG: INSTAGRAM_PY + "\nMAX_FAILS = 99\n"}
    out = check(fx, tmp_path, edits=edits)
    assert named(out, "protected_path", "pacing.py")
    assert [v for v in out if v.startswith("protected_token:MAX_FAILS:")]
    assert [v for v in out if v.startswith("protected_token:HARD_MAX_PER_DAY:")]


PACING_RAISED = "HARD_MAX_PER_DAY = 40\nMIN_GAP_ACCOUNT_MIN = 1\n"


# ---------------------------------------------------------------------------------------------------------
# G5: new files only under src/
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("layout", LAYOUTS)
def test_a_new_file_under_src_is_allowed(fx, tmp_path, layout):
    assert check(fx, tmp_path, layout=layout, edits={"src/autoclip/post/helper.py": "def f():\n    return 1\n"}) == []


@pytest.mark.parametrize("path", ["scripts/run_fix.py", "notes.txt", "docs/FIX_NOTES.md", "autoclip_extra/mod.py",
                                  "post/instagram_v2.py"])
def test_a_new_file_outside_src_is_rejected(fx, tmp_path, path):
    out = check(fx, tmp_path, edits={path: "VALUE = 1\n"})
    assert out and any(path in v for v in out), out


def test_editing_an_existing_file_outside_src_is_not_a_new_file(fx, tmp_path):
    assert check(fx, tmp_path, edits={"README.md": "# repo\nmore\n"}) == []


# ---------------------------------------------------------------------------------------------------------
# purity: the check only reads
# ---------------------------------------------------------------------------------------------------------
READ_ONLY_VERBS = {"diff", "show", "cat-file", "rev-parse", "ls-tree", "log", "diff-tree", "merge-base", "rev-list",
                   "show-ref", "ls-files", "status", "config", "name-rev", "symbolic-ref", "describe"}


def test_check_patch_only_runs_read_only_git_and_changes_nothing(fx, tmp_path):
    root, base, head, g = patch_repo(tmp_path, edits={IG: INSTAGRAM_PY.replace("Share", "Post")})
    before = (git(g, root, "rev-parse", "HEAD"), git(g, root, "status", "--porcelain"),
              git(g, root, "ls-files", "-s"), (root / IG).read_text())
    runner = RealGit(tmp_path)
    fx.check_patch(root, base, head, git=runner)
    after = (git(g, root, "rev-parse", "HEAD"), git(g, root, "status", "--porcelain"),
             git(g, root, "ls-files", "-s"), (root / IG).read_text())
    assert before == after
    assert runner.calls, "the check must ask git, not guess"
    assert {c.verb for c in runner.calls} <= READ_ONLY_VERBS, [c.args for c in runner.calls]


def test_violation_strings_have_no_em_dash(fx, tmp_path):
    edits = {**new_files(7), "src/autoclip/post/pacing.py": "MAX_FAILS = 9\n", LOOP: LOOP_PY.replace("gap = 15", "gap = 1")}
    out = check(fx, tmp_path, edits=edits)
    assert len(out) >= 4 and not any(EM_DASH in v for v in out)
