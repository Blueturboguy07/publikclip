"""fixer.build_prompt (SELF_IMPROVE.md 4.9 step 3 and 4.15; acceptance 11 and 20 for the prompt text).

The prompt is built only from the (already redacted) bundle plus fixed rules text. Bundles here come from real
captures of leaky failures, plus one hand-made minimal bundle.
"""
from __future__ import annotations

import importlib
import json
import re

import pytest

from selfimprovekit import EM_DASH, NOW, fixture_text, raised, read_bundle, secrets_list


@pytest.fixture
def fixer():
    return importlib.import_module("autoclip.fixer")


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def env(make_env):
    return make_env()


def minimal_bundle(**over):
    b = {
        "schema": 1, "id": "20261201T101500Z-post", "created_at": "2026-12-01T10:15:00+00:00",
        "signature": "a1b2c3d4e5f6", "stage": "post", "lane": "post:instagram", "classification": "selector",
        "attempt": 3,
        "error": {"type": "TimeoutError", "message": "Timeout 30000ms exceeded. waiting for locator(\"button[aria-label='Share']\")",
                  "normalized": "timeout <n>ms exceeded. waiting for locator(<q>)"},
        "traceback": "", "top_frame": "autoclip/post/instagram.py:_click_share",
        "page_html": "20261201T101500Z-post/page.html", "screenshot": "20261201T101500Z-post/screenshot.png",
        "log_tail": [], "source_files": [{"repo": "autoclip", "path": "src/autoclip/post/instagram.py", "sha256": "0" * 64}],
        "git": {}, "context": {"campaign_id": "cr-1"}, "env": {}, "redaction": {"rules": [], "replacements": 0}}
    b.update(over)
    return b


def leaky_bundle(sh, env, tmp_path):
    from autoclip.post.browser import StepError

    evidence = tmp_path / "ev"
    evidence.mkdir()
    (evidence / "page.html").write_text(fixture_text("leaky_page.html"), encoding="utf-8")
    (evidence / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\nSCREENSHOT")
    env.cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    (env.cfg.logs_dir / "post.jsonl").write_text(fixture_text("leaky_log.jsonl"), encoding="utf-8")

    def boom():
        raise StepError("could not find the Share button. " + fixture_text("leaky_traceback.txt"))

    res = sh.capture(env.conn, env.cfg, "post", raised(boom), lane="post:instagram", evidence_dir=evidence, now=NOW)
    return read_bundle(res.bundle_path)


def test_the_prompt_carries_the_signature_the_error_the_frame_and_the_asset_paths(fixer, tmp_path):
    b = minimal_bundle()
    prompt = fixer.build_prompt(b, work_dir=tmp_path / "work")
    assert b["signature"] in prompt
    assert b["error"]["message"] in prompt
    assert b["top_frame"] in prompt
    assert b["page_html"] in prompt and b["screenshot"] in prompt


def test_the_prompt_states_the_task_and_the_protected_list_in_words(fixer, tmp_path):
    prompt = fixer.build_prompt(minimal_bundle(), work_dir=tmp_path / "work").lower()
    assert "smallest change" in prompt
    assert "tests/" in prompt
    for word in ("pacing", "caps", "blocks", "pause", "gate"):  # "gate" also matches "gates"
        assert word in prompt, word


def test_the_prompt_gives_paths_not_page_contents(fixer, env, sh, tmp_path):
    b = leaky_bundle(sh, env, tmp_path)
    prompt = fixer.build_prompt(b, work_dir=tmp_path / "work")
    assert "page.html" in prompt and "screenshot.png" in prompt
    assert "<html" not in prompt.lower() and "<input" not in prompt.lower()


def test_a_bundle_without_assets_still_gives_a_prompt(fixer, tmp_path):
    b = minimal_bundle(page_html=None, screenshot=None)
    prompt = fixer.build_prompt(b, work_dir=tmp_path / "work")
    assert b["signature"] in prompt and b["top_frame"] in prompt


def test_the_prompt_built_from_a_redacted_leaky_bundle_holds_no_secret(fixer, env, sh, tmp_path):
    b = leaky_bundle(sh, env, tmp_path)
    prompt = fixer.build_prompt(b, work_dir=tmp_path / "work")
    assert [s for s in secrets_list() if s in prompt] == []
    assert sh.contains_secret(prompt) is False


def test_the_prompt_never_contains_the_words_cookie_or_authorization(fixer, env, sh, tmp_path):
    b = leaky_bundle(sh, env, tmp_path)
    prompt = fixer.build_prompt(b, work_dir=tmp_path / "work")
    assert "Cookie" not in prompt and "Authorization" not in prompt


def test_the_prompt_has_no_email_address(fixer, env, sh, tmp_path):
    import re

    b = leaky_bundle(sh, env, tmp_path)
    prompt = fixer.build_prompt(b, work_dir=tmp_path / "work")
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", prompt)


def test_the_prompt_never_points_at_accounts_profiles_or_the_database(fixer, env, sh, tmp_path):
    b = leaky_bundle(sh, env, tmp_path)
    prompt = fixer.build_prompt(b, work_dir=tmp_path / "work")
    assert str(env.home) not in prompt
    for token in ("state.db", "accounts.yaml", "profiles"):
        for line in prompt.splitlines():
            if token in line:
                assert re.search(r"\b(never|do not|must not)\b", line.lower()), f"{token} mentioned outside a prohibition: {line}"


def test_the_prompt_is_deterministic_and_has_no_em_dash(fixer, tmp_path):
    b = minimal_bundle()
    one = fixer.build_prompt(b, work_dir=tmp_path / "work")
    two = fixer.build_prompt(json.loads(json.dumps(b)), work_dir=tmp_path / "work")
    assert one == two and EM_DASH not in one


def test_the_prompt_does_not_change_the_bundle(fixer, tmp_path):
    b = minimal_bundle()
    before = json.dumps(b, sort_keys=True)
    fixer.build_prompt(b, work_dir=tmp_path / "work")
    assert json.dumps(b, sort_keys=True) == before
