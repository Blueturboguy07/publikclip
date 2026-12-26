"""selfheal: classify, normalize_message, top_frame, signature, lane_for (SELF_IMPROVE.md 4.2, 4.3; acceptance 12).

Messages are the real wording of patchright / Playwright timeouts, httpx and OS errors.
"""
from __future__ import annotations

import hashlib
import importlib
import re
import sys

import pytest

from selfimprovekit import autoclip_type_error, autoclip_type_error_other_frame, raised


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


def _throw(exc):
    raise exc


# ---------------------------------------------------------------------------------------------------------
# classify
# ---------------------------------------------------------------------------------------------------------
def test_the_constants(sh):
    assert tuple(sh.CAPTURE_CLASSES) == ("selector", "unknown")
    assert tuple(sh.MUTING_STATUSES) == ("muted", "fixing", "ready", "fix_failed", "needs_owner", "promoted")


BLOCKED_TEXT = ["login_required: session expired, instagram shows the login form",
                "A CAPTCHA was presented on the page", "Challenge required before posting",
                "action_block: try again later", "Redirected to /checkpoint/1501092823525282/"]


@pytest.mark.parametrize("text", BLOCKED_TEXT)
def test_account_stops_are_classified_blocked_from_text(sh, text):
    assert sh.classify(RuntimeError(text)) == "blocked"
    assert sh.classify(None, text) == "blocked"


def test_a_blocked_error_instance_is_blocked_whatever_it_says(sh):
    from autoclip.post.browser import BlockedError

    assert sh.classify(raised(_throw, BlockedError("login_required", "profile logged out"))) == "blocked"
    assert sh.classify(raised(_throw, BlockedError("captcha", "arkose"))) == "blocked"


def test_lock_and_profile_busy_are_transient(sh):
    from autoclip.post.browser import LockBusy, ProfileBusy

    assert sh.classify(raised(_throw, LockBusy("another process holds the browser lock"))) == "transient"
    assert sh.classify(raised(_throw, ProfileBusy("chrome profile in use"))) == "transient"


def test_network_errors_are_transient(sh):
    import httpx

    assert sh.classify(raised(_throw, httpx.ConnectError("All connection attempts failed"))) == "transient"
    assert sh.classify(raised(_throw, httpx.ReadTimeout("timed out"))) == "transient"
    assert sh.classify(raised(_throw, ConnectionError("Connection reset by peer"))) == "transient"


@pytest.mark.parametrize("text", [
    "Profile busy: chrome still running", "lock busy", "HTTP 429 Too Many Requests", "HTTP 502 Bad Gateway",
    "upstream returned 503", "Gateway Timeout 504", "Service temporarily unavailable",
    "[Errno 8] nodename nor servname provided, or Name or service not known", "OSError: Network is unreachable",
])
def test_transient_wording(sh, text):
    assert sh.classify(RuntimeError(text)) == "transient"


@pytest.mark.parametrize("text", [
    "FileNotFoundError: [Errno 2] No such file or directory: 'ffmpeg'",
    "[Errno 2] No such file or directory: 'yt-dlp'",
    "No such file or directory: 'uv'",
    "OSError: [Errno 28] No space left on device", "disk full while writing clip",
    "PermissionError: [Errno 13] Permission denied: 'C:\\clips\\a.mp4'",
    "bash: ffprobe: command not found", "FileNotFoundError: [WinError 2] The system cannot find the file specified",
    "ModuleNotFoundError: No module named 'selectolax'",
])
def test_environment_problems(sh, text):
    assert sh.classify(RuntimeError(text)) == "env"


def test_a_missing_ordinary_file_is_not_an_environment_problem(sh):
    assert sh.classify(FileNotFoundError(2, "No such file or directory", "/home/bot/clips/cr-1/clip_0042.mp4")) == "unknown"


def test_a_step_error_instance_is_a_selector_failure(sh):
    from autoclip.post.browser import StepError

    assert sh.classify(raised(_throw, StepError("anything at all"))) == "selector"


