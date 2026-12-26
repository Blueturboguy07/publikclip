"""Holes a blind tester found, written from the spec's guarantees (SELF_IMPROVE.md 4.4, 4.11, 4.12).

* Pushes and fetches only touch allowlisted private URLs, judged on the URL git would really use (a pushurl or a
  pushInsteadOf / insteadOf rewrite included), never on the remote's name or the text before a `..` segment.
* Redaction removes every secret a bundle could carry: Playwright cookie lists, one-time codes spoken in prose,
  CSRF values kept in data attributes. contains_secret flags the raw forms.
Everything uses temp repos and temp bare remotes.
"""
from __future__ import annotations

import importlib
import json

import pytest

from selfimprovekit import GitWorld, RealGit, git

DEFAULT_PREFIXES = ["https://github.com/exampleowner-stack/", "git@github.com:exampleowner-stack/"]


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def gw_runner(tmp_path):
    return GitWorld(tmp_path), RealGit(tmp_path)


# ---------------------------------------------------------------------------------------------------------
# push_allowed judges the URL git would push to
# ---------------------------------------------------------------------------------------------------------
def test_a_pushurl_pointing_at_a_public_repo_refuses_the_push(sh, gw_runner):
    gw, runner = gw_runner
    assert sh.push_allowed(gw.live, "private", git=runner, prefixes=[gw.url_prefix]) is True
    git(gw.setup, gw.live, "config", "remote.private.pushurl", f"file://{gw.public}")
    assert sh.push_allowed(gw.live, "private", git=runner, prefixes=[gw.url_prefix]) is False


def test_one_public_pushurl_among_several_refuses_the_push(sh, gw_runner):
    gw, runner = gw_runner
    git(gw.setup, gw.live, "config", "--add", "remote.private.pushurl", gw.bare_url)
    git(gw.setup, gw.live, "config", "--add", "remote.private.pushurl", f"file://{gw.public}")
    assert sh.push_allowed(gw.live, "private", git=runner, prefixes=[gw.url_prefix]) is False


def test_a_blueturboguy07_pushurl_is_refused_even_when_the_fetch_url_is_private(sh, gw_runner):
    gw, runner = gw_runner
    git(gw.setup, gw.live, "config", "remote.private.pushurl", "https://github.com/Blueturboguy07/publikclip.git")
    assert sh.push_allowed(gw.live, "private", git=runner, prefixes=[gw.url_prefix, "https://github.com/"]) is False


def test_a_pushinsteadof_rewrite_to_a_public_repo_refuses_the_push(sh, gw_runner):
    gw, runner = gw_runner
    git(gw.setup, gw.live, "config", f"url.file://{gw.public}.pushInsteadOf", gw.bare_url)
    assert git(gw.setup, gw.live, "remote", "get-url", "--push", "private") == f"file://{gw.public}", "setup: git rewrites it"
    assert sh.push_allowed(gw.live, "private", git=runner, prefixes=[gw.url_prefix]) is False


def test_a_pushinsteadof_rewrite_is_refused_through_a_global_looking_prefix_rule_too(sh, gw_runner):
    gw, runner = gw_runner
    git(gw.setup, gw.live, "config", f"url.file://{gw.public}/.pushInsteadOf", gw.url_prefix)
    assert sh.push_allowed(gw.live, "private", git=runner, prefixes=[gw.url_prefix]) is False


# ---------------------------------------------------------------------------------------------------------
# sync_repos never fetches from a rewritten or missing remote
# ---------------------------------------------------------------------------------------------------------
@pytest.fixture
def sync_world(tmp_path, make_env):
    env = make_env()
    gw = GitWorld(tmp_path)
    env.cfg.settings = gw.settings()
    return gw, env, RealGit(tmp_path)


def autoclip_result(results):
    return next(r for r in results if r["repo"] == "autoclip")


def test_an_insteadof_rewrite_to_a_public_repo_is_never_fetched(sh, sync_world):
    gw, env, runner = sync_world
    git(gw.setup, gw.live, "config", f"url.file://{gw.public}.insteadOf", gw.bare_url)
    before = gw.snapshot()
    r = autoclip_result(sh.sync_repos(env.cfg, env.conn, git=runner))
    assert r["action"] == "skipped"
    assert not runner.calls_with("fetch") and not runner.calls_with("pull") and not runner.calls_with("merge")
    assert gw.snapshot() == before


