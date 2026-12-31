"""Packaged-environment and real-browser contract tests for Connect accounts (CP1, CP2, CP3).

Uses only an environment built from autoclip/uv.lock (`uv sync --frozen --no-dev --no-install-project`)
outside the repo, with zero fallback to developer caches, no fake browser, and no fake browser library.
"""
from __future__ import annotations

import ast
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pytest
import yaml

from autoclip.post import browser as post_browser

AUTOCLIP_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = AUTOCLIP_DIR / "src"
PKG_DIR = SRC_DIR / "autoclip"

# Explicit optional imports with the exact source guard for each:
# - cairosvg: campaignlogo.py svg_converter_available() wraps import in try/except Exception and falls
#   back to rsvg-convert, inkscape, or None.
# - cryptography: submit/_profile_auth.py _try_decrypt_windows_dpapi() returns None immediately when
#   os.name != "nt" and wraps AESGCM import in try/except Exception.
# - publikclip_pipeline: rsi_loop.py _load_pipeline_rsi() wraps import in try/except Exception and
#   falls back to autoclip.rsi_fallback; selfheal.py _package_dirs() wraps import in try/except Exception.
# - msvcrt: Windows-only stdlib file locking in appbridge.py, config.py, fixer.py, loop.py,
#   post/browser.py, guarded by `if os.name == "nt":` (POSIX uses fcntl).
# - winreg: Windows-only stdlib registry lookup in janitor.py _saved_env(), guarded by
#   `try: import winreg except ImportError: return None`.
# - fcntl, pwd, resource: POSIX-only stdlib modules guarded by `if os.name != "nt":` / try-except.
OPTIONAL_IMPORTS: dict[str, str] = {
    "cairosvg": "Optional SVG-to-PNG converter in campaignlogo.py (try/except Exception fallback to rsvg-convert/inkscape/None).",
    "cryptography": "Windows-only DPAPI cookie decryption fallback in submit/_profile_auth.py (guarded by os.name != 'nt' and try/except Exception).",
    "publikclip_pipeline": "Optional sibling pipeline package in rsi_loop.py and selfheal.py (try/except Exception with autoclip.rsi_fallback).",
    "msvcrt": "Windows-only stdlib file locking (guarded by os.name == 'nt'; POSIX uses fcntl).",
    "winreg": "Windows-only stdlib registry lookup in janitor.py (try/except ImportError returns None).",
    "fcntl": "POSIX-only stdlib file locking (guarded by os.name != 'nt'; Windows uses msvcrt).",
    "pwd": "POSIX-only stdlib user database (guarded on non-POSIX).",
    "resource": "POSIX-only stdlib rlimit helper in connect_setup.py (guarded by os.name != 'nt').",
}