@pytest.mark.parametrize("text", [
    "TimeoutError: Page.click: Timeout 30000ms exceeded.\nCall log:\n  - waiting for selector \"button[aria-label='Share']\"",
    "Locator.click: Timeout 30000ms exceeded. waiting for locator(\"text=Next\")",
    "Error: strict mode violation: locator('button') resolved to 3 elements",
    "Element is not attached to the DOM", "element is not visible", "no element found for the upload input",
    "unexpected page after clicking Next: /accounts/suspended/", "button not found: Share",
    "could not find the Submit button on the campaign page", "not found on page: input[type=file]",
])
def test_missing_element_wording_is_a_selector_failure(sh, text):
    assert sh.classify(RuntimeError(text)) == "selector"


@pytest.mark.parametrize("exc", [
    AttributeError("'NoneType' object has no attribute 'click'"), KeyError("title"), TypeError("expected str, got NoneType"),
    IndexError("list index out of range"), ValueError("time data '' does not match format"),
    RuntimeError("publikclip failed (exit 1) after the render step"), AssertionError("assert 3 == 4"),
    ZeroDivisionError("division by zero"),
])
def test_ordinary_code_errors_are_unknown(sh, exc):
    assert sh.classify(exc) == "unknown"


def test_a_json_decode_error_is_unknown(sh):
    import json

    assert sh.classify(raised(json.loads, "{not json")) == "unknown"


def test_rules_are_applied_in_order_blocked_then_transient_then_env_then_selector(sh):
    assert sh.classify(None, "waiting for selector 'button' ... a CAPTCHA appeared") == "blocked"
    assert sh.classify(None, "Timeout waiting for selector 'button', server answered 503") == "transient"
    assert sh.classify(None, "permission denied while waiting for selector 'button'") == "env"
    assert sh.classify(None, "could not find the Share button, then a KeyError") == "selector"


def test_an_explicit_message_wins_over_the_exception_text(sh):
    assert sh.classify(RuntimeError("boom"), "login_required") == "blocked"
    assert sh.classify(None, "boom") == "unknown"


def test_classification_ignores_case(sh):
    assert sh.classify(None, "WAITING FOR SELECTOR 'BUTTON'") == "selector"
    assert sh.classify(None, "LOGIN_REQUIRED") == "blocked"


# ---------------------------------------------------------------------------------------------------------
# normalize_message
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("raw, expected", [
    ("Timeout 30000ms exceeded.", "timeout <n>ms exceeded."),
    ("waiting for selector 'button.share' on https://www.instagram.com/reel/AbC123/?utm=1 failed",
     "waiting for selector <q> on <url> failed"),
    ("No such file: /home/alex/clips/cr-1/clip_0042.mp4 skipped", "no such file: <path> skipped"),
    ("cannot read C:\\Users\\bot\\clips\\a.mp4 now", "cannot read <path> now"),
    ('He said "no" and \'stop\'', "he said <q> and <q>"),
    ("commit deadbeef12 failed", "commit <hex> failed"),
    ("order 12345678 and 42 items", "order <hex> and <n> items"),
    ("  Spaces   and\n\ttabs  ", "spaces and tabs"),
])
def test_normalize_message_examples(sh, raw, expected):
    assert sh.normalize_message(raw) == expected


def test_normalize_message_truncates_to_200_characters(sh):
    out = sh.normalize_message("word " * 200)
    assert 150 <= len(out) <= 200
    assert out.startswith("word word word")


def test_the_same_failure_on_different_targets_normalizes_identically(sh):
    a = "could not find the Submit button for campaign cr-101 at https://www.contentrewards.example/c/cr-101 (try 1)"
    b = "could not find the Submit button for campaign cr-202 at https://www.contentrewards.example/c/cr-202 (try 2)"
    c = "could not find the Submit button for campaign cr-3 at https://www.contentrewards.example/c/cr-3 (try 7)"
    assert sh.normalize_message(a) == sh.normalize_message(b) == sh.normalize_message(c)


def test_different_wording_stays_different(sh):
    assert sh.normalize_message("could not find the Share button") != sh.normalize_message("could not find the Next button")


# ---------------------------------------------------------------------------------------------------------
# signature (AC 12)
# ---------------------------------------------------------------------------------------------------------
def test_signature_is_the_documented_hash(sh):
    expected = hashlib.sha256("\n".join(["post", "TimeoutError", sh.normalize_message("waiting for selector 'x' 30000ms"),
                                         "autoclip/post/instagram.py:_click_share"]).encode("utf-8")).hexdigest()[:12]
    got = sh.signature("post", "TimeoutError", "waiting for selector 'x' 30000ms", "autoclip/post/instagram.py:_click_share")
    assert got == expected
    assert re.fullmatch(r"[0-9a-f]{12}", got)


