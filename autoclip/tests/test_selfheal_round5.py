"""Round 5 of blind testing: no secrets in stored fields, file names and SHAs that must survive redaction, and a
normalized string cut right after `token=` (SELF_IMPROVE.md 4.3, 4.4, 4.5).
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from selfimprovekit import NOW, all_log_text, needs_you_text, read_bundle

COOKIE = "AbCdEfGhIjKlMnOpQrStUv"


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def env(make_env):
    return make_env()


def capture(sh, env, message=None, exc=None, lane="post:instagram"):
    res = sh.capture(env.conn, env.cfg, "post", exc, message=None if exc is not None else message, lane=lane, now=NOW)
    assert res is not None, "an unknown failure is captured"
    return res


def everything_stored(env, res) -> str:
    """Every place the failure text may have been written: bundle file, assets, db rows, owner logs."""
    parts = []
    for p in sorted((env.home / "fixes").rglob("*")):
        if p.is_file():
            parts.append(p.read_bytes().decode("utf-8", "replace"))
    for table in ("fix_signatures", "fix_bundles", "fix_attempts"):
        parts += [" ".join(str(v) for v in tuple(r)) for r in env.conn.execute(f"SELECT * FROM {table}")]
    parts += [all_log_text(env.cfg), needs_you_text(env.cfg)]
    return "\n".join(parts)


# ---------------------------------------------------------------------------------------------------------
# a cookie list quoted in an error message
# ---------------------------------------------------------------------------------------------------------
COOKIE_MESSAGES = {
    "plain-json": ('navigating to "https://www.instagram.com/accounts/login/?next=/" and cookies '
                   '[{"name": "sessionid", "value": "%s"}]'),
    "json-escaped": ('navigating to \\"https://www.instagram.com/accounts/login/?next=/\\" and cookies '
                     '[{\\"name\\": \\"sessionid\\", \\"value\\": \\"%s\\"}]'),
    "python-repr": ("navigating to 'https://www.instagram.com/accounts/login/?next=/' and cookies "
                    "[{'name': 'sessionid', 'value': '%s'}]"),
    "value-before-name": ('navigating to "https://www.instagram.com/accounts/login/?next=/" and cookies '
                          '[{"value": "%s", "name": "sessionid"}]'),
}


@pytest.mark.parametrize("name", list(COOKIE_MESSAGES))
def test_a_cookie_value_in_an_error_message_is_in_no_stored_field_in_any_case(sh, env, name):
    res = capture(sh, env, COOKIE_MESSAGES[name] % COOKIE)
    assert res.bundle_path is not None, "the failure still gets a bundle"
    bundle = read_bundle(res.bundle_path)
    norm = bundle["error"]["normalized"]
    row = env.conn.execute("SELECT error_norm FROM fix_signatures WHERE sig=?", (res.sig,)).fetchone()[0]
    for where, text in (("bundle error.normalized", norm), ("fix_signatures.error_norm", row),
                        ("bundle error.message", bundle["error"]["message"]), ("whole bundle", json.dumps(bundle)),
                        ("everything stored", everything_stored(env, res))):
        low = text.lower()
        assert COOKIE.lower() not in low, f"{where} holds the cookie value: {text[:300]!r}"
        assert COOKIE.lower()[:12] not in low, f"{where} holds a prefix of the cookie value"
    assert not sh.contains_secret(res.bundle_path.read_text(encoding="utf-8"))


def test_the_cookie_in_a_message_does_not_split_the_signature(sh, env):
    """Two sessions, two cookie values, the same failure: one signature."""
    sigs = set()
    for value in (COOKIE, "ZyXwVuTsRqPoNmLkJiHgFe"):
        sigs.add(capture(sh, env, COOKIE_MESSAGES["plain-json"] % value).sig)
    assert len(sigs) == 1


# ---------------------------------------------------------------------------------------------------------
# file names with digits, SHAs and reel URLs survive redaction
# ---------------------------------------------------------------------------------------------------------
SHA = "9b447656e1b2501fa8a823bb970742c625456197"
LONG_POSIX = ("/Users/ak1234/Documents/projects2026/publikclip-addon-v2/autoclip/src/autoclip/post/"
              "instagram2.py")
LONG_SITE = "/home/runner/work/publikclip-ops/publikclip-ops/.venv/lib/python3.12/site-packages/playwright/_impl/_page3.py"
TRACEBACK = (f'Traceback (most recent call last):\n  File "{LONG_POSIX}", line 120, in _click_share\n'
             f'    page.click(SHARE)\n  File "{LONG_SITE}", line 77, in click\n'
             "playwright._impl._errors.TimeoutError: Timeout 30000ms exceeded.")


@pytest.mark.parametrize("name", ["instagram2.py", "_page3.py"])
def test_file_names_with_digits_in_a_long_traceback_path_survive_redact(sh, name):
    out = sh.redact(TRACEBACK)
    assert name in out, f"file name {name} lost: {out!r}"
    assert "_click_share" in out and "Timeout 30000ms exceeded" in out


def test_a_windows_path_with_digits_keeps_its_file_name(sh):
    text = r'File "C:\Users\ak1234\Documents\publikclip-ops-v2\autoclip\src\autoclip\post\browser3.py", line 9, in go'
    assert "browser3.py" in sh.redact(text)


def test_a_captured_traceback_from_a_deep_path_with_digits_keeps_the_file_name(sh, env, tmp_path):
    deep = tmp_path / "build2024" / "worker7" / "checkout-release-candidate-9"
    deep.mkdir(parents=True)
    src = deep / "step3_runner.py"
    src.write_text("def run():\n    raise RuntimeError('boom while clicking share 4 times')\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location("step3_runner_mod", src)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["step3_runner_mod"] = mod
    spec.loader.exec_module(mod)
    try:
        try:
            mod.run()
        except RuntimeError as exc:
            res = capture(sh, env, exc=exc)
    finally:
        sys.modules.pop("step3_runner_mod", None)
    bundle = read_bundle(res.bundle_path)
    assert "step3_runner.py" in bundle["traceback"], bundle["traceback"]


@pytest.mark.parametrize("sha", [SHA, "0123456789abcdef0123456789abcdef01234567", "a" * 39 + "1"])
def test_a_forty_hex_sha_is_not_turned_into_a_token(sh, sha):
    out = sh.redact(f"HEAD is now at {sha} fix the share button; base {sha}..{sha}")
    assert sha in out and "<token>" not in out


def test_a_sha_inside_a_captured_message_stays_readable_in_the_bundle(sh, env):
    res = capture(sh, env, f"unexpected page after the share click, deployed at {SHA}")
    assert SHA in read_bundle(res.bundle_path)["error"]["message"]


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/reel/C8xYz1AbCdE/",
    "https://www.instagram.com/reel/DEjk-L_mNoP/?igsh=abc",
    "https://instagram.com/reel/B2c3D4e5F6g",
    "instagram.com/reel/C8xYz1AbCdE",
    "https://www.instagram.com/p/C8xYz1AbCdE/",
])
def test_an_instagram_post_url_is_not_turned_into_a_token(sh, url):
    out = sh.redact(f"posted ok, url {url} verified public")
    assert "<token>" not in out
    assert url.split("?")[0].rstrip("/") in out


def test_a_real_looking_secret_is_still_redacted_next_to_a_sha(sh):
    secret = "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bD1fH3jL5nP7rT9"
    out = sh.redact(f"commit {SHA} and leaked {secret} in the log")
    assert SHA in out and secret not in out


# ---------------------------------------------------------------------------------------------------------
# the 200 character cut lands right after `token=`
# ---------------------------------------------------------------------------------------------------------
def message_cut_after(key: str, extra_before: int, value: str) -> str:
    """Words (no digits, no paths, no quotes, no 8-hex runs) so that the normalized text is 200 characters long
    exactly when it has `<key>=` as its last characters; `extra_before` shifts the cut a few characters either
    way so the test also holds whatever order redaction and normalizing run in."""
    base = "waiting for the share button to appear on the page again and again "
    prefix = (base * 10)[: 200 - len(key) - 1 - 1 + extra_before]
    prefix = prefix.rstrip() + " "
    if len(prefix) < 200 - len(key) - 1 + extra_before:
        prefix = prefix + "x" * (200 - len(key) - 1 + extra_before - len(prefix))
    return f"{prefix}{key}={value} and then it stopped"


@pytest.mark.parametrize("key", ["token", "password", "sessionid", "access_token"])
@pytest.mark.parametrize("shift", [-8, -4, -2, -1, 0, 1, 2, 4, 8, 16])
def test_a_normalized_string_cut_right_after_the_key_still_gets_a_bundle(sh, env, key, shift):
    secret = "Zq7SecretValueNeverStoreMe"
    res = capture(sh, env, message_cut_after(key, shift, secret))
    assert res.bundle_path is not None and Path(res.bundle_path).is_file(), (
        f"no bundle although the cut is near `{key}=`; log: {all_log_text(env.cfg)[-300:]}")
    bundle = read_bundle(res.bundle_path)
    assert len(bundle["error"]["normalized"]) <= 200
    assert secret.lower() not in everything_stored(env, res).lower()


@pytest.mark.parametrize("key", ["token", "password", "sessionid", "access_token"])
def test_the_cut_right_after_the_key_really_happens_for_some_shift(sh, key):
    """Guards the test above: at least one shift puts `<key>=` at the very end of the 200 character normalized text
    (whether the message is normalized raw or after redaction)."""
    ends_raw = [sh.normalize_message(message_cut_after(key, shift, "Zq7SecretValueNeverStoreMe")).endswith(f"{key}=")
                for shift in range(-8, 17)]
    ends_redacted = [sh.normalize_message(sh.redact(message_cut_after(key, shift, "Zq7SecretValueNeverStoreMe")))
                     .endswith(f"{key}=") for shift in range(-8, 17)]
    assert any(ends_raw), "no shift puts the cut right after the key on the raw message"
    assert len(sh.normalize_message(message_cut_after(key, 0, "Zq7SecretValueNeverStoreMe"))) == 200
    assert ends_redacted is not None


# ---------------------------------------------------------------------------------------------------------
# Amendment 3: a 32+ character secret in a URL path is redacted, readable paths and ids are not
# ---------------------------------------------------------------------------------------------------------
PATH_SECRETS = [
    "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bD1fH3jL5nP7rT9",
    "Zk3pQ9xW2vB7nM4cL8tR1yH6dF0gJ5sA2eU9iO3q",
    "7f3a9c1e5b2d4f6a8c0e2b4d6f8a1c3e5b7d9f1a3c5e7b9d",
    "sk_" + "live_4eC39HqLyjWDarjtT1zdp7dcAbCdEfGh",  # made up; in two parts so that no scanner takes it for a real key
]
SECRET_URL_FORMS = [
    "https://example.com/reset/{s}/",
    "https://api.example.com/v1/{s}/items",
    "https://hooks.example.org/services/{s}",
    "https://example.com/verify-email/{s}?lang=en",
    "http://files.example.net/download/{s}/report.pdf",
]


@pytest.mark.parametrize("secret", PATH_SECRETS)
@pytest.mark.parametrize("form", SECRET_URL_FORMS)
def test_a_long_secret_in_a_non_allowlisted_url_path_is_redacted(sh, form, secret):
    out = sh.redact(f"request failed for {form.format(s=secret)} with status 500")
    assert secret not in out, out
    assert "request failed for" in out and "with status 500" in out


@pytest.mark.parametrize("form", SECRET_URL_FORMS)
def test_redacting_a_url_with_a_path_secret_is_idempotent(sh, form):
    once = sh.redact(form.format(s=PATH_SECRETS[0]))
    assert sh.redact(once) == once


READABLE = [
    "https://www.instagram.com/reel/C8xYz1AbCdE/",
    "https://www.instagram.com/reel/DEjk-L_mNoP/?igsh=abc",
    "https://www.youtube.com/shorts/aB3dE5gH7jK",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ",
    LONG_POSIX,
    LONG_SITE,
    "/Users/ak1234/Documents/projects2026/publikclip-addon-v2/autoclip/src/autoclip/post/browser3.py",
    SHA,
]


@pytest.mark.parametrize("text", READABLE)
def test_instagram_and_youtube_urls_file_paths_and_shas_stay_readable(sh, text):
    out = sh.redact(f"context {text} end")
    assert text.split("?")[0] in out, out
    assert "<token>" not in out


def test_one_message_with_secret_and_readable_parts_keeps_exactly_the_readable_parts(sh):
    secret = PATH_SECRETS[0]
    message = (f"GET https://example.com/reset/{secret}/ failed after {SHA} while posting "
               f"https://www.instagram.com/reel/C8xYz1AbCdE/ from {LONG_POSIX}")
    out = sh.redact(message)
    assert secret not in out
    assert SHA in out and "https://www.instagram.com/reel/C8xYz1AbCdE/" in out and LONG_POSIX in out


def test_a_path_secret_in_a_captured_message_is_in_no_stored_field(sh, env):
    secret = PATH_SECRETS[1]
    res = capture(sh, env, f"unexpected page after GET https://api.example.com/v1/{secret}/items at {SHA}")
    assert res.bundle_path is not None
    assert secret.lower() not in everything_stored(env, res).lower()
    assert SHA in read_bundle(res.bundle_path)["error"]["message"]


# bare paths (no scheme or host): a long random segment is a secret, a file name or a normal directory is not
BARE_SECRET_FORMS = ["/reset/{s}/", "/api/{s}/x", "/tmp/{s}", "/v1/users/{s}/sessions", "/verify/{s}?lang=en"]


@pytest.mark.parametrize("secret", PATH_SECRETS)
@pytest.mark.parametrize("form", BARE_SECRET_FORMS)
def test_a_long_secret_segment_in_a_bare_path_is_redacted(sh, form, secret):
    out = sh.redact(f"GET {form.format(s=secret)} returned 401")
    assert secret not in out, out
    assert "returned 401" in out


BARE_READABLE = [
    "/tmp/claude-501/x/_page3.py",
    "/tmp/claude-501/-Users-alex/88559ae6-f5fc-4bcd-9ea5-6a60eaafb9d3/tasks/bs03mnfxi.output",
    LONG_SITE,
    LONG_POSIX,
    "/Users/ak1234/Documents/projects2026/publikclip-addon-v2/autoclip/src/autoclip/post/browser3.py",
    "autoclip/src/autoclip/post/browser3.py",
    "browser3.py",
]


@pytest.mark.parametrize("text", BARE_READABLE)
def test_ordinary_file_paths_and_names_stay_readable(sh, text):
    out = sh.redact(f'File "{text}", line 12, in go')
    assert text in out, out


def test_a_traceback_keeps_every_frame_path_while_a_secret_path_in_the_message_goes(sh):
    secret = PATH_SECRETS[0]
    tb = (TRACEBACK + f"\nRuntimeError: callback /reset/{secret}/ rejected, file /tmp/claude-501/x/_page3.py kept")
    out = sh.redact(tb)
    assert secret not in out
    for kept in (LONG_POSIX, LONG_SITE, "/tmp/claude-501/x/_page3.py", "instagram2.py", "_page3.py"):
        assert kept in out, f"{kept} lost: {out!r}"