@pytest.fixture(autouse=True)
def guards():
    """Override conftest's guard: packaged env checks and real headless Chrome need subprocess and loopback."""
    return None


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    keep = ("PATH", "HOME", "USER", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "SystemRoot", "USERPROFILE",
            # The browser driver finds Chrome and Edge on Windows through these, as in the real app.
            "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env["PYTHONNOUSERSITE"] = "1"
    env.pop("PYTHONPATH", None)
    if extra:
        env.update(extra)
    return env


@pytest.fixture(scope="module")
def packaged_venv():
    """Build a fresh environment strictly from autoclip/uv.lock outside the repo."""
    uv_bin = shutil.which("uv")
    assert uv_bin is not None, "uv executable is required to build the locked environment"
    tmp_dir = Path(tempfile.mkdtemp(prefix="ctp-uvlock-env-"))
    env = _clean_env({"UV_PROJECT_ENVIRONMENT": str(tmp_dir)})
    try:
        res = subprocess.run(
            [uv_bin, "sync", "--frozen", "--no-dev", "--no-install-project"],
            cwd=str(AUTOCLIP_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=110,
        )
        assert res.returncode == 0, f"uv sync failed ({res.returncode}):\n{res.stdout}\n{res.stderr}"
        py = _venv_python(tmp_dir)
        assert py.is_file(), f"packaged python missing at {py}"
        yield py
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _require_chrome_or_edge() -> None:
    spec = post_browser.resolve_browser()
    if spec is None or spec.kind not in ("chrome", "msedge"):
        pytest.skip("Machine has no Chrome or Edge installed")


def _collect_imports(pkg_root: Path) -> dict[str, list[str]]:
    imports: dict[str, list[str]] = {}
    for py_file in sorted(pkg_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), str(py_file))
        rel = py_file.relative_to(pkg_root).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top != "autoclip":
                        imports.setdefault(top, []).append(f"{rel}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    if top != "autoclip":
                        imports.setdefault(top, []).append(f"{rel}:{node.lineno}")
    return imports


def _is_guarded_import(tree: ast.AST, module_name: str) -> bool:
    """Verify every import of module_name in tree is inside a try/except or an os.name/sys.platform guard."""
    parent_map: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parent_map[child] = parent

    def _matches(node: ast.AST) -> bool:
        if isinstance(node, ast.Import):
            return any(a.name.split(".")[0] == module_name for a in node.names)
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            return node.module.split(".")[0] == module_name
        return False

    nodes = [n for n in ast.walk(tree) if _matches(n)]
    assert nodes, f"expected {module_name} import in AST"
    for node in nodes:
        cur: ast.AST | None = node
        guarded = False
        while cur is not None:
            if isinstance(cur, ast.Try) and cur.handlers:
                guarded = True
                break
            if isinstance(cur, ast.If):
                src = ast.unparse(cur.test)
                if "os.name" in src or "sys.platform" in src or "svg_converter_available" in src or "conv ==" in src:
                    guarded = True
                    break
            cur = parent_map.get(cur)
        if not guarded:
            return False
    return True


class _LocalTestSite:
    """Minimal loopback HTTP server serving controlled HTML for real headless Chrome."""

    def __init__(self, routes: dict[str, str]):
        self.routes = dict(routes)
        self.hits: list[str] = []
        self.first_hit = threading.Event()
        site = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?", 1)[0]
                site.hits.append(path)
                site.first_hit.set()
                body = site.routes.get(path, site.routes.get("/", "<!doctype html><html><body>ok</body></html>"))
                data = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format, *args):
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def url(self, path: str = "/") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _seed_home(home: Path, *, account_id: str = "tt_demo", platform: str = "tiktok", handle: str = "demo_creator",
               market: str = "clipster", link_action: str = "link") -> None:
    home.mkdir(parents=True, exist_ok=True)
    profile = home / "profiles" / account_id
    profile.mkdir(parents=True, exist_ok=True)
    accounts_doc = {
        "accounts": [
            {
                "id": account_id,
                "platform": platform,
                "handle": handle,
                "profile_dir": f"profiles/{account_id}",
                "active": True,
                "posting": False,
                "connected_at": "2026-12-28",
            }
        ]
    }
    (home / "accounts.yaml").write_text(yaml.safe_dump(accounts_doc, sort_keys=False), encoding="utf-8")
    run_dir = home / "connect_setup"
    run_dir.mkdir(parents=True, exist_ok=True)
    run_id = str(uuid.uuid4())
    run_doc = {
        "id": run_id,
        "approved": True,
        "status": "needs_you",
        "detail": "Finish linking in the tab.",
        "markets": [market],
        "accounts": [account_id],
        "attempts": [],
        "links": {
            f"{market}:{account_id}": {
                "market": market,
                "account": account_id,
                "handle": handle,
                "platform": platform,
                "status": "needs_you",
                "action": link_action,
                "detail": "Open the tab to finish linking.",
            }
        },
    }
    (run_dir / "run.json").write_text(json.dumps(run_doc), encoding="utf-8")


def _app_cli(py: Path, home: Path, *args: str, env_extra: dict[str, str] | None = None) -> dict:
    env = _clean_env({
        "AUTOCLIP_HOME": str(home),
        "PYTHONPATH": str(SRC_DIR),
        **(env_extra or {}),
    })
    res = subprocess.run(
        [str(py), "-m", "autoclip.cli", "app", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert res.returncode == 0, f"cli app {args} failed ({res.returncode}): {res.stderr}"
    return json.loads(res.stdout.strip().splitlines()[-1])


def _read_attempt(py: Path, home: Path, session: str) -> dict | None:
    doc = _app_cli(py, home, "connect-run-status")
    assert doc.get("ok") is True
    for row in doc.get("attempts", []):
        if row.get("session") == session:
            return row
    return None


def _wait_attempt(py: Path, home: Path, session: str, predicate, timeout_s: float = 35.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last = None
    while time.monotonic() < deadline:
        last = _read_attempt(py, home, session)
        if last is not None and predicate(last):
            return last
        if last is not None and last.get("status") == "failed":
            raise AssertionError(f"attempt failed unexpectedly: {last}")
        time.sleep(0.35)
    raise AssertionError(f"timed out waiting for attempt {session}; last={last}")


def _spawn_connect_setup(py: Path, home: Path, request_payload: dict, env_extra: dict[str, str]):
    env = _clean_env({
        "AUTOCLIP_HOME": str(home),
        "PYTHONPATH": str(SRC_DIR),
        **env_extra,
    })
    proc = subprocess.Popen(
        [str(py), "-m", "autoclip.connect_setup"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
        bufsize=1,
    )
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(json.dumps(request_payload) + "\n")
    proc.stdin.flush()
    first_line = proc.stdout.readline()
    assert first_line.strip(), f"connect_setup closed stdout without reply; stderr={proc.stderr.read() if proc.stderr else ''}"
    ack = json.loads(first_line)
    assert ack == {"ok": True}, f"unexpected connect_setup ack: {ack}"
    return proc


def _stop_worker(py: Path, home: Path, session: str, proc: subprocess.Popen) -> dict:
    try:
        ctrl = _app_cli(py, home, "connect-signin-control", "--session", session, "--action", "stop")
        assert ctrl.get("ok") is True, f"stop control failed: {ctrl}"
        proc.wait(timeout=25)
    finally:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
    final = _wait_attempt(py, home, session, lambda r: r.get("status") == "stopped", timeout_s=15.0)
    return final


# ---- CP1: every third-party import in autoclip/src/autoclip is importable in the uv.lock environment ----


def test_cp1_uv_lock_env_imports_every_required_autoclip_dependency(packaged_venv: Path):
    """CP1: every module imported by autoclip/src/autoclip is importable in a uv.lock-only env,
    except the explicit documented optional list."""
    all_imports = _collect_imports(PKG_DIR)
    assert "playwright" in all_imports, "expected playwright to be imported by autoclip"
    assert "playwright" not in OPTIONAL_IMPORTS, "playwright is required by connect_setup and must not be optional"

    # Run inside the packaged venv with -I (isolated mode) so only stdlib + uv.lock site-packages exist.
    probe_code = (
        "import importlib, importlib.util, json, sys\n"
        "mods = json.loads(sys.argv[1])\n"
        "stdlib = set(sys.stdlib_module_names) | {'__future__'}\n"
        "missing, load_errors = [], {}\n"
        "for name in mods:\n"
        "    if importlib.util.find_spec(name) is None:\n"
        "        missing.append(name)\n"
        "    elif name not in stdlib:\n"
        "        try:\n"
        "            importlib.import_module(name)\n"
        "        except Exception as exc:\n"
        "            load_errors[name] = f'{type(exc).__name__}: {exc}'\n"
        "for sub in ('playwright.sync_api', 'patchright.sync_api'):\n"
        "    try:\n"
        "        importlib.import_module(sub)\n"
        "    except Exception as exc:\n"
        "        load_errors[sub] = f'{type(exc).__name__}: {exc}'\n"
        "print(json.dumps({'missing': missing, 'load_errors': load_errors}))\n"
    )
    res = subprocess.run(
        [str(packaged_venv), "-I", "-c", probe_code, json.dumps(sorted(all_imports))],
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert res.returncode == 0, f"probe failed:\n{res.stdout}\n{res.stderr}"
    report = json.loads(res.stdout)

    unexpected_missing = sorted(m for m in report["missing"] if m not in OPTIONAL_IMPORTS)
    assert not unexpected_missing, (
        "Modules imported by autoclip/src/autoclip are missing from the uv.lock packaged environment: "
        + ", ".join(f"{m} ({all_imports[m][0]})" for m in unexpected_missing)
    )
    assert not report["load_errors"], f"Third-party modules failed to import in uv.lock env: {report['load_errors']}"

    # Confirm each missing optional import really has a guard in every file that imports it.
    for opt in report["missing"]:
        assert OPTIONAL_IMPORTS[opt], f"missing reason for optional import {opt}"
        for loc in all_imports[opt]:
            rel_path = loc.split(":", 1)[0]
            tree = ast.parse((PKG_DIR / rel_path).read_text(encoding="utf-8"), rel_path)
            assert _is_guarded_import(tree, opt), f"optional import {opt} is unguarded in {rel_path}"


# ---- CP2: real python -m autoclip.connect_setup in the packaged uv.lock environment ----


def test_cp2_packaged_entry_point_opens_marketplace_followup_and_stops(packaged_venv: Path, tmp_path: Path):
    """CP2a: real python -m autoclip.connect_setup in the uv.lock env opens a marketplace follow_up tab
    against a local HTTP test server, reports tab_open, and ends as stopped."""
    _require_chrome_or_edge()
    home = tmp_path / "home_followup"
    _seed_home(home, account_id="tt_demo", platform="tiktok", handle="demo_creator", market="clipster")
    site = _LocalTestSite({
        "/discover": (
            "<!doctype html><html><body>"
            "<h1>Connected Accounts</h1>"
            "<div data-connected-accounts='true'></div>"
            "</body></html>"
        ),
    })
    session = str(uuid.uuid4())
    proc = None
    try:
        proc = _spawn_connect_setup(
            packaged_venv,
            home,
            {"kind": "follow_up", "target": "clipster", "session": session, "accountId": "tt_demo"},
            {"AUTOCLIP_CONNECT_URL_CLIPSTER": site.url("/discover")},
        )
        assert site.first_hit.wait(timeout=25.0), "browser never requested the local marketplace URL"
        row = _wait_attempt(packaged_venv, home, session, lambda r: r.get("status") == "tab_open", timeout_s=20.0)
        assert row["status"] == "tab_open"
        assert "/discover" in site.hits
        stopped = _stop_worker(packaged_venv, home, session, proc)
        assert stopped["status"] == "stopped"
        proc = None
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
        site.close()


def test_cp2_packaged_entry_point_opens_manual_social_signin_and_stops(packaged_venv: Path, tmp_path: Path):
    """CP2b: real python -m autoclip.connect_setup in the uv.lock env opens a manual social sign_in tab
    against a local HTTP test server, reports tab_open, and ends as stopped."""
    _require_chrome_or_edge()
    home = tmp_path / "home_social"
    home.mkdir(parents=True, exist_ok=True)
    site = _LocalTestSite({
        "/login": (
            "<!doctype html><html><body>"
            "<form><label>Username<input name='username' type='text'></label>"
            "<label>Password<input name='password' type='password'></label>"
            "<button type='submit'>Log in</button></form>"
            "</body></html>"
        ),
    })
    session = str(uuid.uuid4())
    proc = None
    try:
        proc = _spawn_connect_setup(
            packaged_venv,
            home,
            {"kind": "sign_in", "target": "instagram", "session": session, "manual": True},
            {"AUTOCLIP_LOGIN_URL_INSTAGRAM": site.url("/login")},
        )
        assert site.first_hit.wait(timeout=25.0), "browser never requested the local social login URL"
        row = _wait_attempt(packaged_venv, home, session, lambda r: r.get("status") == "tab_open", timeout_s=20.0)
        assert row["status"] == "tab_open"
        assert "/login" in site.hits
        stopped = _stop_worker(packaged_venv, home, session, proc)
        assert stopped["status"] == "stopped"
        proc = None
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
        site.close()


# ---- CP3: follow_up detail text for logged-out vs signed-in marketplace pages ----


def test_cp3_followup_on_login_form_tells_user_to_log_in_by_market_name_and_account(packaged_venv: Path, tmp_path: Path):
    """CP3a: when the marketplace page shows a log-in form, follow_up says to log in to that
    marketplace by name and names the account."""
    _require_chrome_or_edge()
    home = tmp_path / "home_cp3_login"
    _seed_home(home, account_id="tt_cp3", platform="tiktok", handle="alpha_clips", market="clipster")
    site = _LocalTestSite({
        "/discover": (
            "<!doctype html><html><body>"
            "<h1>Sign in to Clipster</h1>"
            "<form><input type='email' name='email'><input type='password' name='password'>"
            "<button type='submit'>Log in</button></form>"
            "</body></html>"
        ),
    })
    session = str(uuid.uuid4())
    proc = None
    try:
        proc = _spawn_connect_setup(
            packaged_venv,
            home,
            {"kind": "follow_up", "target": "clipster", "session": session, "accountId": "tt_cp3"},
            {"AUTOCLIP_CONNECT_URL_CLIPSTER": site.url("/discover")},
        )
        assert site.first_hit.wait(timeout=25.0), "browser never loaded the marketplace login page"
        row = _wait_attempt(
            packaged_venv,
            home,
            session,
            lambda r: r.get("status") == "tab_open" and "log in" in (r.get("detail") or "").lower(),
            timeout_s=20.0,
        )
        detail = row["detail"]
        assert "log in" in detail.lower(), f"expected login instruction, got: {detail!r}"
        assert "Clipster" in detail, f"expected marketplace name in detail, got: {detail!r}"
        assert "@alpha_clips" in detail, f"expected account handle in detail, got: {detail!r}"
        stopped = _stop_worker(packaged_venv, home, session, proc)
        assert stopped["status"] == "stopped"
        proc = None
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
        site.close()


def test_cp3_followup_on_signed_in_page_says_to_choose_the_account(packaged_venv: Path, tmp_path: Path):
    """CP3b: when the marketplace page is signed in, follow_up says to choose the account."""
    _require_chrome_or_edge()
    home = tmp_path / "home_cp3_signedin"
    _seed_home(home, account_id="ig_cp3", platform="instagram", handle="beta_reels", market="vyro")
    site = _LocalTestSite({
        "/": (
            "<!doctype html><html><body>"
            "<h1>Connected Accounts</h1>"
            "<section data-connected-accounts='true'><p>No accounts linked yet.</p></section>"
            "</body></html>"
        ),
    })
    session = str(uuid.uuid4())
    proc = None
    try:
        proc = _spawn_connect_setup(
            packaged_venv,
            home,
            {"kind": "follow_up", "target": "vyro", "session": session, "accountId": "ig_cp3"},
            {"AUTOCLIP_CONNECT_URL_VYRO": site.url("/")},
        )
        assert site.first_hit.wait(timeout=25.0), "browser never loaded the signed-in marketplace page"
        row = _wait_attempt(packaged_venv, home, session, lambda r: r.get("status") == "tab_open", timeout_s=20.0)
        # Allow one poll cycle after page load so any mistaken login detection would overwrite detail.
        time.sleep(1.0)
        row = _read_attempt(packaged_venv, home, session) or row
        detail = row["detail"]
        assert "choose" in detail.lower(), f"expected choose-account instruction, got: {detail!r}"
        assert "@beta_reels" in detail, f"expected account handle in detail, got: {detail!r}"
        assert "Vyro" in detail, f"expected marketplace name in detail, got: {detail!r}"
        assert "log in" not in detail.lower(), f"signed-in page must not tell user to log in: {detail!r}"
        stopped = _stop_worker(packaged_venv, home, session, proc)
        assert stopped["status"] == "stopped"
        proc = None
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
        site.close()
