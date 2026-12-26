"""Round 2 of blind testing: redaction holes (SELF_IMPROVE.md 4.4 and its amendment: the redactor and the final
contains_secret guard cover cookie, credential and one-time-code material in every form a log or page can carry it).

Secrets are planted by value; after redaction (or after a bundle is written) the value must not appear anywhere.
"""
from __future__ import annotations

import html
import importlib
import json
import urllib.parse

import pytest

from selfimprovekit import NOW

PASSWORD = "Hunter2Planted9"
SESSION = "48201937562%3Ak3JdPq9xT2mVw8LrZ4n%3A15"
SESSION_CORE = "k3JdPq9xT2mVw8LrZ4n"
CSRF = "q7Rk2LmN9xPz4TvB8cWd"
HSID = "AbCdEfGhI123xYz"
SSID = "Zy9XwVu8T7sRq6P"
APISID = "Qw3Er4Ty5Ui6/Op7Asd8"
PROXY_PASS = "Pr0xyS3cretP4ss"
PROXY_USER = "proxyuser7"
ENC = "#PWD_INSTAGRAM_BROWSER:10:1733000000:AbC123xYzQw9Er8Ty7"
ENC_CORE = "AbC123xYzQw9Er8Ty7"
TOKEN = "7f3a9b2c1d4e5f60a8b9"


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def env(make_env):
    return make_env()


def gone(out, *values):
    return [v for v in values if v in out]


# ---------------------------------------------------------------------------------------------------------
# a loop log line whose error is the repr of an exception carrying a JSON body, at every escape depth
# ---------------------------------------------------------------------------------------------------------
def body_at_depth(depth: int) -> str:
    text = json.dumps({"username": "clip.owner", "password": PASSWORD, "sessionid": SESSION, "next": "/"})
    for _ in range(depth):
        text = json.dumps(text)[1:-1]
    return text


@pytest.mark.parametrize("depth", [0, 1, 2, 3])
def test_a_loop_log_line_with_an_exception_repr_leaves_no_plaintext_secret_in_the_bundle(sh, env, depth):
    from autoclip.config import log_event

    exc = RuntimeError("HTTP 400 from /accounts/login/ body: " + body_at_depth(depth))
    log_event(env.cfg, "loop", "error", "post raised, marking unknown", account_id="ig1", error=repr(exc))
    log_event(env.cfg, "loop", "warn", "post attempt", error=repr(exc), status="unknown")
    res = sh.capture(env.conn, env.cfg, "post", None, message="could not find the Share button on the composer",
                     lane="post:instagram", now=NOW)
    assert res is not None and res.bundle_path is not None
    bundle = json.loads(res.bundle_path.read_text(encoding="utf-8"))
    text = res.bundle_path.read_text(encoding="utf-8")
    assert gone(text, PASSWORD, SESSION, SESSION_CORE) == []
    assert gone(json.dumps(bundle["log_tail"]), PASSWORD, SESSION_CORE) == []
    assert sh.contains_secret(text) is False
    everything = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in (env.home / "fixes").rglob("*")
                           if p.is_file() and p.suffix in (".json", ".html", ".txt"))
    assert gone(everything, PASSWORD, SESSION_CORE) == []


@pytest.mark.parametrize("depth", [0, 1, 2, 3])
def test_redact_alone_removes_a_json_body_at_any_escape_depth(sh, depth):
    line = json.dumps({"ts": "2026-12-01T12:00:00+00:00", "msg": "post raised",
                       "error": repr(RuntimeError("HTTP 400 body: " + body_at_depth(depth)))})
    out = sh.redact(line)
    assert gone(out, PASSWORD, SESSION_CORE) == [], out
    assert sh.redact(out) == out
    assert sh.contains_secret(line) is True and sh.contains_secret(out) is False


# ---------------------------------------------------------------------------------------------------------
# bare cookie pairs
# ---------------------------------------------------------------------------------------------------------
BARE_PAIRS = [
    f"parsed cookie jar: HSID={HSID}; SSID={SSID}; APISID={APISID}; Path=/",
    f"HSID={HSID}",
    f"cookies: SSID={SSID}",
    f"  APISID={APISID}  ",
    f"request cookies were HSID={HSID} and SSID={SSID} and APISID={APISID}",
    f'{{"cookie": "HSID={HSID}; SSID={SSID}"}}',
]


@pytest.mark.parametrize("text", BARE_PAIRS)
def test_bare_google_style_cookie_pairs_lose_their_values(sh, text):
    out = sh.redact(text)
    assert gone(out, HSID, SSID, APISID) == [], out
    assert sh.contains_secret(text) is True and sh.contains_secret(out) is False
    assert sh.redact(out) == out


# ---------------------------------------------------------------------------------------------------------
# proxy strings in host:port:user:pass form
# ---------------------------------------------------------------------------------------------------------
PROXIES = [
    f"proxy.example.net:3128:{PROXY_USER}:{PROXY_PASS}",
    f"using proxy 198.51.100.7:8080:{PROXY_USER}:{PROXY_PASS} for the profile",
    f"--proxy-server=proxy.example.net:3128:{PROXY_USER}:{PROXY_PASS}",
    json.dumps({"proxy": f"geo.proxy.example:12321:{PROXY_USER}:{PROXY_PASS}", "country": "us"}),
]