def test_a_missing_configured_remote_with_a_public_origin_is_skipped_without_a_fetch(sh, sync_world):
    gw, env, runner = sync_world
    git(gw.setup, gw.live, "remote", "remove", "private")
    assert "origin" in git(gw.setup, gw.live, "remote").split()
    before = gw.snapshot()
    r = autoclip_result(sh.sync_repos(env.cfg, env.conn, git=runner))
    assert r["action"] == "skipped"
    assert not runner.calls_with("fetch") and not runner.calls_with("pull") and not runner.calls_with("merge")
    assert gw.snapshot() == before


# ---------------------------------------------------------------------------------------------------------
# dot segments and encoded dot segments never extend an allowlisted prefix
# ---------------------------------------------------------------------------------------------------------
DOT_URLS = [
    "https://github.com/exampleowner-stack/../evilorg/repo.git",
    "https://github.com/exampleowner-stack/./../evilorg/repo.git",
    "https://github.com/exampleowner-stack/%2e%2e/evilorg/repo.git",
    "https://github.com/exampleowner-stack/%2E%2E/evilorg/repo.git",
    "https://github.com/exampleowner-stack/.%2e/evilorg/repo.git",
    "https://github.com/exampleowner-stack/%2e./evilorg/repo.git",
    "https://github.com/exampleowner-stack/%252e%252e/evilorg/repo.git",
    "https://github.com/exampleowner-stack/..%2fevilorg/repo.git",
    "https://github.com/exampleowner-stack/..\\evilorg\\repo.git",
    "git@github.com:exampleowner-stack/../evilorg/repo.git",
    "git@github.com:exampleowner-stack/%2e%2e/evilorg/repo.git",
    "git@github.com:exampleowner-stack/./../evilorg/repo.git",
    "git@github.com:exampleowner-stack/a/../../evilorg/repo.git",
]


@pytest.mark.parametrize("url", DOT_URLS)
def test_url_allowed_refuses_dot_segments(sh, url):
    assert sh.url_allowed(url, DEFAULT_PREFIXES) is False


@pytest.mark.parametrize("url", DOT_URLS)
def test_push_allowed_refuses_dot_segments(sh, gw_runner, url):
    gw, runner = gw_runner
    git(gw.setup, gw.live, "remote", "set-url", "private", url)
    assert sh.push_allowed(gw.live, "private", git=runner, prefixes=DEFAULT_PREFIXES) is False


@pytest.mark.parametrize("url", [
    "https://github.com/exampleowner-stack/publikclip-addon.git",
    "https://github.com/exampleowner-stack/publikclip.autoclip.git",
    "git@github.com:exampleowner-stack/publikclip-addon.git",
])
def test_ordinary_private_urls_still_pass(sh, url):
    assert sh.url_allowed(url, DEFAULT_PREFIXES) is True


# ---------------------------------------------------------------------------------------------------------
# redaction holes
# ---------------------------------------------------------------------------------------------------------
SESSION_VAL = "48201937562%3Ak3JdPq9xT2mVw8LrZ4n%3A15%3AAYd7Qm"  # every piece is shorter than 32 characters
CSRF_VAL = "q7Rk2LmN9xPz4TvB8cWd"
DS_VAL = "48201937562"


def cookie_list():
    base = {"domain": ".instagram.com", "path": "/", "expires": 1796000000.5, "httpOnly": True, "secure": True,
            "sameSite": "Lax"}
    return [{"name": "sessionid", "value": SESSION_VAL, **base},
            {"name": "csrftoken", "value": CSRF_VAL, **base},
            {"name": "ds_user_id", "value": DS_VAL, **base}]


COOKIE_FORMS = {
    "python_repr": lambda c: "cookies after login: " + repr(c),
    "json": lambda c: json.dumps(c),
    "json_pretty": lambda c: json.dumps(c, indent=2),
    "storage_state": lambda c: json.dumps({"cookies": c, "origins": []}, indent=2),
    "json_inside_a_log_line": lambda c: json.dumps({"ts": "2026-12-01T12:00:00+00:00", "msg": json.dumps(c)}),
    "repr_inside_a_log_line": lambda c: json.dumps({"ts": "2026-12-01T12:00:00+00:00", "msg": "saved " + repr(c)}),
    "compact_json": lambda c: json.dumps(c, separators=(",", ":")),
    "one_pair": lambda c: "{'name': 'sessionid', 'value': '" + SESSION_VAL + "'}",
}


