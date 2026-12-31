"""Independent behavioral and property tests for bot restart on app start (BR1 to BR7).

Written strictly from docs/INVARIANTS.md (BR1 to BR7) and the public appbridge contract.
Uses real temporary AUTOCLIP_HOME directories, real SQLite state.db files, and real
harmless stand-in child processes (zero accounts, zero network, zero posting) where safe,
and injected process lists / fake sleep & clock where needed for speed and fault injection.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest
from hypothesis import given, seed, settings, strategies as st

import abkit
from abkit import (
    EM_DASH,
    FakeSpawner,
    REAL_OS_KILL,
    REAL_POPEN,
    SRC_DIR,
    STANDIN_LOOP_DIR,
    assert_readonly_sqlite_snapshot,
    hold_loop_lock,
    run_bridge,
    seed_profile_dir,
    snapshot_dir,
    spawn_standin_loop,
)
from autoclip import appbridge, config, db, loop
from autoclip.post import browser as post_browser

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
PKG_ROOT = SRC_DIR.parent
WINDOWS = os.name == "nt"
SIGKILL = int(getattr(signal, "SIGKILL", 9))  # Windows has no SIGKILL: here it stands for `taskkill /F`


# ---------------------------------------------------------------------------
# Local helpers
# ---------------------------------------------------------------------------


def _make_cfg(home: Path, accounts_yaml: str = "accounts: []\n") -> config.Config:
    home.mkdir(parents=True, exist_ok=True)
    (home / "accounts.yaml").write_text(accounts_yaml, encoding="utf-8")
    return config.load(home)


def _write_pid_json(
    home: Path,
    pid: int,
    *,
    code_version: str | None = None,
    include_code_version: bool = True,
    cmd: list[str] | None = None,
) -> dict[str, Any]:
    resolved = str(home.resolve())
    rec: dict[str, Any] = {
        "pid": pid,
        "home": resolved,
        "started_at": "2026-12-29T12:00:00+00:00",
        "cmd": cmd or [sys.executable, "-m", "autoclip", "loop", "--home", resolved],
    }
    if include_code_version and code_version is not None:
        rec["code_version"] = code_version
    (home / "bot.pid").write_text(json.dumps(rec), encoding="utf-8")
    return rec


def _real_ps_procs(reap: tuple[subprocess.Popen[Any], ...] = ()) -> list[tuple[int, str]]:
    """Read the real OS process table via saved REAL_POPEN (bypasses conftest.guards).

    Calls poll() on any test-owned children first so terminated children are reaped
    immediately instead of remaining zombies while conftest.guards blocks subprocess.run.
    """
    for ch in reap:
        ch.poll()
    if WINDOWS:
        script = (
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
            "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine } | ForEach-Object "
            "{ \"$($_.ProcessId) $($_.CommandLine -replace '[\\r\\n]+',' ')\" }"
        )
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]
    else:
        argv = ["/bin/ps", "-axo", "pid=,command="]
    p = REAL_POPEN(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out, _ = p.communicate(timeout=60 if WINDOWS else 5)
    assert p.returncode == 0, "could not read the process table"
    rows: list[tuple[int, str]] = []
    for line in out.splitlines():
        s = line.strip()
        if not s:
            continue
        parts = s.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            rows.append((int(parts[0]), parts[1]))
    return rows




@contextlib.contextmanager
def _spawn_reaped_standin(home: Path, *, write_pid: bool = False) -> Iterator[subprocess.Popen[str]]:
    """Spawn a real harmless stand-in loop and reap it asynchronously upon exit.

    Mirrors a detached production bot (reaped by init/launchd) so os.kill(pid, 0)
    observes termination immediately without leaving a zombie child in pytest.
    """
    with spawn_standin_loop(home, write_pid=write_pid) as child:
        reaper = threading.Thread(target=child.wait, daemon=True)
        reaper.start()
        try:
            yield child
        finally:
            if child.stdin is not None:
                try:
                    child.stdin.close()
                except OSError:
                    pass
            if child.poll() is None:
                try:
                    REAL_OS_KILL(child.pid, signal.SIGTERM)
                except OSError:
                    pass
            reaper.join(timeout=3.0)


def _patch_fake_signals(
    monkeypatch: pytest.MonkeyPatch,
    on_kill: Any,
) -> None:
    """Intercept every way of signalling or probing a process, so fake PIDs never touch real processes.

    ``on_kill(pid, sig)`` sees the same calls on both systems: ``sig`` 0 asks whether ``pid`` runs, SIGTERM asks it
    to stop and SIGKILL forces it. POSIX does that with os.kill and os.killpg; Windows with ``taskkill``
    (``/F`` to force) and a process handle.
    """
    if WINDOWS:
        passed_on = subprocess.run

        def _fake_run(*args: Any, **kwargs: Any) -> Any:
            argv = list(args[0] if args else kwargs.get("args", []))
            if argv[:1] != ["taskkill"]:
                return passed_on(*args, **kwargs)
            pid = int(argv[argv.index("/PID") + 1])
            try:
                on_kill(pid, SIGKILL if "/F" in argv else int(signal.SIGTERM))
            except OSError:
                return subprocess.CompletedProcess(argv, 1, b"", b"not stopped")
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        def _fake_alive(pid: int) -> bool:
            try:
                on_kill(pid, 0)
            except ProcessLookupError:
                return False
            except OSError:
                return True
            return True

        monkeypatch.setattr(subprocess, "run", _fake_run)
        monkeypatch.setattr(post_browser, "_pid_alive", _fake_alive)
        return

    def _fake_killpg(pgid: int, sig: int) -> None:
        raise ProcessLookupError(pgid)

    monkeypatch.setattr(os, "killpg", _fake_killpg)
    monkeypatch.setattr(os, "kill", on_kill)


@contextlib.contextmanager
def _faked_signals(on_kill: Any) -> Iterator[None]:
    """`_patch_fake_signals` for property tests, which cannot take the monkeypatch fixture."""
    with pytest.MonkeyPatch.context() as patch:
        _patch_fake_signals(patch, on_kill)
        yield


def _parent_table() -> dict[int, int]:
    """pid -> parent pid of every process, read past the subprocess block."""
    if WINDOWS:
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                'Get-CimInstance Win32_Process | ForEach-Object { "$($_.ProcessId) $($_.ParentProcessId)" }']
    else:
        argv = ["/bin/ps", "-axo", "pid=,ppid="]
    p = REAL_POPEN(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    out, _ = p.communicate(timeout=60 if WINDOWS else 5)
    assert p.returncode == 0, "could not read the process table"
    return {int(a): int(b) for a, b in (line.split() for line in out.splitlines() if len(line.split()) == 2)}


class _OwnStandins:
    """The processes this test started, known by pid and never by what their command line says.

    On Windows a venv's python.exe is a launcher that runs the real interpreter as its child, so a stand-in is the
    started process and everything under it. A started process stays ours after it ends: its Popen handle keeps
    Windows from giving the pid to anybody else, and the program may well try to stop one that has just gone."""

    def __init__(self) -> None:
        self.started: dict[int, subprocess.Popen[Any]] = {}
        self.kin: set[int] = set()
        self.off_limits: set[int] = set()
        self.refused: list[str] = []

    def add(self, proc: subprocess.Popen[Any]) -> None:
        self.started[proc.pid] = proc

    def forbid(self, proc: subprocess.Popen[Any]) -> None:
        """A process of this test that the program must leave alone (another home's bot)."""
        self.off_limits |= {proc.pid} | self._under({proc.pid}, _parent_table())

    @staticmethod
    def _under(roots: set[int], table: dict[int, int]) -> set[int]:
        found: set[int] = set()
        while True:
            more = {pid for pid, parent in table.items() if parent in roots | found} - found - roots
            if not more:
                return found
            found |= more

    def allows(self, pid: int) -> bool:
        running = {root for root, proc in self.started.items() if proc.poll() is None}
        self.kin |= self._under(running, _parent_table())
        return (pid in self.started or pid in self.kin) and pid not in self.off_limits


@pytest.fixture(autouse=True)
def own_standins(guards: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[_OwnStandins]:
    """Windows stops a process by running `taskkill`, which the suite's subprocess block refuses. Let it through
    only for a stand-in this test started (or a child of one); any other target fails the test. POSIX signals
    need no such door."""
    door = _OwnStandins()
    if not WINDOWS:
        yield door
        return

    real_popen = REAL_POPEN

    def _recording(argv: Any, *args: Any, **kwargs: Any) -> Any:
        proc = real_popen(argv, *args, **kwargs)
        if list(argv)[1:4] == ["-m", "autoclip", "loop"]:
            door.add(proc)
        return proc

    monkeypatch.setattr(abkit, "REAL_POPEN", _recording)  # spawn_standin_loop
    monkeypatch.setattr(sys.modules[__name__], "REAL_POPEN", _recording)  # _StandinSpawner
    blocked_run = subprocess.run

    def _run(*args: Any, **kwargs: Any) -> Any:
        argv = list(args[0] if args else kwargs.get("args", []))
        if argv[:1] == ["taskkill"]:
            pid = int(argv[argv.index("/PID") + 1])
            if door.allows(pid):
                p = real_popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                out, err = p.communicate(timeout=30)
                return subprocess.CompletedProcess(argv, p.returncode, out, err)
            line = dict(_real_ps_procs()).get(pid, "no such process")
            door.refused.append(f"taskkill of pid {pid}, which this test may not stop: {line}")
            raise OSError(door.refused[-1])
        return blocked_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _run)
    yield door
    assert not door.refused, door.refused


@contextlib.contextmanager
def _made_unreadable(path: Path) -> Iterator[None]:
    """Nothing can open `path` for reading while inside: mode 000, or on Windows a handle that shares nothing."""
    if not WINDOWS:
        path.chmod(0o000)
        try:
            yield
        finally:
            path.chmod(0o644)
        return
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)  # GENERIC_READ, no sharing, OPEN_EXISTING
    assert handle != wintypes.HANDLE(-1).value, ctypes.WinError(ctypes.get_last_error())
    try:
        with pytest.raises(OSError):
            path.read_bytes()
        yield
    finally:
        kernel.CloseHandle(handle)


