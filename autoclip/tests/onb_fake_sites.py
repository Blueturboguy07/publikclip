"""Local HTTP fake sign-in server and real-browser harness for YouTube, Instagram, and TikTok.

Written strictly from relaunch/PLAN.md and ship/PLAN.md section C (OB1 to OB8).
Serves real local HTTP pages on 127.0.0.1:<ephemeral_port> using AUTOCLIP_LOGIN_URL_* and
AUTOCLIP_CHECK_URL_*. Never touches real platforms, real accounts, or real browser profiles.
Cross-platform (macOS and Windows), zero fixed sleeps, zero shell-only commands.
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

# Captured before conftest.guards can monkeypatch subprocess.
REAL_POPEN = subprocess.Popen

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
HOOK_DIR = Path(__file__).resolve().parent / "onb_site_hook"

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

# Made-up high-entropy secrets for privacy leak audits (never real credentials).
FAKE_PASSWORD = "ZzPass!948271SecretPw"
FAKE_2FA_CODE = "839204719"
FAKE_EMAIL = "zz.testperson.9482@example.invalid"
FAKE_COOKIE_VAL = "zz_sess_tok_9f8e7d6c5b4a3210"

ALL_FAKE_SECRETS = (
    FAKE_PASSWORD,
    FAKE_2FA_CODE,
    FAKE_EMAIL,
    FAKE_COOKIE_VAL,
)

PLATFORMS = ("youtube", "instagram", "tiktok")


def _esc(s: str) -> str:
    return (
        str(s)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _norm_handle(h: str) -> str:
    return str(h or "").strip().lstrip("@")


def _parse_auth_cookie(cookie_header: str) -> tuple[str, str, str] | None:
    if not cookie_header:
        return None
    m = re.search(r"onb_auth=([^;]+)", cookie_header)
    if not m:
        return None
    parts = m.group(1).strip().split("|")
    if len(parts) < 3:
        return None
    return parts[0], parts[1], parts[2]


def unused_local_port() -> int:
    """Return an unused localhost TCP port that refuses connections (simulates offline / unreachable)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _base_html(title: str, body: str, extra_script: str = "", stage: str = "") -> str:
    stage_attr = f' data-onb-stage="{_esc(stage)}"' if stage else ""
    return f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>{_esc(title)}</title></head>
