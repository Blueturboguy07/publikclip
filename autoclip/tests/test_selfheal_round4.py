"""Round 4 of blind testing: Playwright HTML fragments inside free text (SELF_IMPROVE.md 4.4, 4.5, 4.17).

A Playwright error message or a log line often carries a slice of the page's HTML (`locator resolved to <input
...>`). `redact()` is applied to free text, not to a whole page, so it must cover the attribute values of password
inputs, csrf or token meta tags and hidden inputs by itself. No value may survive in the text, in a captured
bundle, in the database or in the owner's logs.
"""
from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

from selfimprovekit import NOW, all_log_text, needs_you_text, read_bundle

PASSWORD = "hunter2-Pl4nted!"
CSRF = "20charvaluehere12345"
HIDDEN = "a1B2c3"
FRAGMENTS = {
    "password-input": (f'<input type="password" value="{PASSWORD}" name="pw"/>', PASSWORD),
    "csrf-meta": (f'<meta name="csrf-token" content="{CSRF}">', CSRF),
    "short-hidden-input": (f'<input type="hidden" name="authenticity" value="{HIDDEN}">', HIDDEN),
    "password-input-value-first": (f"<input value='{PASSWORD}' type='password' id=\"login-pw\">", PASSWORD),
    "csrf-meta-content-first": (f'<meta content="{CSRF}" name="csrf-token"/>', CSRF),
    "hidden-input-value-first": (f'<input value="{HIDDEN}" type="hidden" name="x">', HIDDEN),
    "hidden-input-single-quotes": (f"<input type='hidden' name='next' value='{HIDDEN}' />", HIDDEN),
}


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def env(make_env):
    return make_env()


# ---------------------------------------------------------------------------------------------------------
# redact() on text with HTML fragments
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", list(FRAGMENTS))
def test_no_attribute_value_survives_redact_in_free_text(sh, name):
    fragment, secret = FRAGMENTS[name]
    text = f"locator.click: Timeout 30000ms exceeded.\n  - locator resolved to {fragment}\n  - waiting for element"
    out = sh.redact(text)
    assert secret not in out, f"{secret!r} survived: {out!r}"
    assert "Timeout 30000ms exceeded" in out, "the useful part of the message stays"


@pytest.mark.parametrize("name", list(FRAGMENTS))
def test_redacting_html_fragments_is_idempotent(sh, name):
    fragment, _secret = FRAGMENTS[name]
    once = sh.redact(f"resolved to {fragment}")
    assert sh.redact(once) == once


def test_all_three_fragments_in_one_message_are_all_redacted(sh):
    text = " ".join(FRAGMENTS[n][0] for n in ("password-input", "csrf-meta", "short-hidden-input"))
    out = sh.redact(text)
    assert not [s for s in (PASSWORD, CSRF, HIDDEN) if s in out], out


@pytest.mark.parametrize("name", ["password-input", "csrf-meta", "short-hidden-input"])
def test_a_fragment_inside_a_log_line_with_escaped_quotes_is_redacted(sh, name):
    fragment, secret = FRAGMENTS[name]
    line = json.dumps({"ts": NOW.isoformat(), "level": "error", "msg": f"step failed near {fragment}"})
    assert secret not in sh.redact(line)


def test_an_ordinary_visible_input_does_not_lose_the_surrounding_message(sh):
    out = sh.redact('waiting for <input type="text" placeholder="Search" name="q"> to be visible')
    assert "waiting for" in out and "to be visible" in out


# ---------------------------------------------------------------------------------------------------------
# a failure whose message has the fragment, captured into a bundle
# ---------------------------------------------------------------------------------------------------------
def capture_message(sh, env, message):
    res = sh.capture(env.conn, env.cfg, "post", message=message, lane="post:instagram", now=NOW)
    assert res is not None, "a selector style failure is captured (counted)"
    return res


@pytest.mark.parametrize("name", ["password-input", "csrf-meta", "short-hidden-input",
                                  "password-input-value-first", "hidden-input-single-quotes"])
def test_a_captured_failure_message_with_an_html_fragment_leaves_no_value_anywhere(sh, env, name):
    fragment, secret = FRAGMENTS[name]
    message = (f"Timeout 30000ms exceeded. waiting for locator('button[aria-label=\"Share\"]')\n"
               f"  - locator resolved to {fragment}")
    res = capture_message(sh, env, message)
    if res.bundle_path is not None:
        text = res.bundle_path.read_text(encoding="utf-8")
        assert secret not in text, "no value in the bundle file"
        assert not sh.contains_secret(text)
        bundle = read_bundle(res.bundle_path)
        assert secret not in json.dumps(bundle)
        assert bundle["error"]["message"] and "Timeout" in bundle["error"]["message"]
    for path in (env.home / "fixes").rglob("*"):
        if path.is_file():
            assert secret not in path.read_bytes().decode("utf-8", "replace"), f"{secret!r} left in {path}"
    rows = " ".join(str(v) for r in env.conn.execute("SELECT * FROM fix_signatures") for v in tuple(r))
    assert secret not in rows, "nor in the signature row"
    assert secret not in all_log_text(env.cfg) and secret not in needs_you_text(env.cfg)


def test_the_same_failure_with_different_hidden_values_is_one_signature(sh, env):
    """Redacting the value must not make the signature depend on it (the normalizer sees no value)."""
    sigs = set()
    for value in ("a1B2c3", "zz9Y8x", "Q7w6E5"):
        msg = f'Timeout 30000ms exceeded. resolved to <input type="hidden" name="authenticity" value="{value}">'
        sigs.add(capture_message(sh, env, msg).sig)
    assert len(sigs) == 1


def test_a_captured_traceback_with_a_fragment_leaves_no_value(sh, env):
    from selfimprovekit import raised

    def boom():
        raise RuntimeError(f'resolved to <input type="password" value="{PASSWORD}" name="pw"/>')

    exc = raised(boom)
    res = sh.capture(env.conn, env.cfg, "post", exc, lane="post:instagram", now=NOW)
    if res is None or res.bundle_path is None:
        pytest.skip("an unknown RuntimeError outside autoclip code is not captured")
    assert PASSWORD not in Path(res.bundle_path).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["password-input", "csrf-meta", "short-hidden-input",
                                  "password-input-value-first", "hidden-input-single-quotes"])
def test_redaction_that_worked_still_leaves_a_bundle_for_the_fixer(sh, env, name):
    """A bundle is dropped only when a secret pattern SURVIVES redaction. When the message is redacted cleanly the
    owner (and the fixer) still get the bundle: a dropped bundle here means a raw copy of the message sits in some
    field that `redact` never touched."""
    fragment, secret = FRAGMENTS[name]
    message = f"Timeout 30000ms exceeded. waiting for locator('button')\n  - locator resolved to {fragment}"
    assert not sh.contains_secret(sh.redact(message))
    res = capture_message(sh, env, message)
    assert res.bundle_path is not None and Path(res.bundle_path).is_file(), (
        f"bundle dropped although redact() cleaned the message; log: {all_log_text(env.cfg)[-300:]}")
    assert secret not in Path(res.bundle_path).read_text(encoding="utf-8")