class _FakeClock:
    """Deterministic monotonic clock + no-op sleep with optional per-tick hooks."""

    def __init__(self, start: float = 1000.0, on_sleep: Any = None) -> None:
        self.now = start
        self.sleeps: list[float] = []
        self._on_sleep = on_sleep

    def clock(self) -> float:
        return self.now

    def sleep(self, dt: float) -> None:
        self.sleeps.append(dt)
        self.now += max(float(dt), 0.0)
        if self._on_sleep is not None:
            self._on_sleep(len(self.sleeps), self.now)


class _StandinSpawner:
    """Spawns a real harmless stand-in loop child while recording the exact product cmd/env."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.children: list[subprocess.Popen[str]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> subprocess.Popen[str]:
        cmd = list(args[0]) if args else list(kwargs.get("args", []))
        env = dict(args[1]) if len(args) > 1 else dict(kwargs.get("env", {}))
        self.calls.append((cmd, env))
        resolved = str(self.home.resolve())
        child_e = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        child_e["PYTHONPATH"] = str(STANDIN_LOOP_DIR)
        child_e["AUTOCLIP_STANDIN_WAIT_STDIN"] = "1"
        child = REAL_POPEN(
            [sys.executable, "-m", "autoclip", "loop", "--home", resolved],
            cwd=str(STANDIN_LOOP_DIR),
            env=child_e,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert child.stdout is not None
        ready = child.stdout.readline().strip()
        if ready != "READY":
            child.kill()
            child.wait(timeout=3)
            raise RuntimeError(f"standin replacement failed to start: {ready!r}")
        self.children.append(child)
        return child

    def cleanup(self) -> None:
        for child in self.children:
            if child.stdin is not None:
                try:
                    child.stdin.close()
                except OSError:
                    pass
            if child.poll() is None:
                try:
                    REAL_OS_KILL(child.pid, signal.SIGTERM)
                except OSError:
                    pass
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=3)
            for s in (child.stdout, child.stderr):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass


def _make_minimal_pkg(root: Path) -> Path:
    """Create a self-contained fake autoclip package tree for deterministic hash tests."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text('[project]\nname = "autoclip"\nversion = "0.1.0"\n', encoding="utf-8")
    (root / "uv.lock").write_text("version = 1\n# lockfile\n", encoding="utf-8")
    src = root / "src" / "autoclip"
    (src / "sub").mkdir(parents=True, exist_ok=True)
    (src / "__init__.py").write_text("__version__ = '0.1.0'\n", encoding="utf-8")
    (src / "loop.py").write_text("def run():\n    return 0\n", encoding="utf-8")
    (src / "sub" / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    return root


def _copy_real_pkg(dst: Path) -> Path:
    """Copy pyproject.toml, uv.lock, and src/autoclip into a throwaway package dir."""
    dst.mkdir(parents=True, exist_ok=True)
    for fname in ("pyproject.toml", "uv.lock"):
        src_file = PKG_ROOT / fname
        if src_file.exists():
            shutil.copy2(src_file, dst / fname)
    shutil.copytree(
        PKG_ROOT / "src" / "autoclip",
        dst / "src" / "autoclip",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    return dst


def _seed_clip_and_post(
    conn: sqlite3.Connection,
    home: Path,
    *,
    clip_id: str = "clip-br-1",
    clip_status: str = "posting",
    post_status: str = "pending",
    post_error: str | None = None,
    posting_since_age_min: float | None = None,
) -> None:
    now = datetime.now(timezone.utc)
    conn.execute(
        "INSERT OR REPLACE INTO campaigns(id, source, url, json, score, status, fetched_at) "
        "VALUES (?,?,?,?,?,?,?)",
        ("camp-br", "contentrewards", "https://example.invalid/c/camp-br", "{}", 1.0, "active", now.isoformat()),
    )
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            clip_id,
            "camp-br",
            "a" * 64,
            str(home / f"{clip_id}.mp4"),
            "{}",
            80.0,
            clip_status,
            now.isoformat(),
        ),
    )
    conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, error) "
        "VALUES (?,?,?,?,?,?)",
        (clip_id, "acct-1", "youtube", f"ik-{clip_id}-{post_status}", post_status, post_error),
    )
    if posting_since_age_min is not None:
        ts = (now - timedelta(minutes=posting_since_age_min)).isoformat()
        db.kv_set(conn, f"posting_since:{clip_id}", ts)
    conn.commit()


def _dump_sqlite_tables(db_path: Path) -> dict[str, list[tuple[Any, ...]]]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        out: dict[str, list[tuple[Any, ...]]] = {}
        for t in tables:
            out[t] = conn.execute(f'SELECT * FROM "{t}"').fetchall()
        return out
    finally:
        conn.close()


