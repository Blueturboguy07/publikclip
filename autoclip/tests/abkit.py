"""Shared helpers for the desktop app JSON bridge (AB1 to AB12) test suites.

Written strictly from docs/INVARIANTS.md (AB1 to AB12), PLAN.md, and public entry points.
Captures real subprocess.Popen at import time (before conftest.guards patches subprocess)
solely to invoke `[sys.executable, "-m", "autoclip", "app", ...]` and harmless sleep children.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator

from winkit import read_file_or_locked_fingerprint

# Captured before conftest.guards monkeypatches subprocess during test execution.
REAL_POPEN = subprocess.Popen
REAL_OS_KILL = os.kill

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
STANDIN_LOOP_DIR = Path(__file__).resolve().parent / "standin_loop_pkg"

EM_DASH = chr(0x2014)

TWELVE_VERBS = (
    "status",
    "account-add",
    "account-connect",
    "account-check",
    "account-set",
    "account-remove",
    "bot-start",
    "bot-stop",
    "set-llm",
    "clip-set",
    "clip-job",
    "campaign-set",
)

ACCOUNT_KEYS = frozenset({
    "id",
    "platform",
    "handle",
    "state",
    "state_why",
    "active",
    "posting",
    "posts_today",
    "daily_cap",
    "views",
    "next_slot_at",
    "last_checked_at",
})

BOT_KEYS = frozenset({"installed", "running", "pid", "posting_on"})

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def acct_by_id(cfg: Any, aid: str) -> Any:
    """Look up an Account in cfg.accounts (list or dict)."""
    accounts = cfg.accounts
    if isinstance(accounts, dict):
        return accounts[aid]
    for a in accounts:
        if a.id == aid:
            return a
    raise KeyError(aid)


def seed_profile_dir(home: Path, rel: str = "profiles/ig1") -> Path:
    """Create a minimal non-empty Chrome profile folder under `home`."""
    p = Path(rel)
    if not p.is_absolute():
        p = home / p
    d = p / "Default"
    d.mkdir(parents=True, exist_ok=True)
    (d / "Preferences").write_text("{}", encoding="utf-8")
    return p


def bot_pid_record(pid: int, home: Path, cmd: list[str] | None = None) -> str:
    """Serialize a valid AB9 bot.pid JSON record."""
    resolved = str(home.resolve())
    return json.dumps({
        "pid": pid,
        "home": resolved,
        "started_at": "2026-12-20T15:00:00+00:00",
        "cmd": cmd or [sys.executable, "-m", "autoclip", "loop", "--home", resolved],
    })


@contextlib.contextmanager
def spawn_standin_loop(home: Path, *, write_pid: bool = False) -> Iterator[subprocess.Popen[str]]:
    """Start a harmless sleeping stand-in with real `[python, -m, autoclip, loop, --home, <home>]` argv."""
    resolved = str(home.resolve())
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(STANDIN_LOOP_DIR)
    env["AUTOCLIP_STANDIN_WAIT_STDIN"] = "1"
    child = REAL_POPEN(
        [sys.executable, "-m", "autoclip", "loop", "--home", resolved],
        cwd=str(STANDIN_LOOP_DIR),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        ready = child.stdout.readline().strip()
        if ready != "READY":
            err = child.stderr.read() if child.stderr else ""
            raise AssertionError(f"stand-in loop failed to start: ready={ready!r} err={err!r}")
        if write_pid:
            (home / "bot.pid").write_text(
                bot_pid_record(child.pid, home.resolve()),
                encoding="utf-8",
            )
        yield child
    finally:
        if child.stdin is not None:
            try:
                child.stdin.close()
            except OSError:
                pass
        if child.poll() is None:
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    child.kill()
                except OSError:
                    pass
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        for stream in (child.stdout, child.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def child_env(home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for running `python -m autoclip` as an isolated child process."""
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(SRC_DIR) + (os.pathsep + existing_pp if existing_pp else "")
    env["AUTOCLIP_HOME"] = str(home)
    env["AUTOCLIP_NO_SYNC"] = "1"
    env.setdefault("PYTHONUTF8", "1")
    if extra:
        env.update(extra)
    return env