@pytest.mark.parametrize("text", PROXIES)
def test_host_port_user_pass_proxy_strings_lose_the_credentials(sh, text):
    out = sh.redact(text)
    assert gone(out, PROXY_PASS) == [], out
    assert sh.contains_secret(text) is True and sh.contains_secret(out) is False


def test_a_plain_host_and_port_survives(sh):
    text = "connecting to proxy.example.net:3128 timed out after 30 s"
    assert sh.redact(text) == text


# ---------------------------------------------------------------------------------------------------------
# percent-encoded and HTML-entity-encoded cookie and JSON strings
# ---------------------------------------------------------------------------------------------------------
def encoded_forms():
    cookie = f"Cookie: sessionid={SESSION}; csrftoken={CSRF}"
    body = json.dumps({"password": PASSWORD, "sessionid": SESSION, "csrftoken": CSRF})
    return {
        "percent_cookie_header": urllib.parse.quote(cookie, safe=""),
        "percent_json_body": urllib.parse.quote(body, safe=""),
        "percent_pairs_in_a_url": "https://www.instagram.com/accounts/login/?next=" + urllib.parse.quote(
            f"/?sessionid={SESSION}&csrftoken={CSRF}", safe=""),
        "double_percent_json": urllib.parse.quote(urllib.parse.quote(body, safe=""), safe=""),
        "entity_json_body": html.escape(body),
        "entity_cookie_header": html.escape(cookie),
        "numeric_entities": "".join(f"&#{ord(c)};" for c in f"password={PASSWORD}&sessionid={SESSION_CORE}"),
        "hex_entities": "".join(f"&#x{ord(c):x};" for c in f"Cookie: sessionid={SESSION_CORE}"),
        "entity_cookie_list": html.escape(json.dumps([{"name": "sessionid", "value": SESSION},
                                                       {"name": "csrftoken", "value": CSRF}])),
        "entity_inside_a_page": f"<html><body><pre>{html.escape(body)}</pre></body></html>",
    }


FORM_NAMES = sorted(encoded_forms())
SECRET_CORES = (PASSWORD, SESSION_CORE, CSRF, urllib.parse.quote(PASSWORD, safe=""))


@pytest.mark.parametrize("name", FORM_NAMES)
@pytest.mark.parametrize("fn", ["redact", "redact_html"])
def test_encoded_cookie_and_json_strings_lose_their_secrets(sh, name, fn):
    raw = encoded_forms()[name]
    out = getattr(sh, fn)(raw)
    leftovers = gone(out, *SECRET_CORES) + gone(html.unescape(urllib.parse.unquote(out)), PASSWORD, SESSION_CORE, CSRF)
    assert leftovers == [], (name, out)
    assert getattr(sh, fn)(out) == out


@pytest.mark.parametrize("name", FORM_NAMES)
def test_contains_secret_is_true_for_the_raw_encoded_forms_and_false_after_redaction(sh, name):
    raw = encoded_forms()[name]
    assert sh.contains_secret(raw) is True
    assert sh.contains_secret(sh.redact_html(raw)) is False


# ---------------------------------------------------------------------------------------------------------
# enc_password in JSON and form bodies
# ---------------------------------------------------------------------------------------------------------
ENC_BODIES = {
    "json": json.dumps({"username": "clip.owner", "enc_password": ENC, "queryParams": "{}"}),
    "json_pretty": json.dumps({"username": "clip.owner", "enc_password": ENC}, indent=2),
    "form": f"username=clip.owner&enc_password={urllib.parse.quote(ENC, safe='')}&queryParams=%7B%7D&optIntoOneTap=false",
    "form_unquoted": f"username=clip.owner&enc_password={ENC}&optIntoOneTap=false",
    "json_in_a_log_line": json.dumps({"msg": "login request", "body": json.dumps({"enc_password": ENC})}),
    "repr": repr({"username": "clip.owner", "enc_password": ENC}),
    "header_dump": f"content-type: application/x-www-form-urlencoded\n\nenc_password={urllib.parse.quote(ENC, safe='')}",
}


@pytest.mark.parametrize("name", sorted(ENC_BODIES))
def test_enc_password_values_are_removed(sh, name):
    raw = ENC_BODIES[name]
    out = sh.redact(raw)
    assert gone(out, ENC_CORE, urllib.parse.quote(ENC_CORE, safe=""), "1733000000") == [], out
    assert "enc_password" in out, "the key stays, only the value goes"
    assert sh.redact(out) == out
    assert sh.contains_secret(raw) is True and sh.contains_secret(out) is False


# ---------------------------------------------------------------------------------------------------------
# "token <value>"
# ---------------------------------------------------------------------------------------------------------
TOKEN_TEXTS = [
    f"Authorization: token {TOKEN}",
    f"retrying with token {TOKEN} after a 401",
    f"curl -H 'Authorization: token {TOKEN}' https://api.example.net/v1/me",
    f"got token {TOKEN}, expires soon",
    f"Token {TOKEN} rejected",
]


@pytest.mark.parametrize("text", TOKEN_TEXTS)
def test_token_followed_by_a_value_loses_the_value(sh, text):
    out = sh.redact(text)
    assert TOKEN not in out, out
    assert sh.contains_secret(text) is True and sh.contains_secret(out) is False


@pytest.mark.parametrize("text", ["token expired, retrying", "the token field was empty on the form",
                                  "refresh token flow is not used here"])
def test_the_word_token_in_ordinary_prose_survives(sh, text):
    assert sh.redact(text) == text