@pytest.mark.parametrize("form", sorted(COOKIE_FORMS))
def test_playwright_cookie_lists_lose_their_values(sh, form):
    raw = COOKIE_FORMS[form](cookie_list())
    out = sh.redact(raw)
    for value in (SESSION_VAL, CSRF_VAL, DS_VAL, "k3JdPq9xT2mVw8LrZ4n"):
        if form == "one_pair" and value in (CSRF_VAL, DS_VAL):
            continue
        assert value not in out, (form, value, out)
    assert "sessionid" in out, "the diagnosis stays, only the value goes"
    assert sh.redact(out) == out, "idempotent"


@pytest.mark.parametrize("form", sorted(COOKIE_FORMS))
def test_contains_secret_is_true_for_the_raw_cookie_forms_and_false_after_redaction(sh, form):
    raw = COOKIE_FORMS[form](cookie_list())
    assert sh.contains_secret(raw) is True
    assert sh.contains_secret(sh.redact(raw)) is False


def test_cookie_lists_in_html_and_in_a_traceback_are_cleaned_too(sh):
    page = "<html><body><script>window.__cookies = " + json.dumps(cookie_list()) + ";</script><p>hi</p></body></html>"
    tb = "Traceback (most recent call last):\n  File \"x.py\", line 1\nRuntimeError: bad state " + repr(cookie_list())
    for out in (sh.redact_html(page), sh.redact(tb)):
        assert SESSION_VAL not in out and CSRF_VAL not in out and DS_VAL not in out


CODE_PHRASES = [
    "482913 is your Instagram code",
    "Use 482913 to verify your account",
    "Your code is 482913",
    "Your Instagram code is 482913. Do not share it.",
    "482913 is your Instagram security code",
]


@pytest.mark.parametrize("text", CODE_PHRASES)
def test_one_time_codes_in_prose_are_removed(sh, text):
    out = sh.redact(text)
    assert "482913" not in out, out
    assert sh.redact(out) == out


@pytest.mark.parametrize("text", CODE_PHRASES)
def test_one_time_codes_in_prose_are_removed_from_html_and_log_lines(sh, text):
    html = f"<html><body><div class='msg'><p>{text}</p></div></body></html>"
    assert "482913" not in sh.redact_html(html)
    line = json.dumps({"ts": "2026-12-01T12:00:00+00:00", "level": "info", "msg": "email arrived: " + text})
    assert "482913" not in sh.redact(line)


@pytest.mark.parametrize("text", CODE_PHRASES)
def test_contains_secret_is_true_for_a_raw_one_time_code_phrase(sh, text):
    assert sh.contains_secret(text) is True
    assert sh.contains_secret(sh.redact(text)) is False


def test_ordinary_numbers_next_to_ordinary_words_survive(sh):
    text = "Timeout 30000ms exceeded after 3 retries on clip 77 of 120; page 2 loaded in 482 ms"
    assert sh.redact(text) == text


@pytest.mark.parametrize("html", [
    '<div id="app" data-csrf="q7Rk2LmN9xPz4TvB8cWd" class="root">hi</div>',
    "<div id='app' data-csrf='q7Rk2LmN9xPz4TvB8cWd'>hi</div>",
    '<form data-csrf-token="q7Rk2LmN9xPz4TvB8cWd" action="/login"><button>Go</button></form>',
    '<body data-csrftoken="q7Rk2LmN9xPz4TvB8cWd" data-user="u1"><p>x</p></body>',
    '<body data-csrf_token="q7Rk2LmN9xPz4TvB8cWd"><p>x</p></body>',
    '<span DATA-CSRF="q7Rk2LmN9xPz4TvB8cWd">x</span>',
])
def test_csrf_values_kept_in_data_attributes_are_removed_from_html(sh, html):
    out = sh.redact_html(html)
    assert CSRF_VAL not in out, out
    assert sh.redact_html(out) == out
    assert "<" in out and ">" in out, "the markup stays"


@pytest.mark.parametrize("html", [
    '<div id="app" data-csrf="q7Rk2LmN9xPz4TvB8cWd" class="root">hi</div>',
    '<form data-csrf-token="q7Rk2LmN9xPz4TvB8cWd" action="/login"><button>Go</button></form>',
])
def test_raw_csrf_data_attributes_are_flagged_and_clean_after_redact_html(sh, html):
    assert sh.contains_secret(html) is True
    assert sh.contains_secret(sh.redact_html(html)) is False


def test_other_data_attributes_survive(sh):
    html = '<div data-testid="share-button" data-index="3" data-csrf="q7Rk2LmN9xPz4TvB8cWd">Share</div>'
    out = sh.redact_html(html)
    assert 'data-testid="share-button"' in out and 'data-index="3"' in out and ">Share<" in out