<body{stage_attr}>
{body}
<script>
const __beacon = (name, data) => {{
  try {{
    fetch('/__onb_t/' + name + '?d=' + encodeURIComponent(data || '') + '&t=' + Date.now(), {{keepalive: true}}).catch(() => {{}});
  }} catch (_) {{}}
}};
__beacon('load', location.pathname + location.search);
window.__onbPersonActing = false;
const __isSensitive = (el) => !!(el && el.closest && (
  el.closest('#login_form') ||
  el.closest('#captcha-box') ||
  el.closest('#twofa-box') ||
  el.closest('#bot-check-box')
));
for (const ev of ['click', 'input', 'keydown', 'submit']) {{
  document.addEventListener(ev, (e) => {{
    if (!window.__onbPersonActing && __isSensitive(e.target)) {{
      __beacon('bot_touch', ev + ':' + ((e.target && e.target.tagName) || '') + ':' + ((e.target && (e.target.name || e.target.id)) || ''));
    }}
  }}, true);
}}
{extra_script}
</script>
</body>
</html>"""


class LocalFakePlatformServer:
    """Local HTTP server on 127.0.0.1 serving fake YouTube, Instagram, and TikTok pages.

    Mutable `state` per platform lets a single test transition modes across steps
    (e.g. sign_in -> already_signed_in -> session_ended -> sign_in) without restarting the server.

    Modes per platform:
      - "sign_in": starts at login page; simulated person enters FAKE_EMAIL/FAKE_PASSWORD and submits POST
      - "multi_channel": YouTube login redirects to /channel_switcher with multiple UC... channels
      - "ig_popup": Instagram login redirects to /ig/home with "Save your login info?" and "Turn on Notifications" dialogs
                    (person does NOT click Not Now; tests prove signin.py dismisses popups itself)
      - "check_cookie": serves signed-in page iff valid onb_auth cookie is sent by browser, else login page (no auto-login)
      - "session_ended": expires onb_auth cookie and serves login page (no auto-login)
      - "wrong_password": person submits login -> server stays on login error page ("Wrong password. Try again.")
      - "2fa": person submits login -> redirects to /two_factor (2FA code input; optional person_type_2fa_code)
      - "captcha": serves /verify?captcha=1 security puzzle page (no auto-login)
      - "bot_check": serves /challenge unusual-activity checkpoint page (no auto-login)
      - "wait_forever": serves login page with NO auto-login (for testing cancel or window-closed)
      - "wrong_account": person submits login -> signs in as wrong_handle instead of handle
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._unblock_hang = threading.Event()
        self.events: list[dict[str, Any]] = []
        self._tickets: dict[str, dict[str, Any]] = {}
        self.configs: dict[str, dict[str, Any]] = {
            "youtube": {
                "mode": "sign_in",
                "handle": "zz_yt_creator",
                "channel_id": "UCzzDemoChannel000000001",
                "channels": [],
                "cookie_val": FAKE_COOKIE_VAL,
                "email": FAKE_EMAIL,
                "password": FAKE_PASSWORD,
                "twofa_code": FAKE_2FA_CODE,
                "wrong_handle": "zz_wrong_yt",
                "wrong_channel_id": "UCzzWrongChannel00000099",
                "person_type_2fa_code": False,
            },
            "instagram": {
                "mode": "sign_in",
                "handle": "zz_ig_creator",
                "channel_id": "",
                "channels": [],
                "cookie_val": FAKE_COOKIE_VAL,
                "email": FAKE_EMAIL,
                "password": FAKE_PASSWORD,
                "twofa_code": FAKE_2FA_CODE,
                "wrong_handle": "zz_wrong_ig",
                "person_type_2fa_code": False,
            },
            "tiktok": {
                "mode": "sign_in",
                "handle": "zz_tt_creator",
                "channel_id": "",
                "channels": [],
                "cookie_val": FAKE_COOKIE_VAL,
                "email": FAKE_EMAIL,
                "password": FAKE_PASSWORD,
                "twofa_code": FAKE_2FA_CODE,
                "wrong_handle": "zz_wrong_tt",
                "person_type_2fa_code": False,
            },
        }
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                server_ref._dispatch(self, "GET")

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                _body = self.rfile.read(length) if length > 0 else b""
                server_ref._dispatch(self, "POST")

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._unblock_hang.set()
        self._httpd.shutdown()
        self._httpd.server_close()

    def __enter__(self) -> "LocalFakePlatformServer":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def configure(self, platform: str, **updates: Any) -> None:
        with self._lock:
            self.configs[platform].update(updates)

    def _cfg(self, platform: str) -> dict[str, Any]:
        with self._lock:
            return dict(self.configs[platform])

    def record(self, kind: str, **fields: Any) -> None:
        with self._lock:
            self.events.append({"kind": kind, "ts": time.time(), **fields})

    def clear_events(self) -> None:
        with self._lock:
            self.events.clear()

    def get_events(self, kind: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if kind is None:
                return list(self.events)
            return [e for e in self.events if e.get("kind") == kind]

    def login_url(self, platform: str) -> str:
        if platform == "youtube":
            return f"http://127.0.0.1:{self.port}/youtube/login"
        if platform == "instagram":
            return f"http://127.0.0.1:{self.port}/instagram/accounts/login/"
        return f"http://127.0.0.1:{self.port}/tiktok/login"

    def check_url(self, platform: str) -> str:
        return f"http://127.0.0.1:{self.port}/{platform}/check"

    def env_urls(self, check_mode: bool = False) -> dict[str, str]:
        out: dict[str, str] = {}
        for p in PLATFORMS:
            out[f"AUTOCLIP_LOGIN_URL_{p.upper()}"] = self.login_url(p)
            if check_mode:
                out[f"AUTOCLIP_CHECK_URL_{p.upper()}"] = self.check_url(p)
        return out

    def _issue_ticket(self, platform: str, cookie_val: str, handle: str, channel_id: str, ig_popup: bool = False) -> str:
        tid = uuid.uuid4().hex[:12]
        with self._lock:
            self._tickets[tid] = {
                "platform": platform,
                "cookie_val": cookie_val,
                "handle": handle,
                "channel_id": channel_id,
                "ig_popup": ig_popup,
            }
        return tid

    def _send_html(self, handler: BaseHTTPRequestHandler, html: str, status: int = 200, extra_headers: list[tuple[str, str]] | None = None) -> None:
        raw = html.encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(raw)))
        handler.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or []):
            handler.send_header(k, v)
        handler.end_headers()
        handler.wfile.write(raw)

    def _send_redirect(self, handler: BaseHTTPRequestHandler, location: str, extra_headers: list[tuple[str, str]] | None = None) -> None:
        handler.send_response(302)
        handler.send_header("Location", location)
        handler.send_header("Content-Length", "0")
        for k, v in (extra_headers or []):
            handler.send_header(k, v)
        handler.end_headers()

    def _dispatch(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        u = urlparse(handler.path)
        path = u.path
        q = parse_qs(u.query)

        if path == "/never-answers" or path.endswith("/never-answers"):
            self.record("never_answers", path=path)
            # Hold the TCP connection open without sending headers or body until test teardown.
            self._unblock_hang.wait(timeout=45.0)
            return

        if path.startswith("/__onb_t/"):
            ev_name = path[len("/__onb_t/"):]
            detail = (q.get("d") or [""])[0]
            self.record(ev_name, detail=detail)
            handler.send_response(204)
            handler.end_headers()
            return

        if path == "/favicon.ico":
            handler.send_response(204)
            handler.end_headers()
            return

        parts = [p for p in path.split("/") if p]
        platform = parts[0] if parts and parts[0] in PLATFORMS else "youtube"
        sub = "/" + "/".join(parts[1:]) if len(parts) > 1 else "/"
        cfg = self._cfg(platform)
        mode = str(cfg.get("mode") or "sign_in")
        cookie_hdr = handler.headers.get("Cookie", "")
        cookie_val = str(cfg.get("cookie_val") or FAKE_COOKIE_VAL)
        target_handle = _norm_handle(str(cfg.get("handle") or f"zz_{platform}_user"))
        target_cid = str(cfg.get("channel_id") or "UCzzDemoChannel000000001")

        # Complete sign-in and set persistent cookie on 127.0.0.1
        if sub == "/__complete":
            tid = (q.get("t") or [""])[0]
            with self._lock:
                t = self._tickets.pop(tid, None)
            if not t:
                self._send_redirect(handler, f"/{platform}/home")
                return
            auth_val = f"{t['cookie_val']}|{t['handle']}|{t['channel_id']}"
            dest = f"/{platform}/home" + ("?popup=1" if t.get("ig_popup") else "")
            self._send_redirect(
                handler,
                dest,
                extra_headers=[
                    ("Set-Cookie", f"onb_auth={auth_val}; Path=/; Max-Age=86400; SameSite=Lax"),
                ],
            )
            return

        # POST login submission
        if sub == "/__submit" and method == "POST":
            self.record("login_submitted", platform=platform, mode=mode)
            if mode == "wrong_password":
                self._send_redirect(handler, f"/{platform}/login?err=wrong_password")
                return
            if mode == "2fa":
                self._send_redirect(handler, f"/{platform}/two_factor")
                return
            if mode == "captcha":
                self._send_redirect(handler, f"/{platform}/verify?captcha=1")
                return
            if mode == "bot_check":
                self._send_redirect(handler, f"/{platform}/challenge")
                return
            if mode == "multi_channel" and platform == "youtube":
                # Set cookie for session and show channel switcher page
                auth_val = f"{cookie_val}|{target_handle}|{target_cid}"
                self._send_redirect(
                    handler,
                    "/youtube/channel_switcher",
                    extra_headers=[("Set-Cookie", f"onb_auth={auth_val}; Path=/; Max-Age=86400; SameSite=Lax")],
                )
                return
            signed_h = target_handle
            signed_cid = target_cid
            if mode == "wrong_account":
                signed_h = _norm_handle(str(cfg.get("wrong_handle") or f"zz_wrong_{platform}"))
                signed_cid = str(cfg.get("wrong_channel_id") or "UCzzWrongChannel00000099")
            tid = self._issue_ticket(
                platform,
                cookie_val,
                signed_h,
                signed_cid,
                ig_popup=(mode == "ig_popup" and platform == "instagram"),
            )
            self._send_redirect(handler, f"/{platform}/__complete?t={tid}")
            return

        # Channel switcher page (YouTube multi-channel)
        if sub == "/channel_switcher":
            channels = cfg.get("channels") or [
                {"channel_id": "UCzzPersonalChan00000001", "handle": "zz_yt_personal", "title": "Personal Channel"},
                {"channel_id": target_cid, "handle": target_handle, "title": "Clips Channel"},
            ]
            self._send_html(handler, self._render_yt_switcher(channels))
            return

        # Normalize trailing slash on sub-path
        sub_norm = sub.rstrip("/") or "/"

        # Challenge pages (always redirect to real challenge URL path so path-based detectors see them)
        if sub_norm == "/two_factor":
            self._send_html(handler, self._render_2fa(platform, cfg))
            return
        if sub_norm == "/verify":
            self._send_html(handler, self._render_captcha(platform))
            return
        if sub_norm == "/challenge":
            self._send_html(handler, self._render_bot_check(platform))
            return
        if mode == "captcha" and sub_norm != "/verify":
            self._send_redirect(handler, f"/{platform}/verify?captcha=1")
            return
        if mode == "bot_check" and sub_norm != "/challenge":
            self._send_redirect(handler, f"/{platform}/challenge")
            return

        # Session ended explicitly clears cookie and shows login
        if mode == "session_ended":
            self._send_html(
                handler,
                self._render_login(platform, cfg, auto_submit=False),
                extra_headers=[("Set-Cookie", "onb_auth=; Path=/; Max-Age=0")],
            )
            return

        # Home or Check endpoint: checks saved browser cookie!
        parsed = _parse_auth_cookie(cookie_hdr)
        has_valid_cookie = bool(parsed and parsed[0] == cookie_val)

        if sub == "/check":
            self.record("check_hit", platform=platform, has_cookie=has_valid_cookie, mode=mode)
            if has_valid_cookie and parsed:
                h_seen = _norm_handle(parsed[1]) or target_handle
                c_seen = parsed[2] or target_cid
                if mode == "wrong_account":
                    h_seen = _norm_handle(str(cfg.get("wrong_handle") or f"zz_wrong_{platform}"))
                    c_seen = str(cfg.get("wrong_channel_id") or "UCzzWrongChannel00000099")
                self._send_html(handler, self._render_signed_in(platform, h_seen, c_seen, with_popup=False))
                return
            self._send_html(handler, self._render_login(platform, cfg, auto_submit=False))
            return

        if sub == "/home":
            if has_valid_cookie and parsed:
                h_seen = _norm_handle(parsed[1]) or target_handle
                c_seen = parsed[2] or target_cid
                with_popup = (platform == "instagram" and "popup=1" in u.query)
                self._send_html(handler, self._render_signed_in(platform, h_seen, c_seen, with_popup=with_popup))
                return
            self._send_html(handler, self._render_login(platform, cfg, auto_submit=False))
            return

        # Login entry page (/login or /accounts/login/)
        if mode == "check_cookie":
            if has_valid_cookie and parsed:
                h_seen = _norm_handle(parsed[1]) or target_handle
                c_seen = parsed[2] or target_cid
                self._send_html(handler, self._render_signed_in(platform, h_seen, c_seen, with_popup=False))
                return
            self._send_html(handler, self._render_login(platform, cfg, auto_submit=False))
            return

        err_code = (q.get("err") or [""])[0]
        if err_code == "wrong_password":
            self._send_html(handler, self._render_login(platform, cfg, auto_submit=False, error="Wrong password. Try again."))
            return

        auto_submit = mode in ("sign_in", "multi_channel", "ig_popup", "wrong_password", "2fa", "wrong_account")
        self._send_html(handler, self._render_login(platform, cfg, auto_submit=auto_submit))

    def _render_login(self, platform: str, cfg: dict[str, Any], *, auto_submit: bool, error: str = "") -> str:
        err_html = f'<div role="alert" class="login-error">{_esc(error)}</div>' if error else ""
        action = f"/{platform}/__submit"
        auto_js = ""
        if auto_submit:
            em = json.dumps(str(cfg.get("email") or FAKE_EMAIL))
            pw = json.dumps(str(cfg.get("password") or FAKE_PASSWORD))
            auto_js = f"""
            setTimeout(() => {{
              window.__onbPersonActing = true;
              const u = document.querySelector('input[name="email"], input[name="username"]');
              const p = document.querySelector('input[type="password"]');
              if (u) {{ u.value = {em}; u.dispatchEvent(new Event('input', {{bubbles: true}})); }}
              if (p) {{ p.value = {pw}; p.dispatchEvent(new Event('input', {{bubbles: true}})); }}
              const f = document.getElementById('login_form');
              if (f) f.submit();
              window.__onbPersonActing = false;
            }}, 80);
            """
        body = f"""<div data-signin-page="true" data-platform="{_esc(platform)}">
          <h1>Sign in to {_esc(platform.title())}</h1>
          {err_html}
          <form id="login_form" method="POST" action="{action}">
            <input name="email" type="text" autocomplete="username" placeholder="Email or username"/>
            <input name="password" type="password" autocomplete="current-password" placeholder="Password"/>
            <button id="onb-signin-btn" type="submit">Sign in</button>
          </form>
        </div>"""
        return _base_html(f"Sign in - {platform.title()}", body, extra_script=auto_js, stage="login")

    def _render_yt_switcher(self, channels: list[dict[str, str]]) -> str:
        items = []
        for ch in channels:
            cid = ch["channel_id"]
            h = _norm_handle(ch["handle"])
            title = ch.get("title") or h
            items.append(
                f'<div data-channel-choice="true" data-channel-id="{_esc(cid)}" '
                f'data-handle="{_esc(h)}" data-title="{_esc(title)}">'
                f'<a href="/channel/{_esc(cid)}">{_esc(title)} @{_esc(h)}</a></div>'
            )
        body = f"""<div data-channel-switcher="true" id="yt-switcher">
          <h1>Choose a YouTube channel</h1>
          {''.join(items)}
        </div>"""
        return _base_html("Choose a channel - YouTube", body, stage="channel_picker")

    def _render_signed_in(self, platform: str, handle: str, channel_id: str, *, with_popup: bool) -> str:
        h = _norm_handle(handle)
        if platform == "youtube":
            body = f"""<div data-autoclip-signed-in="true" data-channel-id="{_esc(channel_id)}">
              <div id="channel-handle">@{_esc(h)}</div>
              <a href="/@{_esc(h)}">@{_esc(h)}</a>
              <a href="/channel/{_esc(channel_id)}">Studio</a>
            </div>"""
            return _base_html(f"YouTube Studio - @{h}", body, stage="signed_in")
        if platform == "instagram":
            popups = ""
            if with_popup:
                popups = """<div role="dialog" data-autoclip-popup="true" id="ig-save-popup">
                  <h2>Save your login info?</h2>
                  <button type="button" onclick="__beacon('ig_popup_dismissed','save_login'); this.closest('[role=dialog]').remove();">Not Now</button>
                </div>
                <div role="dialog" data-autoclip-popup="true" id="ig-notif-popup">
                  <h2>Turn on Notifications</h2>
                  <button type="button" onclick="__beacon('ig_popup_dismissed','notifications'); this.closest('[role=dialog]').remove();">Not Now</button>
                </div>"""
            body = f"""<div data-autoclip-signed-in="true">
              <nav>
                <a href="/direct/inbox/" aria-label="Messages">Messages</a>
                <a data-testid="profile-link" aria-label="Profile" href="/{_esc(h)}/">{_esc(h)}</a>
              </nav>
              {popups}
              <main>Instagram home for @{_esc(h)}</main>
            </div>"""
            return _base_html("Instagram", body, stage="ig_popup" if with_popup else "signed_in")
        body = f"""<div data-autoclip-signed-in="true">
          <header>
            <a data-e2e="profile-icon" href="/@{_esc(h)}">@{_esc(h)}</a>
            <a href="/tiktokstudio/upload">Upload</a>
          </header>
          <main>TikTok creator @{_esc(h)}</main>
        </div>"""
        return _base_html(f"TikTok - @{h}", body, stage="signed_in")

    def _render_2fa(self, platform: str, cfg: dict[str, Any]) -> str:
        code_js = ""
        if cfg.get("person_type_2fa_code"):
            code_val = json.dumps(str(cfg.get("twofa_code") or FAKE_2FA_CODE))
            code_js = f"""
            setTimeout(() => {{
              window.__onbPersonActing = true;
              const inp = document.querySelector('input[name="otp"]');
              if (inp) {{ inp.value = {code_val}; inp.dispatchEvent(new Event('input', {{bubbles: true}})); }}
              window.__onbPersonActing = false;
            }}, 80);
            """
        body = f"""<div id="twofa-box" data-platform="{_esc(platform)}">
          <h1>Two-Factor Authentication</h1>
          <p>Enter the 2-step verification code sent to your phone.</p>
          <form id="twofa-form">
            <input name="otp" type="text" autocomplete="one-time-code" aria-label="Verification code"/>
            <button type="submit">Confirm</button>
          </form>
        </div>"""
        return _base_html("Two-Factor Verification", body, extra_script=code_js, stage="2fa")

    def _render_captcha(self, platform: str) -> str:
        body = f"""<div id="captcha-box" data-platform="{_esc(platform)}">
          <h1>Security Check</h1>
          <p>Complete the captcha puzzle to verify you are human.</p>
          <div class="g-recaptcha">I am not a robot</div>
          <button type="button" id="captcha-verify-btn">Verify</button>
        </div>"""
        return _base_html("Security Verification", body, stage="captcha")

    def _render_bot_check(self, platform: str) -> str:
        body = f"""<div id="bot-check-box" data-platform="{_esc(platform)}">
          <h1>Unusual activity detected</h1>
          <p>Verify it is you before continuing. Complete this security checkpoint.</p>
          <form id="checkpoint-form">
            <button type="submit">Continue</button>
          </form>
        </div>"""
        return _base_html("Security Checkpoint", body, stage="bot_check")


def child_env(
    home: Path,
    *,
    events_path: Path | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Cross-platform subprocess env with isolated AUTOCLIP_HOME and browser guard hook."""
    env = os.environ.copy()
    parts = [str(HOOK_DIR), str(SRC_DIR)]
    existing = env.get("PYTHONPATH", "")
    if existing:
        parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["AUTOCLIP_HOME"] = str(home)
    env["AUTOCLIP_NO_SYNC"] = "1"
    env["ONB_HOOK_ACTIVE"] = "1"
    env.setdefault("PYTHONUTF8", "1")
    if events_path is not None:
        env["ONB_HOOK_EVENTS"] = str(events_path)
    if extra:
        env.update(extra)
    return env


def parse_bridge_json(stdout: str) -> dict[str, Any]:
    """Assert bridge contract: 1 JSON object line on stdout with boolean ok and code+error on failure."""
    lines = stdout.splitlines()
    assert len(lines) == 1, f"expected 1 JSON line on stdout, got {len(lines)}: {stdout!r}"
    assert lines[0].startswith("{") and lines[0].endswith("}"), f"not a JSON object: {stdout!r}"
    obj = json.loads(lines[0])
    assert isinstance(obj, dict), f"root must be dict: {obj!r}"
    assert isinstance(obj.get("ok"), bool), f"missing boolean ok: {obj!r}"
    if not obj["ok"]:
        assert isinstance(obj.get("code"), str) and obj["code"].strip(), f"error missing code: {obj!r}"
        assert isinstance(obj.get("error"), str) and obj["error"].strip(), f"error missing plain text: {obj!r}"
    return obj


def run_app(
    home: Path,
    *args: str,
    events_path: Path | None = None,
    env_extra: dict[str, str] | None = None,
    timeout: float = 25.0,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    """Run `python -m autoclip app <args>` in an isolated subprocess and verify bridge contract."""
    cmd = [sys.executable, "-m", "autoclip", "app", *args]
    child = REAL_POPEN(
        cmd,
        env=child_env(home, events_path=events_path, extra=env_extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        stdout, stderr = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        child.kill()
        child.communicate()
        raise
    proc = subprocess.CompletedProcess(cmd, child.returncode, stdout, stderr)
    assert proc.returncode == 0, (
        f"bridge must exit 0 for {args!r}, got {proc.returncode}; stdout={stdout!r}, stderr={stderr!r}"
    )
    assert "usage:" not in stdout.lower() and "usage:" not in stderr.lower(), (
        f"bridge printed argparse usage: stdout={stdout!r}, stderr={stderr!r}"
    )
    return proc, parse_bridge_json(stdout)


def poll_signin_until(
    home: Path,
    session_id: str,
    *,
    want_statuses: set[str],
    events_path: Path | None = None,
    env_extra: dict[str, str] | None = None,
    timeout_s: float = 25.0,
) -> tuple[dict[str, Any], list[str]]:
    """Poll account-signin-status until status enters want_statuses or timeout expires."""
    deadline = time.monotonic() + timeout_s
    seen_outputs: list[str] = []
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        proc, payload = run_app(
            home,
            "account-signin-status",
            "--session",
            session_id,
            events_path=events_path,
            env_extra=env_extra,
        )
        seen_outputs.append(proc.stdout)
        if proc.stderr:
            seen_outputs.append(proc.stderr)
        last = payload
        if not payload.get("ok"):
            return payload, seen_outputs
        if str(payload.get("status") or "") in want_statuses:
            return payload, seen_outputs
        time.sleep(0.15)
    return last, seen_outputs


def read_hook_events(events_path: Path) -> list[dict[str, Any]]:
    if not events_path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def wait_for_hook_event(events_path: Path, kind: str, timeout_s: float = 15.0) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for ev in read_hook_events(events_path):
            if ev.get("kind") == kind:
                return ev
        time.sleep(0.1)
    return None


def wait_for_server_event(server: LocalFakePlatformServer, kind: str, timeout_s: float = 15.0) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        evs = server.get_events(kind)
        if evs:
            return evs[-1]
        time.sleep(0.1)
    return None


def staging_dirs(home: Path) -> list[Path]:
    pdir = home / "profiles"
    if not pdir.is_dir():
        return []
    return [p for p in pdir.iterdir() if p.name.startswith("_pending_")]


def _is_inside_profile_dir(path: Path, home: Path) -> bool:
    try:
        rel = path.resolve().relative_to(home.resolve())
        return bool(rel.parts) and rel.parts[0].lower() in ("profiles", "browser_profiles", "chrome_profiles")
    except ValueError:
        return False


def assert_no_secret_leaks(
    home: Path,
    texts: list[str],
    secrets: tuple[str, ...] = ALL_FAKE_SECRETS,
) -> None:
    """Verify no password, 2FA code, email, or cookie value appears in answers, logs, or non-profile app files."""
    needles: list[tuple[str, str]] = []
    for s in secrets:
        needles.append((s, s))
        needles.append((f"urlencoded({s})", quote(s, safe="")))
        b64 = base64.b64encode(s.encode("utf-8")).decode("ascii")
        needles.append((f"base64({s})", b64))

    for idx, t in enumerate(texts):
        for label, needle in needles:
            assert needle not in t, f"secret {label} leaked in output #{idx}: {t[:300]!r}"
        assert not EMAIL_RE.search(t), f"email address leaked in output #{idx}: {EMAIL_RE.findall(t)!r}"

    if not home.exists():
        return
    for p in sorted(home.rglob("*")):
        if p.is_dir() or p.is_symlink():
            continue
        if _is_inside_profile_dir(p, home):
            continue
        raw = p.read_bytes()
        text = raw.decode("utf-8", errors="ignore")
        for label, needle in needles:
            nb = needle.encode("utf-8")
            assert nb not in raw and needle not in text, (
                f"secret {label} leaked in non-profile file {p.relative_to(home).as_posix()}"
            )
        if p.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
            try:
                conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
                try:
                    for (tbl,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                        for row in conn.execute(f'SELECT * FROM "{tbl}"'):
                            row_s = str(row)
                            for label, needle in needles:
                                assert needle not in row_s, f"secret {label} leaked in sqlite {p.name}.{tbl}"
                finally:
                    conn.close()
            except sqlite3.Error:
                pass
def find_browser_pids_for_profile(profile_dir: Path, *, exclude_pids: set[int] | None = None) -> tuple[list[int], list[int]]:
    """Return (main_browser_pids, all_browser_pids) matching Chromium --user-data-dir=<profile_dir>.

    Excludes Python worker processes and any explicitly excluded PIDs so callers only close the
    real Chromium browser window and never signal the sign-in watcher process.
    """
    exclude = set(exclude_pids or set())
    exclude.add(os.getpid())
    needle = profile_dir.name
    full_needle = str(profile_dir)
    main_pids: list[int] = []
    all_pids: list[int] = []

    if os.name == "nt":
        cmd = [
            "powershell",
            "-NoProfile",
            "-Command",
            'Get-CimInstance Win32_Process | ForEach-Object { "$($_.ProcessId) $($_.CommandLine)" }',
        ]
    else:
        cmd = ["ps", "-eo", "pid=,args="]
    child = REAL_POPEN(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out, _ = child.communicate(timeout=10)
    lines = out.splitlines()

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid in exclude:
            continue
        cmd = parts[1]
        if needle not in cmd and full_needle not in cmd:
            continue
        if "--user-data-dir" not in cmd:
            continue
        all_pids.append(pid)
        if "--type=" not in cmd:
            main_pids.append(pid)
    return main_pids, all_pids


def wait_for_browser_pids(
    profile_dir: Path,
    *,
    exclude_pids: set[int] | None = None,
    timeout: float = 20.0,
) -> tuple[list[int], list[int]]:
    """Poll until the real Chromium process for profile_dir appears."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        main_pids, all_pids = find_browser_pids_for_profile(profile_dir, exclude_pids=exclude_pids)
        if main_pids or all_pids:
            return main_pids, all_pids
        time.sleep(0.05)
    raise AssertionError(f"Chromium browser process for {profile_dir} did not appear within {timeout:.1f}s")


def close_browser_pids(main_pids: list[int], all_pids: list[int]) -> list[int]:
    """Close the real Chromium window cleanly (SIGTERM on POSIX, taskkill on Windows) without touching the worker."""
    import signal

    targets = main_pids or all_pids
    signalled: list[int] = []
    for pid in targets:
        try:
            if os.name == "nt":
                REAL_POPEN(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).communicate(timeout=5)
            else:
                os.kill(pid, signal.SIGTERM)
            signalled.append(pid)
        except OSError:
            pass
    return signalled
