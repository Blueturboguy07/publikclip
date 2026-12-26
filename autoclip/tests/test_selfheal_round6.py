"""Round 6 of blind testing, self-heal side (SELF_IMPROVE.md H5, H7, 4.4, 4.5, 4.7, section 5).

* Control characters, bidi controls and em dashes in a lane or a context source never reach needs-you.md, the digest
  or the logs.
* No em or en dash is stored in error_norm or anywhere in a bundle.
* Redaction of Instagram session cookies by name, `--password X`, a localStorage sess/token pair, a netrc password
  and a short X-CSRFToken inside a repr dict.
"""
from __future__ import annotations

import importlib
import json
import re
from datetime import timedelta

import pytest

from loopclock import FakeClock
from selfimprovekit import NOW, all_log_text, capture_n, needs_you_text, raised, read_bundle, _throw

EM = chr(0x2014)
EN = chr(0x2013)
ESC = "\x1b"
RLO = "‮"
BAD_TERMINAL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c\u2014]")


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def env(make_env):
    return make_env()


@pytest.fixture
def clock(monkeypatch):
    return FakeClock(NOW + timedelta(hours=1)).install(monkeypatch)


# ---------------------------------------------------------------------------------------------------------
# hostile lane and context.source
# ---------------------------------------------------------------------------------------------------------
SOURCE = f"evil{ESC}[31m{RLO}{EM}src"
LANES = {
    "submit-lane": f"submit:{SOURCE}",
    "post-lane": f"post:inst{ESC}[2J{RLO}agram{EM}x",
    "join-lane": f"join:{ESC}]0;pwned\x07{EM}{RLO}vyro",
}