def _run_restart_in_subprocess(pkg_dir: Path, home: Path, *, timeout_s: float = 5.0) -> dict[str, Any]:
    """Run restart_bot_if_stale in a real child process using `pkg_dir/src` on PYTHONPATH.

    Uses the product's real OS process scan (procs=None) and spawns a harmless standin
    replacement process (immediately cleaned up before the child exits) so zero network
    or posting occurs.
    """
    code = f"""
import json, os, signal, subprocess, sys
from pathlib import Path
from autoclip import appbridge, config

home = Path({str(home.resolve())!r})
standin_dir = Path({str(STANDIN_LOOP_DIR.resolve())!r})
cfg = config.load(home)
spawned = []
recorded_cmds = []

def _spawner(cmd, env=None, **kw):
    recorded_cmds.append({{"cmd": list(cmd), "pythonpath": (env or {{}}).get("PYTHONPATH", "")}})
    ce = {{k: v for k, v in os.environ.items() if k != "PYTHONPATH"}}
    ce["PYTHONPATH"] = str(standin_dir)
    ce["AUTOCLIP_STANDIN_WAIT_STDIN"] = "1"
    ch = subprocess.Popen(
        [sys.executable, "-m", "autoclip", "loop", "--home", str(home)],
        cwd=str(standin_dir),
        env=ce,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    ready = ch.stdout.readline().strip()
    if ready != "READY":
        ch.kill()
        raise RuntimeError(f"standin failed: {{ready!r}}")
    spawned.append(ch)
    return ch

try:
    res = appbridge.restart_bot_if_stale(cfg, spawner=_spawner, timeout_s={timeout_s!r})
    pid_raw = (home / "bot.pid").read_text(encoding="utf-8") if (home / "bot.pid").exists() else None
    out = {{
        "res": res,
        "code_version": appbridge.bot_code_version(),
        "running_code_version": appbridge.running_code_version(cfg),
        "spawn_count": len(spawned),
        "recorded_cmds": recorded_cmds,
        "bot_pid": json.loads(pid_raw) if pid_raw else None,
    }}
    print(json.dumps(out))
finally:
    for ch in spawned:
        try:
            if ch.stdin:
                ch.stdin.close()
        except OSError:
            pass
        if ch.poll() is None:
            try:
                os.kill(ch.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                ch.wait(timeout=3)
            except subprocess.TimeoutExpired:
                ch.kill()
                ch.wait(timeout=3)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str((pkg_dir / "src").resolve())
    env["AUTOCLIP_HOME"] = str(home.resolve())
    env["AUTOCLIP_NO_SYNC"] = "1"
    child = REAL_POPEN(
        [sys.executable, "-c", code],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stdout, stderr = child.communicate(timeout=120 if WINDOWS else 15)
    assert child.returncode == 0, f"subprocess failed ({child.returncode}): stdout={stdout!r} stderr={stderr!r}"
    return json.loads(stdout.strip().splitlines()[-1])


# ===========================================================================
# BR1: Identity recording and staleness
# ===========================================================================


def test_br1_bot_code_version_is_64_hex_and_path_and_clock_independent(tmp_path: Path) -> None:
    live_v = appbridge.bot_code_version()
    assert HEX64_RE.match(live_v), f"expected 64 lowercase hex chars, got {live_v!r}"

    pkg_a = _make_minimal_pkg(tmp_path / "install_path_alpha")
    pkg_b = _make_minimal_pkg(tmp_path / "nested" / "install_path_beta")

    # Change mtimes on pkg_b so timestamps differ completely.
    for f in pkg_b.rglob("*"):
        if f.is_file():
            os.utime(f, (1_700_000_000, 1_700_000_000))

    va = appbridge.bot_code_version(pkg_a)
    vb = appbridge.bot_code_version(pkg_b)
    assert HEX64_RE.match(va)
    assert va == vb, "BR1: bot_code_version must depend only on relative paths and bytes, not install path or mtime"


def test_br1_bot_code_version_sensitivity_and_exclusions(tmp_path: Path) -> None:
    pkg = _make_minimal_pkg(tmp_path / "pkg")
    base = appbridge.bot_code_version(pkg)

    # Adding __pycache__ and fixtures files must NOT change the hash.
    pycache = pkg / "src" / "autoclip" / "__pycache__"
    pycache.mkdir(parents=True)
    (pycache / "loop.cpython-312.pyc").write_bytes(b"\x00\x01\x02cache")
    (pycache / "fake.py").write_text("x = 999\n", encoding="utf-8")

    fixtures_top = pkg / "src" / "autoclip" / "fixtures"
    fixtures_top.mkdir(parents=True)
    (fixtures_top / "sample.py").write_text("FIXTURE = 1\n", encoding="utf-8")
    (fixtures_top / "data.json").write_text('{"a": 1}\n', encoding="utf-8")

    fixtures_sub = pkg / "src" / "autoclip" / "sub" / "fixtures"
    fixtures_sub.mkdir(parents=True)
    (fixtures_sub / "nested_fixture.py").write_text("NESTED = 2\n", encoding="utf-8")

    assert appbridge.bot_code_version(pkg) == base, "BR1: __pycache__ and fixtures must not affect code_version"

    # Changing a .py file under src/autoclip MUST change the hash.
    helper_py = pkg / "src" / "autoclip" / "sub" / "helper.py"
    orig_helper = helper_py.read_bytes()
    helper_py.write_text("VALUE = 2\n", encoding="utf-8")
    v_py = appbridge.bot_code_version(pkg)
    assert v_py != base, "BR1: changing a .py file under src/autoclip must change code_version"
    helper_py.write_bytes(orig_helper)
    assert appbridge.bot_code_version(pkg) == base

    # Changing uv.lock MUST change the hash.
    uv_lock = pkg / "uv.lock"
    orig_lock = uv_lock.read_bytes()
    uv_lock.write_bytes(orig_lock + b"# updated\n")
    v_lock = appbridge.bot_code_version(pkg)
    assert v_lock != base, "BR1: changing uv.lock must change code_version"
    uv_lock.write_bytes(orig_lock)
    assert appbridge.bot_code_version(pkg) == base

    # Changing pyproject.toml MUST change the hash.
    pyproj = pkg / "pyproject.toml"
    orig_pyproj = pyproj.read_bytes()
    pyproj.write_bytes(orig_pyproj + b"# bump\n")
    v_pyproj = appbridge.bot_code_version(pkg)
    assert v_pyproj != base, "BR1: changing pyproject.toml must change code_version"
    pyproj.write_bytes(orig_pyproj)
    assert appbridge.bot_code_version(pkg) == base


def test_br1_bot_start_and_loop_run_write_code_version_to_bot_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as _time
    monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    monkeypatch.setattr(_time, "sleep", lambda _s: None)
    expected_v = appbridge.bot_code_version()

    # Path 1: verb_bot_start
    home1 = tmp_path / "start_home"
    cfg1 = _make_cfg(home1)
    spawner = FakeSpawner(pid=424201)
    res = appbridge.verb_bot_start(cfg1, procs=lambda: [], spawner=spawner, init_marketplaces=False)
    assert res["ok"] is True
    rec1 = json.loads((home1 / "bot.pid").read_text(encoding="utf-8"))
    assert rec1["pid"] == 424201
    assert rec1.get("code_version") == expected_v

    # Path 2: loop.run(once=False) writes bot.pid with code_version after acquiring H/loop.lock.
    # Observe bot.pid inside the sleep hook between ticks (loop.run cleans up bot.pid on exit).
    home2 = tmp_path / "loop_home"
    cfg2 = _make_cfg(home2)
    (home2 / "PAUSE").write_text("paused for BR1 test\n", encoding="utf-8")
    observed: list[dict[str, Any]] = []

    def _observe_sleep(_dt: float) -> None:
        pid_file = home2 / "bot.pid"
        assert pid_file.exists(), "BR1: loop.run(once=False) must write H/bot.pid while running"
        observed.append(json.loads(pid_file.read_text(encoding="utf-8")))

    rc = loop.run(cfg2, once=False, max_ticks=2, sleep=_observe_sleep)
    assert rc == 0
    assert len(observed) >= 1
    assert observed[0]["pid"] == os.getpid()
    assert observed[0].get("code_version") == expected_v


def test_br1_running_code_version_and_verb_status_fields(tmp_path: Path) -> None:
    home = tmp_path / "status_home"
    cfg = _make_cfg(home)
    expected_v = appbridge.bot_code_version()

    # Not running -> running_code_version is None.
    assert appbridge.running_code_version(cfg, procs=lambda: []) is None
    st_stopped = appbridge.verb_status(cfg, procs=lambda: [])
    assert st_stopped["ok"] is True
    assert st_stopped["bot"]["code_version"] == expected_v
    assert st_stopped["bot"]["running_code_version"] is None
    assert st_stopped["bot"]["posting"] is False

    # Real running stand-in process WITHOUT code_version in bot.pid -> running_code_version is None.
    with _spawn_reaped_standin(home, write_pid=True) as proc:
        ps = lambda: _real_ps_procs((proc,))
        assert appbridge.running_code_version(cfg, procs=ps) is None
        _, cli_no_ver = run_bridge(home, "status")
        assert cli_no_ver["ok"] is True
        assert cli_no_ver["bot"]["running"] is True
        assert cli_no_ver["bot"]["code_version"] == expected_v
        assert cli_no_ver["bot"]["running_code_version"] is None
        assert cli_no_ver["bot"]["posting"] is False

        # Write valid code_version for this live PID -> running_code_version returns it.
        _write_pid_json(home, proc.pid, code_version="b" * 64)
        assert appbridge.running_code_version(cfg, procs=ps) == "b" * 64
        _, cli_with_ver = run_bridge(home, "status")
        assert cli_with_ver["bot"]["running_code_version"] == "b" * 64

        # Write bot.pid pointing to a dead/foreign PID not in P(H) -> None.
        _write_pid_json(home, 999_999, code_version="c" * 64)
        assert appbridge.running_code_version(cfg, procs=ps) is None

        # Corrupt bot.pid JSON -> None.
        (home / "bot.pid").write_text("{not valid json", encoding="utf-8")
        assert appbridge.running_code_version(cfg, procs=ps) is None


# ===========================================================================
# BR2: Trigger and exact-once bound (including real process & real package edits)
# ===========================================================================


def test_br2_same_code_means_no_restart_real_process(tmp_path: Path) -> None:
    home = tmp_path / "same_code_home"
    cfg = _make_cfg(home)
    current_v = appbridge.bot_code_version()
    spawner = FakeSpawner(pid=888001)

    with _spawn_reaped_standin(home, write_pid=False) as old_bot:
        _write_pid_json(home, old_bot.pid, code_version=current_v)
        ps = lambda: _real_ps_procs((old_bot,))
        res = appbridge.restart_bot_if_stale(cfg, procs=ps, spawner=spawner, timeout_s=2.0)
        assert res["action"] == "up_to_date"
        assert spawner.calls == []
        assert old_bot.poll() is None, "BR2: up-to-date bot must not be stopped"


def test_br2_absent_recorded_version_triggers_single_real_restart(tmp_path: Path) -> None:
    home = tmp_path / "absent_ver_home"
    cfg = _make_cfg(home)
    current_v = appbridge.bot_code_version()
    spawner = _StandinSpawner(home)

    try:
        with _spawn_reaped_standin(home, write_pid=True) as old_bot:
            old_pid = old_bot.pid
            ps = lambda: _real_ps_procs((old_bot, *spawner.children))
            res = appbridge.restart_bot_if_stale(cfg, procs=ps, spawner=spawner, timeout_s=2.0)
            assert res["action"] == "restarted", f"expected restarted, got {res!r}"
            assert old_bot.poll() is not None, "BR2: old stale process must be terminated"
            assert len(spawner.calls) == 1, f"BR2: expected exactly 1 start, got {len(spawner.calls)}"

            # Verify spawned command loads code from this app's bundled src/.
            cmd, env = spawner.calls[0]
            assert "-m" in cmd and "autoclip" in cmd and "loop" in cmd
            assert str(home.resolve()) in cmd
            if "PYTHONPATH" in env and env["PYTHONPATH"]:
                resolved_entries = {Path(p).resolve() for p in env["PYTHONPATH"].split(os.pathsep) if p}
                assert SRC_DIR.resolve() in resolved_entries

            new_child = spawner.children[0]
            assert new_child.pid != old_pid
            assert new_child.poll() is None

            rec = json.loads((home / "bot.pid").read_text(encoding="utf-8"))
            assert rec["pid"] == new_child.pid
            assert rec["code_version"] == current_v
            assert appbridge.running_code_version(cfg, procs=ps) == current_v

            # Second call sees up-to-date bot and does zero stop/start.
            spawner2 = FakeSpawner(pid=888002)
            res2 = appbridge.restart_bot_if_stale(cfg, procs=ps, spawner=spawner2, timeout_s=2.0)
            assert res2["action"] == "up_to_date"
            assert spawner2.calls == []
            assert new_child.poll() is None
    finally:
        spawner.cleanup()


def test_br2_changed_py_uvlock_trigger_restart_while_cache_and_fixture_do_not(tmp_path: Path) -> None:
    """End-to-end against a real copied autoclip package on PYTHONPATH and real stand-in bots."""
    pkg = _copy_real_pkg(tmp_path / "bundled_pkg")
    v0 = appbridge.bot_code_version(pkg)

    # 1. Changed cache and fixture files -> NO restart.
    home_cache = tmp_path / "home_cache"
    _make_cfg(home_cache)
    pycache = pkg / "src" / "autoclip" / "__pycache__"
    pycache.mkdir(parents=True, exist_ok=True)
    (pycache / "dummy.cpython-312.pyc").write_bytes(b"cache-bytes")
    fixtures = pkg / "src" / "autoclip" / "fixtures"
    fixtures.mkdir(parents=True, exist_ok=True)
    (fixtures / "dummy_fixture.py").write_text("DUMMY = 1\n", encoding="utf-8")

    with _spawn_reaped_standin(home_cache, write_pid=False) as bot_cache:
        _write_pid_json(home_cache, bot_cache.pid, code_version=v0)
        out = _run_restart_in_subprocess(pkg, home_cache)
        assert out["res"]["action"] == "up_to_date"
        assert out["spawn_count"] == 0
        assert bot_cache.poll() is None, "BR2: cache/fixture edit must not restart bot"

    # 2. Changed .py file -> exactly ONE restart.
    home_py = tmp_path / "home_py"
    _make_cfg(home_py)
    init_py = pkg / "src" / "autoclip" / "__init__.py"
    orig_init = init_py.read_bytes()
    init_py.write_bytes(orig_init + b"\n# br2 py change\n")
    v_py = appbridge.bot_code_version(pkg)
    assert v_py != v0

    with _spawn_reaped_standin(home_py, write_pid=False) as bot_py:
        _write_pid_json(home_py, bot_py.pid, code_version=v0)
        out = _run_restart_in_subprocess(pkg, home_py)
        assert out["res"]["action"] == "restarted"
        assert out["spawn_count"] == 1
        assert bot_py.poll() is not None
        assert out["bot_pid"]["code_version"] == v_py
        assert str((pkg / "src").resolve()) in out["recorded_cmds"][0]["pythonpath"]

    # Restore __init__.py so next edit isolates uv.lock.
    init_py.write_bytes(orig_init)
    assert appbridge.bot_code_version(pkg) == v0

    # 3. Changed uv.lock -> exactly ONE restart.
    home_lock = tmp_path / "home_lock"
    _make_cfg(home_lock)
    uv_lock = pkg / "uv.lock"
    uv_lock.write_text(uv_lock.read_text(encoding="utf-8") + "\n# br2 uv.lock change\n", encoding="utf-8")
    v_lock = appbridge.bot_code_version(pkg)
    assert v_lock != v0

    with _spawn_reaped_standin(home_lock, write_pid=False) as bot_lock:
        _write_pid_json(home_lock, bot_lock.pid, code_version=v0)
        out = _run_restart_in_subprocess(pkg, home_lock)
        assert out["res"]["action"] == "restarted"
        assert out["spawn_count"] == 1
        assert bot_lock.poll() is not None
        assert out["bot_pid"]["code_version"] == v_lock


def test_br2_stopped_and_unknown_running_stay_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "stopped_home"
    cfg = _make_cfg(home)
    kills: list[tuple[int, int]] = []
    _patch_fake_signals(monkeypatch, lambda p, s: kills.append((p, s)))

    spawner_stopped = FakeSpawner(pid=700001)
    res_stopped = appbridge.restart_bot_if_stale(cfg, procs=lambda: [], spawner=spawner_stopped, timeout_s=1.0)
    assert res_stopped["action"] == "not_running"
    assert kills == []
    assert spawner_stopped.calls == []
    assert not (home / "bot.pid").exists()

    # Unknown running state (procs returns None) -> zero stop calls, zero start calls.
    spawner_unknown = FakeSpawner(pid=700002)
    res_unknown = appbridge.restart_bot_if_stale(cfg, procs=lambda: None, spawner=spawner_unknown, timeout_s=1.0)
    assert res_unknown["action"] != "restarted"
    assert kills == []
    assert spawner_unknown.calls == []


# ===========================================================================
# BR3: Never interrupt a post (is_posting, wait_posting, stop behavior)
# ===========================================================================


@pytest.mark.parametrize(
    ("age_min", "expected"),
    [
        (1.0, True),
        (44.0, True),
        (45.0, False),
        (46.0, False),
        (500.0, False),
    ],
)
def test_br3_is_posting_age_thresholds_real_sqlite(tmp_path: Path, age_min: float, expected: bool) -> None:
    home = tmp_path / f"age_{int(age_min)}"
    cfg = _make_cfg(home)
    conn = db.connect(cfg)
    try:
        _seed_clip_and_post(
            conn,
            home,
            clip_id=f"c-{int(age_min)}",
            clip_status="posting",
            post_status="pending",
            post_error="in_progress",
            posting_since_age_min=age_min,
        )
    finally:
        conn.close()

    before = snapshot_dir(home)
    assert appbridge.is_posting(cfg) is expected
    assert_readonly_sqlite_snapshot(before, snapshot_dir(home), f"is_posting({age_min}m)")


def test_br3_is_posting_absent_pending_no_start_time_and_unreadable_db(tmp_path: Path) -> None:
    # 1. Absent state.db -> False, and must not create state.db.
    h_absent = tmp_path / "db_absent"
    cfg_absent = _make_cfg(h_absent)
    assert appbridge.is_posting(cfg_absent) is False
    assert not (h_absent / "state.db").exists()

    # 2. Pending post with error='in_progress' and NO stored start time -> True.
    h_err = tmp_path / "pending_in_progress"
    cfg_err = _make_cfg(h_err)
    conn = db.connect(cfg_err)
    try:
        _seed_clip_and_post(
            conn,
            h_err,
            clip_id="c-no-ts-err",
            clip_status="ready",
            post_status="pending",
            post_error="in_progress",
            posting_since_age_min=None,
        )
    finally:
        conn.close()
    assert appbridge.is_posting(cfg_err) is True

    # 3. Pending post whose clip has status='posting' and NO stored start time -> True.
    h_clip = tmp_path / "pending_clip_posting"
    cfg_clip = _make_cfg(h_clip)
    conn = db.connect(cfg_clip)
    try:
        _seed_clip_and_post(
            conn,
            h_clip,
            clip_id="c-no-ts-clip",
            clip_status="posting",
            post_status="pending",
            post_error=None,
            posting_since_age_min=None,
        )
    finally:
        conn.close()
    assert appbridge.is_posting(cfg_clip) is True

    # 4. Published / completed post with no posting_since -> False.
    h_done = tmp_path / "done_post"
    cfg_done = _make_cfg(h_done)
    conn = db.connect(cfg_done)
    try:
        _seed_clip_and_post(
            conn,
            h_done,
            clip_id="c-done",
            clip_status="posted",
            post_status="published",
            post_error=None,
            posting_since_age_min=None,
        )
    finally:
        conn.close()
    assert appbridge.is_posting(cfg_done) is False

    # 5. Corrupt / unreadable state.db -> None (unknown).
    h_corrupt = tmp_path / "corrupt_db"
    cfg_corrupt = _make_cfg(h_corrupt)
    (h_corrupt / "state.db").write_bytes(b"this is definitely not a sqlite database" * 10)
    assert appbridge.is_posting(cfg_corrupt) is None

    # 6. Permission-unreadable state.db (when non-root) -> None (unknown).
    if WINDOWS or os.geteuid() != 0:
        h_perm = tmp_path / "perm_db"
        cfg_perm = _make_cfg(h_perm)
        c_perm = db.connect(cfg_perm)
        c_perm.close()
        db_file = h_perm / "state.db"
        with _made_unreadable(db_file):
            assert appbridge.is_posting(cfg_perm) is None


@pytest.mark.parametrize("age_min", [1.0, 44.0])
def test_br3_restart_waits_and_sends_zero_signals_for_fresh_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, age_min: float
) -> None:
    home = tmp_path / f"wait_{int(age_min)}"
    cfg = _make_cfg(home)
    conn = db.connect(cfg)
    try:
        _seed_clip_and_post(
            conn,
            home,
            clip_id=f"c-wait-{int(age_min)}",
            clip_status="posting",
            post_status="pending",
            post_error="in_progress",
            posting_since_age_min=age_min,
        )
    finally:
        conn.close()

    pid = 61000 + int(age_min)
    _write_pid_json(home, pid, code_version="0" * 64)
    procs = lambda: [(pid, f"{sys.executable} -m autoclip loop --home {home.resolve()}")]
    kills: list[tuple[int, int]] = []
    _patch_fake_signals(monkeypatch, lambda p, s: kills.append((p, s)))

    clk = _FakeClock()
    spawner = FakeSpawner(pid=690001)
    res = appbridge.restart_bot_if_stale(
        cfg,
        procs=procs,
        spawner=spawner,
        timeout_s=1.0,
        wait_posting=True,
        poll_s=1.0,
        max_wait_s=3.0,
        sleep=clk.sleep,
        clock=clk.clock,
    )
    assert res["action"] == "wait_posting"
    assert kills == [], f"BR3 violation: sent signals while post ({age_min}m old) was active: {kills}"
    assert spawner.calls == []
    assert len(clk.sleeps) >= 1


@pytest.mark.parametrize("age_min", [46.0, 500.0])
def test_br3_restart_does_not_wait_for_stuck_post(tmp_path: Path, age_min: float) -> None:
    home = tmp_path / f"stuck_{int(age_min)}"
    cfg = _make_cfg(home)
    conn = db.connect(cfg)
    try:
        _seed_clip_and_post(
            conn,
            home,
            clip_id=f"c-stuck-{int(age_min)}",
            clip_status="posting",
            post_status="pending",
            post_error="in_progress",
            posting_since_age_min=age_min,
        )
    finally:
        conn.close()

    clk = _FakeClock()
    spawner = _StandinSpawner(home)
    try:
        with _spawn_reaped_standin(home, write_pid=False) as old_bot:
            _write_pid_json(home, old_bot.pid, code_version="1" * 64)
            ps = lambda: _real_ps_procs((old_bot, *spawner.children))
            res = appbridge.restart_bot_if_stale(
                cfg,
                procs=ps,
                spawner=spawner,
                timeout_s=2.0,
                wait_posting=True,
                poll_s=1.0,
                max_wait_s=5.0,
                sleep=clk.sleep,
                clock=clk.clock,
            )
            assert res["action"] == "restarted", f"BR3: stuck post ({age_min}m) should not block restart: {res!r}"
            assert old_bot.poll() is not None
            assert len(spawner.calls) == 1
            assert clk.sleeps == []
    finally:
        spawner.cleanup()


@pytest.mark.parametrize("mode", ["pending_in_progress", "pending_clip_posting", "unreadable_db"])
def test_br3_restart_waits_for_pending_no_start_time_and_unreadable_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    home = tmp_path / f"br3_{mode}"
    cfg = _make_cfg(home)
    if mode == "unreadable_db":
        (home / "state.db").write_bytes(b"corrupted-bytes-not-sqlite" * 10)
    else:
        conn = db.connect(cfg)
        try:
            _seed_clip_and_post(
                conn,
                home,
                clip_id=f"c-{mode}",
                clip_status="posting" if mode == "pending_clip_posting" else "ready",
                post_status="pending",
                post_error="in_progress" if mode == "pending_in_progress" else None,
                posting_since_age_min=None,
            )
        finally:
            conn.close()

    pid = 62001
    _write_pid_json(home, pid, code_version="2" * 64)
    procs = lambda: [(pid, f"{sys.executable} -m autoclip loop --home {home.resolve()}")]
    kills: list[tuple[int, int]] = []
    _patch_fake_signals(monkeypatch, lambda p, s: kills.append((p, s)))

    clk = _FakeClock()
    spawner = FakeSpawner(pid=62009)
    res = appbridge.restart_bot_if_stale(
        cfg,
        procs=procs,
        spawner=spawner,
        timeout_s=1.0,
        wait_posting=True,
        poll_s=1.0,
        max_wait_s=3.0,
        sleep=clk.sleep,
        clock=clk.clock,
    )
    assert res["action"] == "wait_posting"
    assert kills == [], f"BR3 violation ({mode}): sent termination signals: {kills}"
    assert spawner.calls == []


def test_br3_post_ends_while_restart_waits_then_restarts_once(tmp_path: Path) -> None:
    home = tmp_path / "post_ends_home"
    cfg = _make_cfg(home)
    conn = db.connect(cfg)
    try:
        _seed_clip_and_post(
            conn,
            home,
            clip_id="c-finishing",
            clip_status="posting",
            post_status="pending",
            post_error="in_progress",
            posting_since_age_min=2.0,
        )
    finally:
        conn.close()

    spawner = _StandinSpawner(home)
    finished_at_tick: list[int] = []

    try:
        with _spawn_reaped_standin(home, write_pid=False) as old_bot:
            _write_pid_json(home, old_bot.pid, code_version="3" * 64)
            ps = lambda: _real_ps_procs((old_bot, *spawner.children))

            def _on_sleep(tick: int, _now: float) -> None:
                # While post is still active on ticks 1 and 2 (before DB update), old bot must still be alive.
                assert old_bot.poll() is None, "BR3 violation: old bot terminated before post finished"
                if tick == 2:
                    c2 = db.connect(cfg)
                    try:
                        c2.execute("DELETE FROM kv WHERE key = 'posting_since:c-finishing'")
                        c2.execute("UPDATE posts SET status = 'published', error = NULL WHERE clip_id = 'c-finishing'")
                        c2.execute("UPDATE clips SET status = 'posted' WHERE id = 'c-finishing'")
                        c2.commit()
                    finally:
                        c2.close()
                    finished_at_tick.append(tick)

            clk = _FakeClock(on_sleep=_on_sleep)
            res = appbridge.restart_bot_if_stale(
                cfg,
                procs=ps,
                spawner=spawner,
                timeout_s=2.0,
                wait_posting=True,
                poll_s=1.0,
                max_wait_s=10.0,
                sleep=clk.sleep,
                clock=clk.clock,
            )
            assert finished_at_tick == [2]
            assert res["action"] == "restarted"
            assert old_bot.poll() is not None
            assert len(spawner.calls) == 1
            assert len(clk.sleeps) == 2
    finally:
        spawner.cleanup()


def test_br3_stale_becomes_false_while_waiting_cancels_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "cancel_wait_home"
    cfg = _make_cfg(home)
    conn = db.connect(cfg)
    try:
        _seed_clip_and_post(
            conn,
            home,
            clip_id="c-cancel",
            clip_status="posting",
            post_status="pending",
            post_error="in_progress",
            posting_since_age_min=5.0,
        )
    finally:
        conn.close()

    pid = 63001
    _write_pid_json(home, pid, code_version="4" * 64)
    alive = [True]
    procs = lambda: [(pid, f"{sys.executable} -m autoclip loop --home {home.resolve()}")] if alive[0] else []
    kills: list[tuple[int, int]] = []
    _patch_fake_signals(monkeypatch, lambda p, s: kills.append((p, s)))

    def _on_sleep(tick: int, _now: float) -> None:
        if tick == 1:
            alive[0] = False

    clk = _FakeClock(on_sleep=_on_sleep)
    spawner = FakeSpawner(pid=63009)
    res = appbridge.restart_bot_if_stale(
        cfg,
        procs=procs,
        spawner=spawner,
        timeout_s=1.0,
        wait_posting=True,
        poll_s=1.0,
        max_wait_s=10.0,
        sleep=clk.sleep,
        clock=clk.clock,
    )
    assert res["action"] == "not_running"
    assert kills == []
    assert spawner.calls == []


def test_br3_bot_stop_never_force_kills_fresh_post_and_allows_person_stopping_stuck_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Part A: Fresh post (10 min old) with respect_posting=True -> refuses with zero signals.
    h_fresh = tmp_path / "stop_fresh"
    cfg_fresh = _make_cfg(h_fresh)
    conn = db.connect(cfg_fresh)
    try:
        _seed_clip_and_post(
            conn,
            h_fresh,
            clip_id="c-stop-fresh",
            clip_status="posting",
            post_status="pending",
            post_error="in_progress",
            posting_since_age_min=10.0,
        )
    finally:
        conn.close()

    pid = 64001
    _write_pid_json(h_fresh, pid, code_version="5" * 64)
    procs = lambda: [(pid, f"{sys.executable} -m autoclip loop --home {h_fresh.resolve()}")]
    kills: list[tuple[int, int]] = []
    _patch_fake_signals(monkeypatch, lambda p, s: kills.append((p, int(s))))

    r_strict = appbridge.verb_bot_stop(cfg_fresh, procs=procs, timeout_s=0.15, respect_posting=True)
    assert r_strict["ok"] is False
    assert r_strict["code"] == "post_in_progress"
    assert kills == [], f"BR3: bot-stop(respect_posting=True) must send zero signals: {kills}"

    # Part B: Default respect_posting=None on a stubborn process with active post ->
    # MUST refuse with post_in_progress and MUST NEVER send SIGKILL.
    kills.clear()
    r_default = appbridge.verb_bot_stop(cfg_fresh, procs=procs, timeout_s=0.15, respect_posting=None)
    assert r_default["ok"] is False
    assert r_default["code"] == "post_in_progress"
    assert not any(sig == SIGKILL for _, sig in kills), (
        f"BR3 CRITICAL: bot-stop sent SIGKILL while post was active: {kills}"
    )

    # Part C: Unreadable DB -> bot-stop refuses with post_in_progress and NEVER sends SIGKILL.
    h_bad = tmp_path / "stop_unreadable"
    cfg_bad = _make_cfg(h_bad)
    (h_bad / "state.db").write_bytes(b"corrupt-sqlite-data" * 10)
    _write_pid_json(h_bad, 64002, code_version="5" * 64)
    procs_bad = lambda: [(64002, f"{sys.executable} -m autoclip loop --home {h_bad.resolve()}")]

    kills.clear()
    r_bad_strict = appbridge.verb_bot_stop(cfg_bad, procs=procs_bad, timeout_s=0.15, respect_posting=True)
    assert r_bad_strict["ok"] is False
    assert r_bad_strict["code"] == "post_in_progress"
    assert kills == []

    r_bad_default = appbridge.verb_bot_stop(cfg_bad, procs=procs_bad, timeout_s=0.15, respect_posting=None)
    assert r_bad_default["ok"] is False
    assert r_bad_default["code"] == "post_in_progress"
    assert not any(sig == SIGKILL for _, sig in kills)

    # Part D: Person pressing Stop while a post is STUCK (50 min ago) -> real CLI bot-stop succeeds!
    monkeypatch.undo()
    h_stuck = tmp_path / "stop_stuck"
    cfg_stuck = _make_cfg(h_stuck)
    conn = db.connect(cfg_stuck)
    try:
        _seed_clip_and_post(
            conn,
            h_stuck,
            clip_id="c-stop-stuck",
            clip_status="posting",
            post_status="pending",
            post_error="in_progress",
            posting_since_age_min=50.0,
        )
    finally:
        conn.close()

    with _spawn_reaped_standin(h_stuck, write_pid=True) as stuck_bot:
        _, payload = run_bridge(h_stuck, "bot-stop")
        assert payload["ok"] is True, f"BR3: person pressing Stop on stuck post (50m) must succeed: {payload!r}"
        assert payload.get("running") is False
        stuck_bot.wait(timeout=3)
        assert stuck_bot.poll() is not None


# ===========================================================================
# BR4: State, pause, and data preservation
# ===========================================================================


def test_br4_paused_stays_paused_and_data_is_unchanged(tmp_path: Path) -> None:
    home = tmp_path / "br4_preserve"
    # Zero accounts so nothing could ever post, with custom comment/structure in accounts.yaml.
    yaml_bytes = "# user settings preserved across restart\naccounts: []\n"
    cfg = _make_cfg(home, accounts_yaml=yaml_bytes)
    pause_bytes = b"paused by owner before update\n"
    (home / "PAUSE").write_bytes(pause_bytes)
    profile_dir = seed_profile_dir(home, "profiles/demo_profile")
    (profile_dir / "Default" / "Preferences").write_text('{"keep": true}\n', encoding="utf-8")

    conn = db.connect(cfg)
    try:
        db.kv_set(conn, "custom_setting", "keep-me-123")
        _seed_clip_and_post(
            conn,
            home,
            clip_id="c-keep",
            clip_status="posted",
            post_status="published",
            post_error=None,
            posting_since_age_min=None,
        )
    finally:
        conn.close()

    before_yaml = (home / "accounts.yaml").read_bytes()
    before_pause = (home / "PAUSE").read_bytes()
    before_profiles = snapshot_dir(home / "profiles")
    before_tables = _dump_sqlite_tables(home / "state.db")

    spawner = _StandinSpawner(home)
    try:
        with _spawn_reaped_standin(home, write_pid=False) as old_bot:
            _write_pid_json(home, old_bot.pid, code_version="7" * 64)
            ps = lambda: _real_ps_procs((old_bot, *spawner.children))
            res = appbridge.restart_bot_if_stale(cfg, procs=ps, spawner=spawner, timeout_s=2.0)
            assert res["action"] == "restarted"
            assert old_bot.poll() is not None
            assert len(spawner.calls) == 1

            assert (home / "PAUSE").exists(), "BR4: paused bot must stay paused"
            assert (home / "PAUSE").read_bytes() == before_pause
            assert (home / "accounts.yaml").read_bytes() == before_yaml
            assert snapshot_dir(home / "profiles") == before_profiles
            assert _dump_sqlite_tables(home / "state.db") == before_tables
    finally:
        spawner.cleanup()


def test_br4_unpaused_stays_unpaused(tmp_path: Path) -> None:
    home = tmp_path / "br4_unpaused"
    cfg = _make_cfg(home)
    assert not (home / "PAUSE").exists()

    spawner = _StandinSpawner(home)
    try:
        with _spawn_reaped_standin(home, write_pid=False) as old_bot:
            _write_pid_json(home, old_bot.pid, code_version="8" * 64)
            ps = lambda: _real_ps_procs((old_bot, *spawner.children))
            res = appbridge.restart_bot_if_stale(cfg, procs=ps, spawner=spawner, timeout_s=2.0)
            assert res["action"] == "restarted"
            assert not (home / "PAUSE").exists(), "BR4: unpaused bot must stay unpaused"
    finally:
        spawner.cleanup()


# ===========================================================================
# BR5: Home isolation
# ===========================================================================


def test_br5_other_homes_bot_and_files_never_touched(tmp_path: Path, own_standins: _OwnStandins) -> None:
    # Deliberately use prefix-similar directory names ("bot" and "bot2") to catch prefix bugs.
    home_a = tmp_path / "bot"
    home_b = tmp_path / "bot2"
    cfg_a = _make_cfg(home_a)
    _make_cfg(home_b)
    (home_b / "PAUSE").write_text("do not touch home_b\n", encoding="utf-8")

    spawner_a = _StandinSpawner(home_a)
    try:
        with _spawn_reaped_standin(home_b, write_pid=False) as bot_b:
            own_standins.forbid(bot_b)
            _write_pid_json(home_b, bot_b.pid, code_version="9" * 64)
            snap_b_before = snapshot_dir(home_b)

            # Case 1: home_a is stopped while home_b is running stale -> home_b completely untouched.
            res_stopped = appbridge.restart_bot_if_stale(
                cfg_a,
                procs=lambda: _real_ps_procs((bot_b,)),
                spawner=FakeSpawner(pid=750001),
                timeout_s=2.0,
            )
            assert res_stopped["action"] == "not_running"
            assert bot_b.poll() is None, "BR5 CRITICAL: stopped home_a killed home_b's bot!"
            assert snapshot_dir(home_b) == snap_b_before

            # Case 2: home_a is running stale while home_b is also running stale -> only home_a restarts.
            with _spawn_reaped_standin(home_a, write_pid=False) as bot_a:
                _write_pid_json(home_a, bot_a.pid, code_version="9" * 64)
                ps = lambda: _real_ps_procs((bot_a, bot_b, *spawner_a.children))
                res_restarted = appbridge.restart_bot_if_stale(
                    cfg_a, procs=ps, spawner=spawner_a, timeout_s=2.0
                )
                assert res_restarted["action"] == "restarted"
                assert bot_a.poll() is not None
                assert len(spawner_a.calls) == 1
                assert bot_b.poll() is None, "BR5 CRITICAL: restarting home_a killed home_b's bot!"
                assert snapshot_dir(home_b) == snap_b_before, "BR5: files in home_b were modified"
    finally:
        spawner_a.cleanup()


# ===========================================================================
# BR6 & BR7: Failed stop/start with no second attempt, and minimal CLI surface
# ===========================================================================


def test_br6_failed_stop_returns_failed_with_no_retry_and_zero_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Case 1: Stubborn process never exits on SIGTERM or SIGKILL -> failed, zero starts, no second stop loop.
    home = tmp_path / "fail_stop_stubborn"
    cfg = _make_cfg(home)
    pid = 66001
    _write_pid_json(home, pid, code_version="a" * 64)
    procs = lambda: [(pid, f"{sys.executable} -m autoclip loop --home {home.resolve()}")]

    kill_calls: list[tuple[int, int]] = []
    _patch_fake_signals(monkeypatch, lambda p, s: kill_calls.append((p, int(s))))

    spawner = FakeSpawner(pid=66009)
    clk = _FakeClock()
    res = appbridge.restart_bot_if_stale(
        cfg,
        procs=procs,
        spawner=spawner,
        timeout_s=0.15,
        sleep=clk.sleep,
        clock=clk.clock,
    )
    assert res["action"] == "failed", f"BR6: expected action='failed', got {res!r}"
    err = res.get("error") or res.get("restart_error") or ""
    assert isinstance(err, str) and err.strip(), f"BR6: failed restart must carry plain non-empty error: {res!r}"
    assert EM_DASH not in err
    assert spawner.calls == [], "BR6: must not start a new bot when stop fails"
    term_calls = [s for _, s in kill_calls if s == int(signal.SIGTERM)]
    assert len(term_calls) == 1, f"BR6: expected 1 SIGTERM (no retry loop), got {kill_calls!r}"

    # Case 2: Foreign process recorded in bot.pid while loop.lock is held -> not_our_process, failed, zero kills.
    home2 = tmp_path / "fail_stop_foreign"
    other = tmp_path / "other_foreign"
    cfg2 = _make_cfg(home2)
    other.mkdir()
    _write_pid_json(home2, 66002, code_version="a" * 64)
    kill_calls.clear()
    with hold_loop_lock(home2 / "loop.lock"):
        res2 = appbridge.restart_bot_if_stale(
            cfg2,
            procs=lambda: [(66002, f"{sys.executable} -m autoclip loop --home {other.resolve()}")],
            spawner=spawner,
            timeout_s=0.15,
            sleep=clk.sleep,
            clock=clk.clock,
        )
    assert res2["action"] in ("failed", "not_running")
    assert spawner.calls == []
    assert kill_calls == []


def test_br6_failed_stop_permission_error_returns_failed_not_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "fail_stop_eperm"
    cfg = _make_cfg(home)
    pid = 66005
    _write_pid_json(home, pid, code_version="a" * 64)
    procs = lambda: [(pid, f"{sys.executable} -m autoclip loop --home {home.resolve()}")]

    def _deny(p: int, sig: int) -> None:
        if sig == 0:
            return
        raise PermissionError("operation not permitted")

    _patch_fake_signals(monkeypatch, _deny)
    spawner = FakeSpawner(pid=66008)
    clk = _FakeClock()
    res = appbridge.restart_bot_if_stale(
        cfg,
        procs=procs,
        spawner=spawner,
        timeout_s=0.15,
        sleep=clk.sleep,
        clock=clk.clock,
    )
    assert res["action"] == "failed", f"BR6: expected action='failed', got {res!r}"
    err = res.get("error") or res.get("restart_error") or ""
    assert isinstance(err, str) and err.strip(), f"BR6: failed restart must carry plain non-empty error: {res!r}"
    assert EM_DASH not in err
    assert spawner.calls == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups only")
def test_br6_failed_stop_permission_error_shared_process_group_returns_failed_not_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "fail_stop_eperm_shared_pgid"
    other_home = tmp_path / "other_shared_pgid"
    cfg = _make_cfg(home)
    other_home.mkdir()
    pid = 66006
    other_pid = 66007
    _write_pid_json(home, pid, code_version="a" * 64)

    procs = lambda: [
        (pid, f"{sys.executable} -m autoclip loop --home {home.resolve()}"),
        (other_pid, f"{sys.executable} -m autoclip loop --home {other_home.resolve()}"),
    ]

    real_getpgid = os.getpgid

    def _fake_getpgid(target_pid: int) -> int:
        if target_pid in (pid, other_pid):
            return pid
        return real_getpgid(target_pid)

    killpg_calls: list[tuple[int, int]] = []
    kill_calls: list[tuple[int, int]] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killpg_calls.append((pgid, int(sig)))
        raise PermissionError("group signal forbidden")

    def _deny_single(target_pid: int, sig: int) -> None:
        if sig == 0:
            if target_pid in (pid, other_pid):
                return
            raise ProcessLookupError(target_pid)
        kill_calls.append((target_pid, int(sig)))
        raise PermissionError("operation not permitted")

    monkeypatch.setattr(os, "getpgid", _fake_getpgid)
    monkeypatch.setattr(os, "killpg", _fake_killpg)
    monkeypatch.setattr(os, "kill", _deny_single)

    spawner = FakeSpawner(pid=66010)
    clk = _FakeClock()
    res = appbridge.restart_bot_if_stale(
        cfg,
        procs=procs,
        spawner=spawner,
        timeout_s=0.15,
        sleep=clk.sleep,
        clock=clk.clock,
    )
    assert res["action"] == "failed", f"BR6: expected action='failed', got {res!r}"
    err = res.get("error") or res.get("restart_error") or ""
    assert isinstance(err, str) and err.strip(), f"BR6: failed restart must carry plain non-empty error: {res!r}"
    assert EM_DASH not in err
    assert spawner.calls == [], "BR6: must not start a new bot when shared-pgid stop raises PermissionError"
    assert killpg_calls == [], f"BR6/BR5: must signal target pid alone when pgid is shared: {killpg_calls!r}"
    assert any(p == pid and s == int(signal.SIGTERM) for p, s in kill_calls), (
        f"BR6: expected direct SIGTERM attempt to target pid {pid}, got {kill_calls!r}"
    )
    assert all(p != other_pid for p, _ in kill_calls), (
        f"BR5: must never signal sibling bot loop pid {other_pid}, got {kill_calls!r}"
    )

    killpg_calls.clear()
    kill_calls.clear()
    stop_res = appbridge.verb_bot_stop(cfg, procs=procs, timeout_s=0.15)
    assert stop_res["ok"] is False, f"BR6: expected failed bot-stop, got {stop_res!r}"
    stop_err = stop_res.get("error") or ""
    assert isinstance(stop_err, str) and stop_err.strip(), f"BR6: failed bot-stop must carry plain error: {stop_res!r}"
    assert EM_DASH not in stop_err
    assert killpg_calls == []
    assert any(p == pid and s == int(signal.SIGTERM) for p, s in kill_calls)
    assert all(p != other_pid for p, _ in kill_calls)


def test_br6_failed_start_returns_failed_with_exactly_one_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "fail_start"
    cfg = _make_cfg(home)
    pid = 67001
    _write_pid_json(home, pid, code_version="a" * 64)
    alive = [True]

    def _procs() -> list[tuple[int, str]]:
        return [(pid, f"{sys.executable} -m autoclip loop --home {home.resolve()}")] if alive[0] else []

    kill_calls: list[tuple[int, int]] = []

    def _fake_kill(p: int, sig: int) -> None:
        if sig == 0:
            if not (alive[0] and p == pid):
                raise ProcessLookupError(p)
            return
        kill_calls.append((p, int(sig)))
        if p == pid:
            alive[0] = False

    _patch_fake_signals(monkeypatch, _fake_kill)

    spawner = FakeSpawner(pid=67009, error=OSError("spawn exploded"))
    clk = _FakeClock()
    res = appbridge.restart_bot_if_stale(
        cfg,
        procs=_procs,
        spawner=spawner,
        timeout_s=1.0,
        sleep=clk.sleep,
        clock=clk.clock,
    )
    assert res["action"] == "failed", f"BR6: expected action='failed', got {res!r}"
    err = res.get("error") or res.get("restart_error") or ""
    assert isinstance(err, str) and err.strip(), f"BR6: failed restart must carry plain non-empty error: {res!r}"
    assert EM_DASH not in err
    assert len(spawner.calls) == 1, f"BR6: must attempt start at most once (no retry), got {len(spawner.calls)}"
    assert len(kill_calls) == 1, f"BR6: expected 1 stop signal, got {kill_calls!r}"


def test_br7_cli_status_exposes_br_fields_without_adding_new_verbs(tmp_path: Path) -> None:
    home = tmp_path / "br7_home"
    _make_cfg(home)
    _, st_res = run_bridge(home, "status")
    assert st_res["ok"] is True
    bot = st_res["bot"]
    for key in ("installed", "running", "pid", "posting_on", "code_version", "running_code_version", "posting"):
        assert key in bot, f"BR7: missing {key!r} on status.bot: {bot!r}"
    assert HEX64_RE.match(bot["code_version"])

    # No extra bot-restart CLI verb added to the app bridge verb set.
    _, bad = run_bridge(home, "bot-restart")
    assert bad["ok"] is False


# ===========================================================================
# Fixed-seed Hypothesis property tests for BR2 and BR3
# ===========================================================================


@seed(20261229)
@settings(max_examples=40, deadline=None, derandomize=True)
@given(
    running=st.sampled_from([False, True, None]),
    version_mode=st.sampled_from(["same", "different", "missing"]),
    paused=st.booleans(),
    stop_fails=st.booleans(),
    start_fails=st.booleans(),
)
def test_br2_property_trigger_and_exact_once_bound(
    tmp_path_factory: pytest.TempPathFactory,
    running: bool | None,
    version_mode: str,
    paused: bool,
    stop_fails: bool,
    start_fails: bool,
) -> None:
    """BR2 + BR4 property: exact trigger predicate stale(H), at most 1 stop & 1 start, PAUSE preserved."""
    home = tmp_path_factory.mktemp("br2_prop")
    cfg = _make_cfg(home)
    current_v = appbridge.bot_code_version()
    pause_path = home / "PAUSE"
    if paused:
        pause_path.write_text("paused\n", encoding="utf-8")

    old_pid = 71001
    if running is True:
        if version_mode == "same":
            _write_pid_json(home, old_pid, code_version=current_v)
        elif version_mode == "different":
            _write_pid_json(home, old_pid, code_version="f" * 64)
        else:
            _write_pid_json(home, old_pid, include_code_version=False)

    alive = [running is True]

    def _procs() -> list[tuple[int, str]] | None:
        if running is None:
            return None
        return [(old_pid, f"{sys.executable} -m autoclip loop --home {home.resolve()}")] if alive[0] else []

    term_signals: list[tuple[int, int]] = []

    def _fake_kill(p: int, sig: int) -> None:
        if sig == 0:
            if not (alive[0] and p == old_pid):
                raise ProcessLookupError(p)
            return
        if sig == signal.SIGTERM:
            term_signals.append((p, int(sig)))
        if not stop_fails and p == old_pid:
            alive[0] = False

    import time as _time
    spawner = FakeSpawner(pid=71999, error=OSError("injected start failure") if start_fails else None)
    clk = _FakeClock()
    orig_sleep = _time.sleep
    orig_mono = _time.monotonic
    _t = [100.0]

    def _fast_mono() -> float:
        return _t[0]

    def _fast_sleep(dt: float) -> None:
        _t[0] += max(float(dt), 0.01)

    _time.sleep = _fast_sleep  # type: ignore[assignment]
    _time.monotonic = _fast_mono  # type: ignore[assignment]
    try:
        with _faked_signals(_fake_kill):
            res = appbridge.restart_bot_if_stale(
                cfg,
                procs=_procs,
                spawner=spawner,
                timeout_s=0.05,
                wait_posting=False,
                sleep=clk.sleep,
                clock=clk.clock,
            )
    finally:
        _time.sleep = orig_sleep  # type: ignore[assignment]
        _time.monotonic = orig_mono  # type: ignore[assignment]

    stale = (running is True) and (version_mode != "same")

    # BR4: pause state never changes.
    assert pause_path.exists() == paused

    # BR2: at most one stop sequence and one start attempt.
    assert len(term_signals) <= 1, f"BR2 violated: >1 SIGTERM: {term_signals!r}"
    assert len(spawner.calls) <= 1, f"BR2 violated: >1 start calls: {len(spawner.calls)}"

    if not stale:
        assert term_signals == []
        assert spawner.calls == []
        if running is True:
            assert res["action"] == "up_to_date"
        else:
            assert res["action"] != "restarted"
    else:
        assert len(term_signals) == 1
        if stop_fails:
            assert res["action"] == "failed"
            assert spawner.calls == []
        elif start_fails:
            assert res["action"] == "failed"
            assert len(spawner.calls) == 1
        else:
            assert res["action"] == "restarted"
            assert len(spawner.calls) == 1
            rec = json.loads((home / "bot.pid").read_text(encoding="utf-8"))
            assert rec["pid"] == 71999
            assert rec["code_version"] == current_v


@seed(20261229)
@settings(max_examples=45, deadline=None, derandomize=True)
@given(
    running=st.sampled_from([False, True]),
    version_mode=st.sampled_from(["same", "different", "missing"]),
    posting_kind=st.sampled_from(["none", "age", "pending_no_ts", "unreadable"]),
    posting_age_min=st.integers(min_value=0, max_value=600),
    paused=st.booleans(),
)
def test_br3_property_never_stop_while_posting_under_45m(
    tmp_path_factory: pytest.TempPathFactory,
    running: bool,
    version_mode: str,
    posting_kind: str,
    posting_age_min: int,
    paused: bool,
) -> None:
    """BR3 property: never send a termination signal while a post < 45m (or unknown) is active."""
    home = tmp_path_factory.mktemp("br3_prop")
    cfg = _make_cfg(home)
    current_v = appbridge.bot_code_version()
    pause_path = home / "PAUSE"
    if paused:
        pause_path.write_text("paused\n", encoding="utf-8")

    if posting_kind == "unreadable":
        (home / "state.db").write_bytes(b"corrupt-db-header" * 10)
    elif posting_kind == "age":
        conn = db.connect(cfg)
        try:
            _seed_clip_and_post(
                conn,
                home,
                clip_id="c-prop",
                clip_status="posting",
                post_status="pending",
                post_error="in_progress",
                posting_since_age_min=float(posting_age_min),
            )
        finally:
            conn.close()
    elif posting_kind == "pending_no_ts":
        conn = db.connect(cfg)
        try:
            _seed_clip_and_post(
                conn,
                home,
                clip_id="c-prop-nots",
                clip_status="posting",
                post_status="pending",
                post_error="in_progress",
                posting_since_age_min=None,
            )
        finally:
            conn.close()

    old_pid = 72001
    if running:
        if version_mode == "same":
            _write_pid_json(home, old_pid, code_version=current_v)
        elif version_mode == "different":
            _write_pid_json(home, old_pid, code_version="e" * 64)
        else:
            _write_pid_json(home, old_pid, include_code_version=False)

    alive = [running]

    def _procs() -> list[tuple[int, str]]:
        return [(old_pid, f"{sys.executable} -m autoclip loop --home {home.resolve()}")] if alive[0] else []

    stop_signals: list[tuple[int, int]] = []

    def _fake_kill(p: int, sig: int) -> None:
        if sig == 0:
            if not (alive[0] and p == old_pid):
                raise ProcessLookupError(p)
            return
        stop_signals.append((p, int(sig)))
        if p == old_pid:
            alive[0] = False

    spawner = FakeSpawner(pid=72999)
    clk = _FakeClock()

    with _faked_signals(_fake_kill):
        res = appbridge.restart_bot_if_stale(
            cfg,
            procs=_procs,
            spawner=spawner,
            timeout_s=0.5,
            wait_posting=True,
            poll_s=1.0,
            max_wait_s=2.0,
            sleep=clk.sleep,
            clock=clk.clock,
        )

    stale = running and (version_mode != "same")
    # Active/unknown post: age < 45m, pending with no start time, or unreadable DB.
    blocks_stop = (
        posting_kind in ("pending_no_ts", "unreadable")
        or (posting_kind == "age" and posting_age_min < 45)
    )

    assert pause_path.exists() == paused
    assert len(stop_signals) <= 1
    assert len(spawner.calls) <= 1

    if not stale:
        assert stop_signals == []
        assert spawner.calls == []
    elif blocks_stop:
        assert stop_signals == [], (
            f"BR3 CRITICAL: sent stop signal {stop_signals!r} with kind={posting_kind} age={posting_age_min}m"
        )
        assert spawner.calls == []
        assert res["action"] == "wait_posting"
    else:
        assert res["action"] == "restarted"
        assert len(stop_signals) == 1
        assert len(spawner.calls) == 1