def parse_single_json_line(stdout: str) -> dict[str, Any]:
    """Assert AB1: stdout is exactly one JSON object line."""
    lines = stdout.splitlines()
    assert len(lines) == 1, f"expected exactly 1 stdout line, got {len(lines)}: {stdout!r}"
    assert lines[0].startswith("{") and lines[0].endswith("}"), f"stdout is not a JSON object line: {stdout!r}"
    obj = json.loads(lines[0])
    assert isinstance(obj, dict), f"JSON root must be an object, got {type(obj).__name__}: {obj!r}"
    assert isinstance(obj.get("ok"), bool), f"missing boolean 'ok' key: {obj!r}"
    if not obj["ok"]:
        assert isinstance(obj.get("code"), str) and obj["code"].strip(), f"error missing code: {obj!r}"
        assert isinstance(obj.get("error"), str) and obj["error"].strip(), f"error missing plain error: {obj!r}"
    return obj


def run_bridge(
    home: Path,
    *args: str,
    env_extra: dict[str, str] | None = None,
    timeout: float = 20.0,
    use_home_flag: bool = False,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    """Run `python -m autoclip app <args>` in a separate process via saved REAL_POPEN and assert AB1."""
    if use_home_flag:
        cmd = [sys.executable, "-m", "autoclip", "--home", str(home), "app", *args]
    else:
        cmd = [sys.executable, "-m", "autoclip", "app", *args]
    child = REAL_POPEN(
        cmd,
        env=child_env(home, env_extra),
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
        f"AB1 violation: expected exit code 0 for {args!r}, got {proc.returncode}; "
        f"stdout={proc.stdout!r}, stderr={proc.stderr!r}"
    )
    assert "usage:" not in proc.stdout.lower(), f"AB1 violation: usage text on stdout: {proc.stdout!r}"
    assert "usage:" not in proc.stderr.lower(), f"AB1 violation: usage text on stderr: {proc.stderr!r}"
    payload = parse_single_json_line(proc.stdout)
    return proc, payload


def snapshot_dir(root: Path) -> dict[str, bytes]:
    """Return relative-path -> raw-bytes snapshot of every file under `root`."""
    if not root.exists():
        return {}
    out: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            out[rel] = f"SYMLINK:{os.readlink(p)}".encode("utf-8")
        elif p.is_dir():
            out[rel + "/"] = b"<DIR>"
        else:
            out[rel] = read_file_or_locked_fingerprint(p)
    return out


def assert_readonly_sqlite_snapshot(before: dict[str, bytes], after: dict[str, bytes], label: str) -> None:
    """Verify no files were created or mutated, allowing only empty SQLite WAL-mode mode=ro sidecars."""
    wal_sidecars = {"state.db-wal", "state.db-shm"}
    b_clean = {k: v for k, v in before.items() if k not in wal_sidecars}
    a_clean = {k: v for k, v in after.items() if k not in wal_sidecars}
    assert b_clean == a_clean, (
        f"{label}: mutated files: added={sorted(set(a_clean) - set(b_clean))}, "
        f"removed={sorted(set(b_clean) - set(a_clean))}, "
        f"changed={sorted(k for k in set(b_clean) & set(a_clean) if b_clean[k] != a_clean[k])}"
    )
    if "state.db-wal" in after and "state.db-wal" not in before:
        assert len(after["state.db-wal"]) == 0, f"{label}: non-empty state.db-wal written ({len(after['state.db-wal'])} bytes)"


@contextlib.contextmanager
def hold_loop_lock(lock_path: Path) -> Iterator[None]:
    """Hold an exclusive OS advisory lock on `lock_path` in a separate child process (cross-platform)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    helper = (
        "import os, sys, time\n"
        "p = sys.argv[1]\n"
        "f = open(p, 'a+b')\n"
        "if os.name == 'nt':\n"
        "    import msvcrt\n"
        "    f.seek(0); f.write(b'1'); f.flush(); f.seek(0)\n"
        "    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)\n"
        "else:\n"
        "    import fcntl\n"
        "    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "print('LOCKED', flush=True)\n"
        "time.sleep(60)\n"
    )
    child = REAL_POPEN(
        [sys.executable, "-c", helper, str(lock_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        line = child.stdout.readline().strip()
        if line != "LOCKED":
            err = child.stderr.read() if child.stderr else ""
            raise RuntimeError(f"hold_loop_lock failed to acquire {lock_path}: line={line!r} err={err!r}")
        yield
    finally:
        try:
            if os.name == "nt":
                child.kill()
            else:
                REAL_OS_KILL(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.communicate()


def make_old_state_db(db_path: Path, *, clip_id: str = "clip-legacy-1", clip_path: str | None = None) -> None:
    """Build a realistic pre-AB12 state.db whose `clips` table lacks `job_id` and `clip_index`."""
    from autoclip import config, db

    db_path.parent.mkdir(parents=True, exist_ok=True)
    clip_path = clip_path or str(db_path.parent / "legacy.mp4")
    cfg = config.load(db_path.parent)
    conn = db.connect(cfg)
    try:
        conn.executescript(
            """
            DROP TABLE clips;
            CREATE TABLE clips (
                id TEXT PRIMARY KEY,
                campaign_id TEXT,
                source_sha256 TEXT,
                path TEXT,
                json TEXT,
                score REAL DEFAULT 0,
                status TEXT DEFAULT 'ready',
                created_at TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO campaigns(id, source, url, json, score, status, fetched_at) VALUES (?,?,?,?,?,?,?)",
            (
                "cr-old",
                "contentrewards",
                "https://contentrewards.com/c/cr-old",
                json.dumps({"id": "cr-old", "source": "contentrewards", "title": "Old Camp", "platforms": ["instagram"]}),
                50.0,
                "joined",
                "2026-12-01T00:00:00+00:00",
            ),
        )
        conn.execute(
            "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
            ("sha-old", "cr-old", str(db_path.parent / "old.mp4"), "2026-12-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                clip_id,
                "cr-old",
                "sha-old",
                clip_path,
                json.dumps({"id": clip_id, "campaign_id": "cr-old", "source_sha256": "sha-old", "path": clip_path, "title": "Old clip"}),
                75.0,
                "ready",
                "2026-12-01T01:00:00+00:00",
            ),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


class FakeProc:
    def __init__(self, pid: int = 424242) -> None:
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode


class FakeSpawner:
    """Injectable spawner accepting whatever positional/keyword args the product passes."""

    def __init__(self, pid: int = 515151, error: Exception | None = None) -> None:
        self.pid = pid
        self.error = error
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> FakeProc:
        self.calls.append((args, dict(kwargs)))
        if self.error is not None:
            raise self.error
        return FakeProc(self.pid)


class _FakeResponse:
    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.ok = 200 <= status < 300


class _FakeLocator:
    def __init__(self, page: "FakePage", selector: str, idx: int = 0, filter_has: str | None = None) -> None:
        self._page = page
        self._selector = selector
        self._idx = idx
        self._filter_has = filter_has

    @property
    def first(self) -> "_FakeLocator":
        return _FakeLocator(self._page, self._selector, 0, self._filter_has)

    def nth(self, i: int) -> "_FakeLocator":
        return _FakeLocator(self._page, self._selector, i, self._filter_has)

    def filter(self, **kw: Any) -> "_FakeLocator":
        has = kw.get("has")
        has_sel = has._selector if isinstance(has, _FakeLocator) else str(has or kw.get("has_text") or "")
        return _FakeLocator(self._page, self._selector, self._idx, has_sel)

    def locator(self, sub: str) -> "_FakeLocator":
        return _FakeLocator(self._page, f"{self._selector} {sub}", 0, self._filter_has)

    def _matches(self) -> list[dict[str, Any]]:
        sel = self._selector.lower()
        fhas = (self._filter_has or "").lower()
        # Filter on dialog/overlay dismiss buttons should never match normal nav links
        if "role=dialog" in sel or "not now" in sel:
            return []
        out: list[dict[str, Any]] = []
        for el in self._page.elements:
            tokens = el.get("match_tokens", ())
            if any(tok in sel for tok in tokens):
                if fhas:
                    ftoks = el.get("filter_tokens", tokens)
                    if not any(ft in fhas for ft in ftoks):
                        continue
                out.append(el)
        return out

    def count(self) -> int:
        if self._selector == "body":
            return 1
        return len(self._matches())

    def all(self) -> list["_FakeLocator"]:
        return [_FakeLocator(self._page, self._selector, i, self._filter_has) for i in range(self.count())]

    def is_visible(self, timeout: Any = None) -> bool:
        return self.count() > 0

    def wait_for(self, state: Any = None, timeout: Any = None) -> None:
        if self.count() == 0:
            raise TimeoutError(f"selector not found: {self._selector}")

    def inner_text(self, timeout: Any = None) -> str:
        if self._selector == "body":
            return self._page.body
        m = self._matches()
        if self._idx < len(m):
            return str(m[self._idx].get("text", ""))
        return ""

    def text_content(self, timeout: Any = None) -> str:
        return self.inner_text(timeout=timeout)

    def get_attribute(self, name: str, timeout: Any = None) -> str | None:
        m = self._matches()
        if self._idx < len(m):
            return m[self._idx].get("attrs", {}).get(name)
        return None


class FakePage:
    """Realistic Playwright/Patchright page stand-in for `verb_account_check`."""

    def __init__(
        self,
        *,
        url: str,
        title: str = "",
        body: str = "",
        html: str = "",
        elements: list[dict[str, Any]] | None = None,
        cookies: list[dict[str, Any]] | None = None,
        eval_result: Any = None,
        goto_url: str | None = None,
    ) -> None:
        self.url = url
        self._goto_url = goto_url or url
        self._title = title
        self.body = body
        self._html = html or f"<html><head><title>{title}</title></head><body>{body}</body></html>"
        self.elements = list(elements or [])
        self._cookies = list(cookies or [])
        self._eval_result = eval_result
        self.gotos: list[str] = []

    @property
    def cookies(self) -> list[dict[str, Any]]:
        return self._cookies

    @cookies.setter
    def cookies(self, value: list[dict[str, Any]] | None) -> None:
        self._cookies = list(value or [])

    def goto(self, url: str, **_kw: Any) -> _FakeResponse:
        self.gotos.append(url)
        self.url = self._goto_url
        return _FakeResponse(200)

    def add_locator_handler(self, *_a: Any, **_kw: Any) -> None:
        return None

    def remove_locator_handler(self, *_a: Any, **_kw: Any) -> None:
        return None

    def wait_for_load_state(self, *_a: Any, **_kw: Any) -> None:
        return None

    def wait_for_timeout(self, *_a: Any, **_kw: Any) -> None:
        return None

    def title(self) -> str:
        return self._title

    def content(self) -> str:
        return self._html

    def inner_text(self, sel: str = "body", **_kw: Any) -> str:
        return self.locator(sel).inner_text()

    def locator(self, sel: str) -> _FakeLocator:
        return _FakeLocator(self, sel)

    def get_by_role(self, role: str, **kw: Any) -> _FakeLocator:
        return _FakeLocator(self, f"role={role} {kw}")

    def get_by_text(self, text: str, **kw: Any) -> _FakeLocator:
        return _FakeLocator(self, f"text={text}")

    def evaluate(self, script: str, *args: Any) -> Any:
        if callable(self._eval_result):
            return self._eval_result(script, *args)
        if self._eval_result is not None:
            return self._eval_result
        s = script.lower()
        if "href" in s or "queryselector" in s:
            for el in self.elements:
                href = el.get("attrs", {}).get("href")
                if href and not any(bad in href for bad in ("/direct/", "/accounts/", "/explore/", "/reels/")):
                    if "queryselectorall" in s:
                        return [href]
                    return href
        if "innertext" in s or "textcontent" in s:
            return self.body
        return None


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self.pages = [page]
        self.closed = False

    def new_page(self) -> FakePage:
        return self.pages[0]

    def cookies(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return list(self.pages[0]._cookies)

    def close(self) -> None:
        self.closed = True


def make_opener(page: FakePage, calls: list[tuple[tuple[Any, ...], dict[str, Any]]] | None = None):
    """Build an injectable context-manager opener matching `browser.open_profile`."""

    @contextlib.contextmanager
    def _opener(*args: Any, **kwargs: Any):
        if calls is not None:
            calls.append((args, kwargs))
        profile_dir = args[0] if args else kwargs.get("profile_dir")
        if profile_dir is not None:
            Path(profile_dir).expanduser().mkdir(parents=True, exist_ok=True)
        ctx = FakeContext(page)
        try:
            yield ctx, page
        finally:
            ctx.close()

    return _opener


def make_youtube_page(
    *,
    channel_id: str | None = None,
    handle: str | None = None,
    logged_out: bool = False,
    blocked: bool = False,
) -> FakePage:
    if logged_out:
        return FakePage(
            url="https://accounts.google.com/v3/signin/identifier",
            title="Sign in - Google Accounts",
            body="Sign in to continue to YouTube Studio",
            html='<html><body><form><input type="email" name="identifier"/>Sign in</form></body></html>',
            cookies=[],
            elements=[{"match_tokens": ("identifier", "signin", "sign in", "email", "login"), "text": "Sign in", "attrs": {"name": "identifier"}}],
        )
    if blocked:
        return FakePage(
            url="https://studio.youtube.com/checkpoint",
            title="Verify it's you",
            body="Verify it's you captcha unusual traffic",
            html="<html><body><div>Verify it's you</div><div id='captcha'>captcha</div></body></html>",
            cookies=[{"name": "SID", "value": "x", "domain": ".youtube.com"}],
            elements=[{"match_tokens": ("captcha", "verify", "checkpoint", "recaptcha"), "text": "Verify it's you", "attrs": {}}],
        )
    url = f"https://studio.youtube.com/channel/{channel_id}/videos" if channel_id else "https://studio.youtube.com/"
    h_str = f"@{handle.lstrip('@')}" if handle else ""
    body = f"Channel dashboard {h_str}".strip()
    html = f'<html><body><div id="channel-handle">{h_str}</div>'
    elems: list[dict[str, Any]] = []
    if handle:
        clean = handle.lstrip("@")
        html += f'<a href="https://www.youtube.com/@{clean}">@{clean}</a>'
        elems.append({
            "match_tokens": ("@", "handle", "youtube.com/@", "channel", "a[href"),
            "text": f"@{clean}",
            "attrs": {"href": f"https://www.youtube.com/@{clean}"},
        })
    html += "</body></html>"
    return FakePage(
        url=url,
        title="Channel dashboard - YouTube Studio",
        body=body,
        html=html,
        cookies=[
            {"name": "SID", "value": "sid_ok", "domain": ".youtube.com"},
            {"name": "SAPISID", "value": "sapisid_ok", "domain": ".youtube.com"},
            {"name": "__Secure-3PSID", "value": "psid_ok", "domain": ".youtube.com"},
        ],
        elements=elems,
    )


def make_instagram_page(
    *,
    handle: str | None = None,
    logged_out: bool = False,
    blocked: bool = False,
    ds_user_id: str | None = "987654321",
    cookies: list[dict[str, Any]] | None = None,
) -> FakePage:
    if logged_out:
        return FakePage(
            url="https://www.instagram.com/accounts/login/",
            title="Login - Instagram",
            body="Log into Instagram",
            html='<html><body><form><input name="username"/><input name="password" type="password"/><a href="/accounts/login/">Log in</a></form></body></html>',
            cookies=[],
            elements=[
                {"match_tokens": ('input[name="username"]', "/accounts/login/", "login_form"), "text": "Log in", "attrs": {"name": "username", "href": "/accounts/login/"}},
            ],
        )
    if blocked:
        return FakePage(
            url="https://www.instagram.com/challenge/12345/",
            title="Challenge - Instagram",
            body="Suspicious login attempt checkpoint verify your account",
            html="<html><body><div>checkpoint challenge verify</div></body></html>",
            cookies=[{"name": "sessionid", "value": "s1", "domain": ".instagram.com"}],
            elements=[{"match_tokens": ("challenge", "checkpoint", "captcha", "recaptcha"), "text": "checkpoint", "attrs": {}}],
        )
    elems: list[dict[str, Any]] = [
        {
            "match_tokens": ("/direct/inbox/", "inbox", "direct"),
            "filter_tokens": ("/direct/inbox/",),
            "text": "Messages",
            "attrs": {"href": "/direct/inbox/"},
        },
    ]
    html = '<html><body><nav><a href="/direct/inbox/">Messages</a>'
    body = "Home Messages"
    if handle:
        clean = handle.lstrip("@")
        html += f'<a href="/{clean}/" role="link"><img alt="{clean}\'s profile picture"/><span>Profile</span></a>'
        body += f" {clean} Profile"
        elems.append({
            "match_tokens": ("a[href]", "a[href", "profile", "nav a", clean.lower()),
            "filter_tokens": ("img", "aria-selected", "profile"),
            "text": "Profile",
            "attrs": {"href": f"/{clean}/", "alt": f"{clean}'s profile picture", "aria-label": "Profile"},
        })
    html += "</nav></body></html>"
    if cookies is not None:
        page_cookies = list(cookies)
    else:
        page_cookies = [{"name": "sessionid", "value": "ig_sess_ok", "domain": ".instagram.com"}]
        if ds_user_id is not None:
            page_cookies.append({"name": "ds_user_id", "value": ds_user_id, "domain": ".instagram.com"})
    return FakePage(
        url="https://www.instagram.com/",
        title="Instagram",
        body=body,
        html=html,
        cookies=page_cookies,
        elements=elems,
    )


def make_tiktok_page(
    *,
    handle: str | None = None,
    logged_out: bool = False,
    blocked: bool = False,
) -> FakePage:
    if logged_out:
        return FakePage(
            url="https://www.tiktok.com/login",
            title="Log in - TikTok",
            body="Log in to TikTok",
            html='<html><body><form><input name="username"/>Log in to TikTok</form></body></html>',
            cookies=[],
            elements=[{"match_tokens": ("login", "username"), "text": "Log in", "attrs": {"href": "/login"}}],
        )
    if blocked:
        return FakePage(
            url="https://www.tiktok.com/verify",
            title="Verify - TikTok",
            body="Drag the slider to fit the puzzle captcha",
            html="<html><body><div>captcha verify</div></body></html>",
            cookies=[],
            elements=[{"match_tokens": ("captcha", "verify", "recaptcha"), "text": "captcha", "attrs": {}}],
        )
    elems: list[dict[str, Any]] = []
    html = "<html><body>"
    body = "TikTok"
    if handle:
        clean = handle.lstrip("@")
        url = f"https://www.tiktok.com/@{clean}"
        html += f'<a href="/@{clean}" data-e2e="nav-profile">@{clean}</a>'
        body = f"@{clean} Profile"
        elems.append({
            "match_tokens": ("profile", "/@", "nav-profile", "a[href"),
            "filter_tokens": ("img", "profile"),
            "text": f"@{clean}",
            "attrs": {"href": f"/@{clean}"},
        })
    else:
        url = "https://www.tiktok.com/"
    html += "</body></html>"
    return FakePage(
        url=url,
        title="TikTok",
        body=body,
        html=html,
        cookies=[{"name": "sessionid", "value": "tt_sess_ok", "domain": ".tiktok.com"}],
        elements=elems,
    )


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()