def strings_of(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from strings_of(k)
            yield from strings_of(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from strings_of(v)


def mute_hostile(env, lane):
    res = capture_n(env.conn, env.cfg, 3, stage="submit" if lane.startswith("submit") else "post", lane=lane,
                    message="could not find the Share button on the page",
                    context={"source": SOURCE, "campaign_id": "cr-1", "platform": "instagram"})
    return res[-1]


@pytest.mark.parametrize("name", list(LANES))
def test_control_bidi_and_em_dash_in_a_lane_never_reach_needs_you_the_digest_or_logs(sh, env, clock, name):
    from autoclip import digest

    mute_hostile(env, LANES[name])
    needs = needs_you_text(env.cfg)
    logs = all_log_text(env.cfg)
    log_values = [s for line in logs.splitlines() if line.strip() for s in strings_of(json.loads(line))]
    built = digest.build(env.conn, env.cfg)
    owner_items = "\n".join(digest.needs_owner(env.conn, env.cfg, NOW + timedelta(hours=1)))
    for where, text in (("needs-you.md", needs), ("raw log text", logs), ("log values", "\n".join(log_values)),
                        ("digest", built), ("digest needs_owner", owner_items)):
        found = sorted({hex(ord(c)) for c in BAD_TERMINAL.findall(text)})
        assert not found, f"{where} holds {found}"
    assert "stopped after" in needs, "the owner is still told the lane stopped"


def test_the_readable_part_of_a_hostile_lane_is_still_named(sh, env, clock):
    mute_hostile(env, LANES["post-lane"])
    needs = needs_you_text(env.cfg)
    assert "agram" in needs and "post:" in needs


def test_a_hostile_context_source_does_not_reach_the_logs_either(sh, env, clock):
    mute_hostile(env, LANES["submit-lane"])
    logs = all_log_text(env.cfg)
    assert not BAD_TERMINAL.search("\n".join(s for line in logs.splitlines() if line.strip()
                                             for s in strings_of(json.loads(line))))


# ---------------------------------------------------------------------------------------------------------
# no em or en dash in stored error text or bundles
# ---------------------------------------------------------------------------------------------------------
DASHED = f"could not find the Share button {EM} waiting for selector {EN} giving up {EM}{EN} now"


def dash_free(text: str) -> bool:
    return EM not in text and EN not in text and "\\u2014" not in text.lower() and "\\u2013" not in text.lower()


def test_a_message_with_em_and_en_dashes_is_stored_without_them(sh, env):
    res = sh.capture(env.conn, env.cfg, "post", message=DASHED, lane="post:instagram", now=NOW)
    assert res.bundle_path is not None
    row = dict(env.conn.execute("SELECT * FROM fix_signatures WHERE sig=?", (res.sig,)).fetchone())
    for col, value in row.items():
        assert dash_free(str(value)), f"fix_signatures.{col} holds a dash: {value!r}"
    text = res.bundle_path.read_text(encoding="utf-8")
    assert dash_free(text), "the bundle file holds an em or en dash"
    for s in strings_of(read_bundle(res.bundle_path)):
        assert EM not in s and EN not in s, s[:200]
    assert "Share button" in read_bundle(res.bundle_path)["error"]["message"], "the message is kept, only the dashes go"


def test_an_exception_with_dashes_leaves_none_in_the_traceback_or_the_bundle(sh, env):
    exc = raised(_throw, RuntimeError(f"unexpected page {EM} login wall {EN} again"))
    res = sh.capture(env.conn, env.cfg, "post", exc, lane="post:instagram", now=NOW)
    assert res is not None and res.bundle_path is not None
    bundle = read_bundle(res.bundle_path)
    assert dash_free(res.bundle_path.read_text(encoding="utf-8"))
    assert EM not in bundle["traceback"] and EN not in bundle["traceback"]
    assert "unexpected page" in bundle["error"]["message"]


def test_every_stored_error_norm_is_dash_free_after_repeated_captures(sh, env):
    for i in range(3):
        sh.capture(env.conn, env.cfg, "post", message=DASHED, lane="post:instagram", now=NOW + timedelta(minutes=i))
    norms = [r[0] for r in env.conn.execute("SELECT error_norm FROM fix_signatures")]
    assert norms and all(dash_free(n) for n in norms)


# ---------------------------------------------------------------------------------------------------------
# redaction
# ---------------------------------------------------------------------------------------------------------
COOKIES = {
    "xs": "12%3Aa1B2c3D4e5F6g7%3A2%3A1700000000%3A-1%3A9876",
    "datr": "aB3dE5gH7jK9mN1pQ3sT5vW7",
    "rur": "CLN,12345678901,1733000000:01f7a1b2c3d4e5f6a7b8",
    "shbid": "1234,12345678901,1733000000:01f7c9d0e1f2a3b4c5d6e7f8",
    "ds_user_id": "12345678901",
}
COOKIE_FORMS = [
    "{k}={v}",
    "document.cookie: {k}={v}; Path=/; Secure",
    'cookie {k}="{v}" was set',
    "[{{'name': '{k}', 'value': '{v}'}}]",
    '[{{"name": "{k}", "value": "{v}", "domain": ".instagram.com"}}]',
    '[{{\\"name\\": \\"{k}\\", \\"value\\": \\"{v}\\"}}]',
    "{k}: {v}",
]


@pytest.mark.parametrize("form", COOKIE_FORMS)
@pytest.mark.parametrize("key", list(COOKIES))
def test_instagram_session_cookies_are_redacted_by_name(sh, key, form):
    value = COOKIES[key]
    out = sh.redact(f"request failed with {form.format(k=key, v=value)} at the login step")
    assert value not in out, out
    assert "request failed with" in out  # (a `Cookie:` style line is redacted to its end, so no tail check)


def test_all_five_cookies_in_one_header_style_string_are_redacted(sh):
    text = "navigating with " + "; ".join(f"{k}={v}" for k, v in COOKIES.items()) + " to the feed"
    out = sh.redact(text)
    assert not [v for v in COOKIES.values() if v in out], out
    assert "navigating with" in out and "to the feed" in out


def test_plain_words_that_look_like_cookie_names_are_left_alone(sh):
    text = "grid size xs and rur units, a shbid column and the datr header are documented"
    assert sh.redact(text) == text


PASSWORD = "hunter2xyz-Pl4nted"
CLI_FORMS = [
    f"run login --user bob --password {PASSWORD} --verbose",
    f"run login --user bob --password={PASSWORD}",
    f"cmd: ['tool', '--password', '{PASSWORD}', '--user', 'bob']",
    f'subprocess failed: "tool" "--password" "{PASSWORD}"',
    f"run login --passwd {PASSWORD}",
]


@pytest.mark.parametrize("text", CLI_FORMS)
def test_a_password_given_on_the_command_line_is_redacted(sh, text):
    out = sh.redact(text)
    assert PASSWORD not in out, out
    assert "bob" in out or "tool" in out or "login" in out


SESS, TOKEN = "q1w2e3r4t5y6u7i8", "z9x8c7v6b5n4m3"
STORAGE_FORMS = [
    f'localStorage = {{"sess": "{SESS}", "token": "{TOKEN}"}}',
    f"localStorage = {{'sess': '{SESS}', 'token': '{TOKEN}'}}",
    f"localStorage.setItem('sess', '{SESS}'); localStorage.setItem('token', '{TOKEN}')",
    f"localStorage: sess={SESS} token={TOKEN}",
    f'storage state {{"origins": [{{"localStorage": [{{"name": "sess", "value": "{SESS}"}}, '
    f'{{"name": "token", "value": "{TOKEN}"}}]}}]}}',
]


@pytest.mark.parametrize("text", STORAGE_FORMS)
def test_a_local_storage_sess_and_token_pair_is_redacted(sh, text):
    out = sh.redact(text)
    assert SESS not in out and TOKEN not in out, out


NETRC_PASSWORD = "s3cr3tPassw0rd"
NETRC_FORMS = [
    f"machine api.instagram.example login bob password {NETRC_PASSWORD}",
    f"machine api.instagram.example\n  login bob\n  password {NETRC_PASSWORD}\n",
    f"default login bob password {NETRC_PASSWORD} account x",
    f"netrc says: machine example.org login alice password {NETRC_PASSWORD}",
]


@pytest.mark.parametrize("text", NETRC_FORMS)
def test_a_netrc_password_is_redacted(sh, text):
    out = sh.redact(text)
    assert NETRC_PASSWORD not in out, out
    assert "machine" in out or "default" in out


CSRF = "aB3dE5"
CSRF_FORMS = [
    f"headers {{'X-CSRFToken': '{CSRF}', 'Accept': '*/*'}}",
    f'headers {{"X-CSRFToken": "{CSRF}", "Accept": "*/*"}}',
    f"headers: {{'x-csrftoken': '{CSRF}'}}",
    f"X-CSRFToken: {CSRF}",
    f"request headers dict(X-CSRFToken='{CSRF}', Accept='*/*')",
    f"headers {{'X-CSRFToken': '{CSRF}'}}".replace("'", '\\"'),
]


@pytest.mark.parametrize("text", CSRF_FORMS)
def test_a_short_csrf_token_header_in_a_repr_dict_is_redacted(sh, text):
    out = sh.redact(text)
    assert CSRF not in out, out


@pytest.mark.parametrize("text", CLI_FORMS + STORAGE_FORMS + NETRC_FORMS + CSRF_FORMS +
                         [f.format(k=k, v=v) for f in COOKIE_FORMS for k, v in COOKIES.items()])
def test_every_new_redaction_is_idempotent(sh, text):
    once = sh.redact(text)
    assert sh.redact(once) == once


def test_a_captured_message_with_all_of_them_leaves_none_in_the_bundle(sh, env):
    message = ("could not find the Share button; context: " + "; ".join(f"{k}={v}" for k, v in COOKIES.items())
               + f"; run --password {PASSWORD}; localStorage = {{'sess': '{SESS}', 'token': '{TOKEN}'}}; "
               f"machine h login u password {NETRC_PASSWORD}; headers {{'X-CSRFToken': '{CSRF}'}}")
    res = sh.capture(env.conn, env.cfg, "post", message=message, lane="post:instagram", now=NOW)
    assert res is not None
    stored = [all_log_text(env.cfg), needs_you_text(env.cfg)]
    if res.bundle_path is not None:
        stored.append(res.bundle_path.read_text(encoding="utf-8"))
    stored += [" ".join(str(v) for v in tuple(r)) for r in env.conn.execute("SELECT * FROM fix_signatures")]
    text = "\n".join(stored)
    for secret in (*COOKIES.values(), PASSWORD, SESS, TOKEN, NETRC_PASSWORD, CSRF):
        assert secret not in text, f"{secret!r} stored"
