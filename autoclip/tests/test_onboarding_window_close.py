"""OB10 real-browser window-close timing and cancel safety tests.

Written strictly from OB10 in autoclip/docs/INVARIANTS.md:
- A sign-in window closed at any moment (including while the first page never answers or
  early on a normal login page) ends the session as `closed` (code `window_closed`) within
  a few seconds and leaves no `_pending_*` folder.
- `account-signin-cancel` on a session that already finished must never signal its old PID.
- A watcher must never write over a `cancelled` session.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

REAL_RUN = subprocess.run

import pytest

from autoclip import config as cfg_mod
from autoclip import signin as signin_mod
from winkit import pid_alive as _pid_alive
from onb_fake_sites import (
    LocalFakePlatformServer,
    REAL_POPEN,
    close_browser_pids,
    poll_signin_until,
    run_app,
    staging_dirs,
    wait_for_browser_pids,
    wait_for_hook_event,
)

# OB10: window close must be reported within a few seconds (old code stayed open > 20 s).
MAX_CLOSE_DETECT_S = 6.0


def _read_worker_pid(home: Path, sid: str) -> int | None:
    p = home / "signin_sessions" / f"{sid}.json"
    if not p.is_file():
        return None
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
        pid = doc.get("worker_pid")
        return int(pid) if isinstance(pid, int) and pid > 0 else None
    except Exception:
        return None


def _run_window_close_case(
    tmp_path: Path,
    *,
    case_name: str,
    close_after_s: float,
    never_answers: bool,
) -> None:
    home = tmp_path / f"ob10_{case_name}"
    events_path = tmp_path / f"ob10_{case_name}_hook.jsonl"
    sid: str | None = None

    with LocalFakePlatformServer() as server:
        # Normal login page should stay open waiting for the person (no auto-submit).
        server.configure("youtube", mode="manual_wait", handle="zz_ob10_yt")
        env = server.env_urls()
        if never_answers:
            env["AUTOCLIP_LOGIN_URL_YOUTUBE"] = f"http://127.0.0.1:{server.port}/never-answers"

        try:
            _, started = run_app(
                home,
                "account-signin-start",
                "--platform",
                "youtube",
                events_path=events_path,
                env_extra=env,
            )
            assert started["ok"] is True, f"signin-start failed: {started}"
            sid = started["session_id"]
            pending_dir = home / "profiles" / f"_pending_{sid}"

            # Wait until the real Chromium window actually appears (launch_persistent_context returned).
            ev = wait_for_hook_event(events_path, "browser_appeared", timeout_s=20.0)
            assert ev is not None, f"OB10 ({case_name}): browser window never appeared within 20s"
            t_appeared = time.monotonic()

            wpid = _read_worker_pid(home, sid)
            exclude = {wpid} if wpid else set()
            main_pids, all_pids = wait_for_browser_pids(pending_dir, exclude_pids=exclude, timeout=5.0)
            wpid = _read_worker_pid(home, sid)
            if wpid:
                main_pids = [p for p in main_pids if p != wpid]
                all_pids = [p for p in all_pids if p != wpid]

            # Close at the requested delay after the browser window appeared.
            remaining = close_after_s - (time.monotonic() - t_appeared)
            if remaining > 0:
                time.sleep(remaining)
            t_close = time.monotonic()
            signalled = close_browser_pids(main_pids, all_pids)
            assert signalled, f"no Chromium PID signalled for {pending_dir}"

            # Poll up to 25 s so any old-code >20 s hang prints the exact measured duration.
            final, _ = poll_signin_until(
                home,
                sid,
                want_statuses={"closed", "error", "cancelled", "timeout", "connected"},
                events_path=events_path,
                env_extra=env,
                timeout_s=25.0,
            )
            elapsed = time.monotonic() - t_close

            assert final.get("status") == "closed", (
                f"OB10 ({case_name}): expected status='closed' after closing browser at +{close_after_s}s, "
                f"got {final!r} after {elapsed:.2f}s"
            )
            assert final.get("code") == "window_closed", (
                f"OB10 ({case_name}): expected code='window_closed', got {final!r}"
            )
            assert elapsed <= MAX_CLOSE_DETECT_S, (
                f"OB10 ({case_name}): session took {elapsed:.2f}s to report closed after window close "
                f"(must be <= {MAX_CLOSE_DETECT_S:.1f}s)"
            )

            # Give the exiting worker a brief moment to finish removing _pending_ if still shutting down.
            if wpid:
                end = time.monotonic() + 3.0
                while time.monotonic() < end and _pid_alive(wpid):
                    time.sleep(0.05)

            leftover = staging_dirs(home)
            assert not leftover, f"OB10 ({case_name}): _pending_ folder leaked after window close: {leftover}"
            _, status_doc = run_app(home, "status", events_path=events_path, env_extra=env)
            assert status_doc["accounts"] == [], f"OB10 ({case_name}): unexpected account created: {status_doc}"
        finally:
            if sid:
                try:
                    run_app(
                        home,
                        "account-signin-cancel",
                        "--session",
                        sid,
                        events_path=events_path,
                        env_extra=env,
                        timeout=20.0,
                    )
                except Exception:
                    pass


def test_ob10_a_window_closed_0_2s_never_answering_page(tmp_path: Path) -> None:
    """OB10(a): real browser closed 0.2 s after appearing while page never answers -> closed/window_closed fast, no _pending_."""
    _run_window_close_case(tmp_path, case_name="a_0_2s_hang", close_after_s=0.2, never_answers=True)


def test_ob10_b_window_closed_1_5s_never_answering_page(tmp_path: Path) -> None:
    """OB10(b): real browser closed 1.5 s after appearing while page never answers -> closed/window_closed fast, no _pending_."""
    _run_window_close_case(tmp_path, case_name="b_1_5s_hang", close_after_s=1.5, never_answers=True)


def test_ob10_c_window_closed_0_5s_normal_login_page(tmp_path: Path) -> None:
    """OB10(c): real browser closed 0.5 s after appearing on a normal login page -> closed/window_closed fast, no _pending_."""
    _run_window_close_case(tmp_path, case_name="c_0_5s_normal", close_after_s=0.5, never_answers=False)


_WIN32_PROCESS_LIST_FORBIDDEN_RE = re.compile(
    r"\b(?:"
    r"taskkill|Stop-Process|Kill|Terminate|schtasks|"
    r"(?:Stop|Start|Register|Unregister|Disable|Enable|Set)-ScheduledTask|"
    r"Start-Process|Remove-Item|Invoke-Expression|iex|Invoke-CimMethod|Invoke-WmiMethod|wmic"
    r")\b",
    re.I,
)


def _subprocess_cmd(args: tuple, kwargs: dict):
    return args[0] if args else kwargs.get("args")


def _cmd_exe_stem(cmd) -> str:
    if cmd is None:
        return ""
    if isinstance(cmd, (list, tuple)):
        if not cmd:
            return ""
        first = cmd[0]
        raw = os.fsdecode(first) if isinstance(first, (str, bytes, bytearray, os.PathLike)) else str(first)
    else:
        raw = os.fsdecode(cmd) if isinstance(cmd, (str, bytes, bytearray, os.PathLike)) else str(cmd)
        text = raw.lstrip()
        if not text:
            return ""
        if text[0] in ('"', "'"):
            end = text.find(text[0], 1)
            raw = text[1:end] if end != -1 else text[1:]
        else:
            raw = text.split(None, 1)[0]
    raw = raw.strip().strip("\"'")
    if not raw:
        return ""
    base = re.split(r"[/\\]", raw)[-1]
    return Path(base).stem.lower()


def _is_taskkill_cmd(args: tuple, kwargs: dict) -> bool:
    return _cmd_exe_stem(_subprocess_cmd(args, kwargs)) == "taskkill"


def _is_readonly_win32_process_list(args: tuple, kwargs: dict) -> bool:
    if kwargs.get("shell"):
        return False
    cmd = _subprocess_cmd(args, kwargs)
    if not isinstance(cmd, (list, tuple)) or len(cmd) < 3:
        return False
    if not all(isinstance(part, str) for part in cmd):
        return False
    if _cmd_exe_stem(cmd) != "powershell":
        return False
    flags = [part.lower() for part in cmd[1:-1]]
    if flags[-1] != "-command":
        return False
    if not set(flags).issubset({"-noprofile", "-noninteractive", "-command"}):
        return False
    script = cmd[-1]
    if not re.search(r"\bGet-CimInstance\s+Win32_Process\b", script, re.I):
        return False
    if _WIN32_PROCESS_LIST_FORBIDDEN_RE.search(script):
        return False
    return True


def test_ob10_windows_subprocess_filter_is_strict() -> None:
    """Verify the OB10 Windows subprocess allowlist admits only read-only Win32_Process listing."""
    listing = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
        "$ErrorActionPreference = 'Stop'; $action = ''; "
        "$rows = @(Get-CimInstance Win32_Process | ForEach-Object { "
        "if ($_.CreationDate) { @{pid=$_.ProcessId; parent=$_.ParentProcessId; "
        "created=$_.CreationDate.ToFileTimeUtc(); command=[string]$_.CommandLine} } }); "
        "ConvertTo-Json -Compress -Depth 4 @{processes=$rows; action=[string]$action}",
    ]
    assert _is_readonly_win32_process_list((listing,), {}) is True
    assert _is_readonly_win32_process_list((listing,), {"shell": True}) is False
    assert _is_readonly_win32_process_list((["taskkill", "/PID", "123", "/T", "/F"],), {}) is False
    assert _is_readonly_win32_process_list(
        (["powershell.exe", "-NoProfile", "-Command", "Get-CimInstance Win32_Process; Stop-Process -Id 123"],),
        {},
    ) is False
    assert _is_readonly_win32_process_list(
        (["powershell.exe", "-NoProfile", "-Command", "Get-CimInstance Win32_Process; Stop-ScheduledTask -TaskName x"],),
        {},
    ) is False
    assert _is_readonly_win32_process_list((["cmd.exe", "/c", "echo hi"],), {}) is False

    assert _is_taskkill_cmd((["taskkill", "/PID", "123", "/T", "/F"],), {}) is True
    assert _is_taskkill_cmd(('"C:\\Windows\\System32\\taskkill.exe" /PID 123 /F',), {}) is True
    assert _is_taskkill_cmd((listing,), {}) is False


@pytest.mark.parametrize("terminal_status", ["connected", "closed", "cancelled", "timeout", "error"])
def test_ob10_cancel_finished_session_never_signals_old_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal_status: str,
) -> None:
    """OB10: Cancel on an already-finished session must NEVER signal its stored worker_pid (PID reuse safety)."""
    home = tmp_path / f"ob10_cancel_finished_{terminal_status}"
    sdir = home / "signin_sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    sid = f"si_done_{terminal_status}"

    # Spawn a live unrelated process whose PID matches the finished session's old worker_pid.
    decoy = REAL_POPEN(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    signalled_calls: list[tuple[int, int]] = []
    taskkill_calls: list[object] = []
    real_kill = os.kill

    def spy_kill(pid: int, sig: int) -> None:
        if pid == decoy.pid and sig != 0:
            signalled_calls.append((pid, sig))
        return real_kill(pid, sig)

    def _wrap_proc(real_fn, *, allow_listing: bool):
        def _proc(*a, **k):
            if _is_taskkill_cmd(a, k):
                taskkill_calls.append(_subprocess_cmd(a, k))
                raise OSError("taskkill is blocked in this OB10 test")
            if os.name == "nt" and allow_listing and _is_readonly_win32_process_list(a, k):
                return real_fn(*a, **k)
            raise OSError("subprocess is blocked in the autoclip test suite")
        return _proc

    monkeypatch.setattr(os, "kill", spy_kill)
    monkeypatch.setattr(subprocess, "Popen", _wrap_proc(REAL_POPEN, allow_listing=True))
    monkeypatch.setattr(subprocess, "run", _wrap_proc(REAL_RUN, allow_listing=True))
    monkeypatch.setattr(subprocess, "call", _wrap_proc(None, allow_listing=False))
    monkeypatch.setattr(subprocess, "check_call", _wrap_proc(None, allow_listing=False))
    monkeypatch.setattr(subprocess, "check_output", _wrap_proc(None, allow_listing=False))
    try:
        sess_path = sdir / f"{sid}.json"
        sess_path.write_text(
            json.dumps(
                {
                    "session_id": sid,
                    "platform": "youtube",
                    "status": terminal_status,
                    "worker_pid": decoy.pid,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        res = signin_mod.verb_account_signin_cancel(cfg_mod.load(home), session_id=sid)
        assert res["ok"] is True, f"cancel failed unexpectedly: {res}"

        # Must never send any termination signal or taskkill to the decoy PID, and decoy must stay alive.
        assert signalled_calls == [], (
            f"OB10 violation: cancel on finished status={terminal_status!r} signalled old PID: {signalled_calls}"
        )
        assert taskkill_calls == [], (
            f"OB10 violation: cancel on finished status={terminal_status!r} invoked taskkill: {taskkill_calls}"
        )
        time.sleep(0.15)
        assert decoy.poll() is None, (
            f"OB10 violation: decoy process {decoy.pid} died after cancel on finished status={terminal_status!r}"
        )
        assert _pid_alive(decoy.pid), (
            f"OB10 violation: decoy PID {decoy.pid} is no longer alive after cancel on finished status={terminal_status!r}"
        )

    finally:
        monkeypatch.setattr(os, "kill", real_kill)
        try:
            decoy.terminate()
            decoy.wait(timeout=3)
        except Exception:
            try:
                decoy.kill()
            except Exception:
                pass


def test_ob10_watcher_never_overwrites_cancel(tmp_path: Path) -> None:
    """OB10: Once a session is cancelled, a running watcher exiting on window close must NEVER overwrite status='cancelled'."""
    home = tmp_path / "ob10_watcher_no_overwrite_cancel"
    events_path = tmp_path / "ob10_watcher_hook.jsonl"
    sid: str | None = None

    with LocalFakePlatformServer() as server:
        server.configure("youtube", mode="manual_wait", handle="zz_ob10_cancel_race")
        env = server.env_urls()
        try:
            _, started = run_app(
                home,
                "account-signin-start",
                "--platform",
                "youtube",
                events_path=events_path,
                env_extra=env,
            )
            assert started["ok"] is True, f"signin-start failed: {started}"
            sid = started["session_id"]
            pending_dir = home / "profiles" / f"_pending_{sid}"
            sess_path = home / "signin_sessions" / f"{sid}.json"

            ev = wait_for_hook_event(events_path, "browser_appeared", timeout_s=20.0)
            assert ev is not None, "OB10 watcher test: browser window never appeared within 20s"
            wpid = _read_worker_pid(home, sid)
            exclude = {wpid} if wpid else set()
            main_pids, all_pids = wait_for_browser_pids(pending_dir, exclude_pids=exclude, timeout=5.0)
            wpid = _read_worker_pid(home, sid)
            assert wpid is not None and _pid_alive(wpid), "expected live watcher process"
            main_pids = [p for p in main_pids if p != wpid]
            all_pids = [p for p in all_pids if p != wpid]

            # Simulate cancel writing status='cancelled' right before the live watcher notices browser exit.
            doc = json.loads(sess_path.read_text(encoding="utf-8"))
            doc["status"] = "cancelled"
            doc["code"] = "cancelled"
            doc["error"] = "Sign-in cancelled."
            sess_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")

            # Close ONLY the Chromium window so the real live watcher runs its window_closed finish path.
            signalled = close_browser_pids(main_pids, all_pids)
            assert signalled

            # Wait for the real watcher process to finish and exit completely.
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline and _pid_alive(wpid):
                time.sleep(0.1)
            assert not _pid_alive(wpid), f"watcher pid {wpid} did not exit after browser closed"

            # Session on disk AND via account-signin-status MUST still say cancelled (never closed/error).
            disk_doc = json.loads(sess_path.read_text(encoding="utf-8"))
            assert disk_doc["status"] == "cancelled", (
                f"OB10 violation: exiting watcher overwrote cancelled session on disk with {disk_doc!r}"
            )
            _, st = run_app(
                home,
                "account-signin-status",
                "--session",
                sid,
                events_path=events_path,
                env_extra=env,
            )
            assert st["status"] == "cancelled", (
                f"OB10 violation: account-signin-status returned {st!r} instead of 'cancelled'"
            )
        finally:
            if sid:
                try:
                    run_app(
                        home,
                        "account-signin-cancel",
                        "--session",
                        sid,
                        events_path=events_path,
                        env_extra=env,
                        timeout=20.0,
                    )
                except Exception:
                    pass
