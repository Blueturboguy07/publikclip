"""The Vyro client is built from a signed-in profile without an error.

Public contract: submit.vyro.build_vyro_client(cfg) returns (api, owned_resource, pace_fn), or three
Nones when nothing is signed in. The profile holds either a session cookie on disk or a page that
sends a Bearer token. The browser is faked and HTTP is answered locally: nothing goes online.
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import httpx
import pytest

from autoclip import connections
from autoclip.submit import vyro as submit_vyro

TOKEN = "eyJ-token-for-this-test"
SESSION = "s%3Asession-for-this-test"


class Page:
    """A signed-in profile's page. With `token` set it calls the API with it on every load."""

    def __init__(self, token):
        self.token, self.listeners, self.url = token, [], "about:blank"

    def on(self, event, handler):
        if event == "request":
            self.listeners.append(handler)

    def remove_listener(self, event, handler):
        if handler in self.listeners:
            self.listeners.remove(handler)

    def goto(self, url, **_):
        self.url = url
        if self.token:
            request = SimpleNamespace(url="https://api.vyro.com/social-accounts/me", method="GET",
                                      headers={"authorization": f"Bearer {self.token}"})
            for handler in list(self.listeners):
                handler(request)

    reload = wait_for_load_state = wait_for_timeout = lambda self, *a, **k: None

    def evaluate(self, *a, **k):
        return None


@pytest.fixture
def signed_in(make_env, monkeypatch):
    def make(*, cookie=None, token=None):
        env = make_env()
        network = Path(connections.profile_dir_for(env.cfg, "vyro")) / "Default" / "Network"
        network.mkdir(parents=True, exist_ok=True)
        jar = sqlite3.connect(str(network / "Cookies"))
        jar.execute("CREATE TABLE cookies(host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, "
                    "last_access_utc INTEGER)")
        if cookie:
            jar.execute("INSERT INTO cookies VALUES ('.vyro.com', 'vyro_sid', ?, X'', 100)", (cookie,))
        jar.commit()
        jar.close()

        @contextmanager
        def open_profile(*a, **k):
            page = Page(token)
            yield SimpleNamespace(pages=[page], cookies=lambda *a, **k: []), page

        monkeypatch.setattr("autoclip.post.browser.open_profile", open_profile)
        return env

    return make


def close(owned):
    if owned is not None and hasattr(owned, "close"):
        owned.close()


def test_client_from_the_profiles_session_cookie(signed_in, monkeypatch):
    env = signed_in(cookie=SESSION)
    sent = []

    def send(self, request, **_):
        sent.append(request)
        if request.url.path.endswith("/auth/refresh"):  # Vyro trades the session cookie for a token
            signed = SESSION in request.headers.get("cookie", "")
            return httpx.Response(200 if signed else 401, json={"accessToken": TOKEN} if signed else {},
                                  request=request)
        return httpx.Response(200, json={"data": []}, request=request)

    monkeypatch.setattr(httpx.Client, "send", send)
    api, owned, pace = submit_vyro.build_vyro_client(env.cfg)
    try:
        assert api is not None and callable(pace)
        assert api.request_json("GET", "/social-accounts/me") == (200, {"data": []})
        assert {r.url.host for r in sent} == {"api.vyro.com"}
        assert sent[-1].headers.get("authorization") == f"Bearer {TOKEN}"
    finally:
        close(owned)


def test_client_from_the_token_the_signed_in_page_sends(signed_in):
    env = signed_in(token=TOKEN)
    api, owned, pace = submit_vyro.build_vyro_client(env.cfg)
    try:
        assert api is not None and callable(pace)
    finally:
        close(owned)


def test_no_client_when_the_profile_is_not_signed_in(signed_in):
    env = signed_in()
    assert submit_vyro.build_vyro_client(env.cfg) == (None, None, None)