def test_identical_failures_on_different_targets_share_a_signature(sh):
    frame = "autoclip/submit/contentrewards.py:_click_submit"
    sigs = {sh.signature("submit", "TimeoutError",
                         f"could not find the Submit button for campaign cr-{n} at https://x.example/c/{n}?t={n * 7} (try {n})",
                         frame) for n in (101, 202, 3030)}
    assert len(sigs) == 1


def test_a_different_error_stage_exception_or_frame_gives_another_signature(sh):
    base = ("post", "TimeoutError", "waiting for selector 'a'", "autoclip/post/instagram.py:_click_share")
    ref = sh.signature(*base)
    assert sh.signature("submit", *base[1:]) != ref
    assert sh.signature(base[0], "KeyError", *base[2:]) != ref
    assert sh.signature(*base[:2], "waiting for locator 'b'", base[3]) != ref
    assert sh.signature(*base[:3], "autoclip/post/instagram.py:_next") != ref


def test_signature_ignores_line_numbers_through_top_frame_but_not_the_function(sh):
    e1 = autoclip_type_error()
    e2 = autoclip_type_error_other_frame()
    f1, f2 = sh.top_frame(e1.__traceback__), sh.top_frame(e2.__traceback__)
    assert f1 != f2
    assert sh.signature("post", "TypeError", str(e1), f1) != sh.signature("post", "TypeError", str(e2), f2)


# ---------------------------------------------------------------------------------------------------------
# top_frame
# ---------------------------------------------------------------------------------------------------------
def test_top_frame_is_the_innermost_autoclip_frame_without_line_numbers(sh):
    exc = autoclip_type_error()
    assert sh.top_frame(exc.__traceback__) == "autoclip/track.py:parse_youtube_views"


def test_top_frame_of_a_nested_call_is_the_deepest_package_frame(sh):
    from autoclip import track

    def outer():
        return track.parse_instagram(None)

    exc = raised(outer)
    assert sh.top_frame(exc.__traceback__) == "autoclip/track.py:parse_instagram"


def test_top_frame_is_empty_when_no_package_frame_is_involved(sh):
    exc = raised(_throw, ValueError("raised in the test file only"))
    assert sh.top_frame(exc.__traceback__) == ""
    assert sh.top_frame(None) == ""


def test_top_frame_understands_the_publikclip_pipeline_package(sh, tmp_path, monkeypatch):
    pkg = tmp_path / "pylib" / "publikclip_pipeline"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "render.py").write_text("def explode():\n    raise RuntimeError('publikclip failed: no moments')\n")
    monkeypatch.syspath_prepend(str(tmp_path / "pylib"))
    for name in ("publikclip_pipeline", "publikclip_pipeline.render"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    mod = importlib.import_module("publikclip_pipeline.render")
    try:
        exc = raised(mod.explode)
        assert sh.top_frame(exc.__traceback__) == "publikclip_pipeline/render.py:explode"
    finally:
        for name in ("publikclip_pipeline", "publikclip_pipeline.render"):
            sys.modules.pop(name, None)


# ---------------------------------------------------------------------------------------------------------
# lane_for
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("stage, kw, lane", [
    ("scout", dict(adapter="ContentRewards"), "scout:contentrewards"),
    ("scout", dict(adapter="vyro", platform="instagram"), "scout:vyro"),
    ("render", {}, "render"),
    ("render", dict(platform="instagram", source="vyro"), "render"),
    ("join", dict(source="ContentRewards"), "join:contentrewards"),
    ("post", dict(platform="Instagram"), "post:instagram"),
    ("post", dict(platform="youtube", source="vyro"), "post:youtube"),
    ("submit", dict(source="Vyro"), "submit:vyro"),
    ("scout", {}, "scout:unknown"),
    ("join", {}, "join:unknown"),
    ("post", {}, "post:unknown"),
    ("submit", {}, "submit:unknown"),
])
def test_lane_for(sh, stage, kw, lane):
    assert sh.lane_for(stage, **kw) == lane
