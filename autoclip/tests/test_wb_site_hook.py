"""Cross-platform tests for wb_site_hook.sitecustomize process guard.

Exercises Windows-shaped subprocess.Popen audit events (executable=None with a
single command string, quoted or unquoted) as well as list-form and POSIX-shaped
events so the audit hook never fails with TypeError and stays strict everywhere.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from abkit import REAL_POPEN

HOOK_PATH = Path(__file__).resolve().parent / "wb_site_hook" / "sitecustomize.py"


def _load_hook():
    spec = importlib.util.spec_from_file_location("wb_site_hook_under_test", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_guard(allowed: set[int]):
    mod = _load_hook()
    denied: list[str] = []

    def deny(message: str) -> None:
        denied.append(message)
        raise PermissionError(message)

    return mod.make_process_guard(allowed, deny), denied


@pytest.mark.parametrize(
    ("executable", "command"),
    [
        (None, "powershell.exe -NoProfile -NonInteractive -Command Get-CimInstance Win32_Process"),
        (
            None,
            '"C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" '
            '-NoProfile -Command "Get-CimInstance Win32_Process; Get-ScheduledTask -TaskName autoclip-loop"',
        ),
        (None, ["powershell.exe", "-NoProfile", "-Command", "Get-CimInstance Win32_Process"]),
        (None, "taskkill /PID 1234 /T /F"),
        (None, '"C:\\Windows\\System32\\taskkill.exe" /PID 1234 /T /F'),
        (None, ["C:\\Windows\\System32\\taskkill.exe", "/PID", "1234", "/T", "/F"]),
        ("C:\\Windows\\System32\\taskkill.exe", ["taskkill", "/PID", "1234", "/T", "/F"]),
        ("/usr/bin/taskkill", ["taskkill", "/PID", "1234", "/T", "/F"]),
        (None, ""),
        (None, []),
        (None, None),
    ],
)
def test_guard_allows_safe_commands_and_allowed_taskkill(executable, command):
    audit, denied = _build_guard({1234})
    audit("subprocess.Popen", (executable, command, None, None))
    assert denied == []


@pytest.mark.parametrize(
    ("executable", "command"),
    [
        (None, "taskkill /PID 9999 /T /F"),
        (None, '"C:\\Windows\\System32\\taskkill.exe" /PID 9999 /T /F'),
        (None, "'C:\\Program Files\\Tools\\taskkill.exe' /PID 9999 /F"),
        (None, "C:\\Windows\\System32\\TASKKILL.EXE /F /PID 9999"),
        (None, ["taskkill", "/PID", "9999", "/T", "/F"]),
        (None, ["C:\\Windows\\System32\\taskkill.exe", "/PID", "9999"]),
        ("C:\\Windows\\System32\\taskkill.exe", ["taskkill", "/PID", "9999"]),
        ("/usr/bin/taskkill", ["taskkill", "/PID", "9999"]),
        (None, "taskkill /PID 1234 /PID 9999 /F"),
        (None, "taskkill /IM python.exe /F"),
        (None, ["taskkill", "/PID", "not-a-pid"]),
    ],
)
def test_guard_refuses_disallowed_taskkill_in_all_forms(executable, command):
    audit, denied = _build_guard({1234})
    with pytest.raises(PermissionError):
        audit("subprocess.Popen", (executable, command, None, None))
    assert len(denied) == 1


@pytest.mark.parametrize(
    ("executable", "command"),
    [
        (None, "schtasks /End /TN autoclip-loop"),
        (None, '"C:\\Windows\\System32\\schtasks.exe" /Run /TN autoclip-loop'),
        (None, "C:\\Windows\\System32\\SCHTASKS.EXE /Query"),
        (None, ["schtasks", "/End", "/TN", "autoclip-loop"]),
        (None, ["C:\\Windows\\System32\\schtasks.exe", "/End", "/TN", "autoclip-loop"]),
        ("C:\\Windows\\System32\\schtasks.exe", ["schtasks", "/End", "/TN", "autoclip-loop"]),
        (None, 'powershell.exe -NoProfile -Command "Stop-ScheduledTask -TaskName autoclip-loop"'),
        (
            None,
            '"C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" '
            '-Command "Register-ScheduledTask -TaskName x"',
        ),
        (None, ["powershell.exe", "-Command", "Start-ScheduledTask -TaskName autoclip-loop"]),
        (None, ["powershell.exe", "-Command", "Unregister-ScheduledTask -TaskName autoclip-loop"]),
        (None, ["powershell.exe", "-Command", "Disable-ScheduledTask -TaskName autoclip-loop"]),
        ("powershell.exe", ["powershell.exe", "-Command", "Stop-ScheduledTask -TaskName autoclip-loop"]),
    ],
)
def test_guard_refuses_schtasks_and_scheduled_task_mutations(executable, command):
    audit, denied = _build_guard({1234})
    with pytest.raises(PermissionError):
        audit("subprocess.Popen", (executable, command, None, None))
    assert len(denied) == 1


def test_guard_os_kill_rules():
    audit, denied = _build_guard({1234})
    audit("os.kill", (9999, 0))
    audit("os.kill", (1234, 15))
    assert denied == []
    with pytest.raises(PermissionError):
        audit("os.kill", (9999, 15))
    with pytest.raises(PermissionError):
        audit("os.killpg", (9999, 9))
    assert len(denied) == 2


def test_guard_subprocess_audit_hook_end_to_end(tmp_path: Path):
    """Verify the installed sys.addaudithook handles Windows-shaped events in a real Python process."""
    denied_file = tmp_path / "denied.txt"
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(HOOK_PATH.parent)
    env["WB_TEST"] = "1"
    env["WB_ALLOWED_PIDS"] = "4242"
    env["WB_DENIED_PROCESS"] = str(denied_file)

    script = (
        "import sys\n"
        "sys.audit('subprocess.Popen', None, 'powershell.exe -NoProfile -Command Get-CimInstance Win32_Process', None, None)\n"
        "sys.audit('subprocess.Popen', None, '\"C:\\\\Windows\\\\System32\\\\taskkill.exe\" /PID 4242 /T /F', None, None)\n"
        "try:\n"
        "    sys.audit('subprocess.Popen', None, '\"C:\\\\Windows\\\\System32\\\\taskkill.exe\" /PID 9999 /T /F', None, None)\n"
        "except PermissionError:\n"
        "    print('REFUSED_OK')\n"
        "else:\n"
        "    raise SystemExit(2)\n"
    )
    proc = REAL_POPEN(
        [sys.executable, "-c", script],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stdout, stderr = proc.communicate(timeout=15)
    assert proc.returncode == 0, f"stdout={stdout!r} stderr={stderr!r}"
    assert "REFUSED_OK" in stdout
    assert denied_file.exists()
    assert "9999" in denied_file.read_text(encoding="utf-8")
