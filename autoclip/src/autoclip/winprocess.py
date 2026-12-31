"""Windows process identity and the posting task action."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass(frozen=True)
class Process:
    pid: int
    parent: int
    created: int
    command: str


@dataclass(frozen=True)
class Snapshot:
    processes: dict[int, Process]
    loop_action: str

    def lineage(self, process: Process) -> Iterator[Process]:
        """Walk parents while their creation times rule out a reused PID."""
        seen = set()
        while process.pid not in seen:
            seen.add(process.pid)
            yield process
            parent = self.processes.get(process.parent)
            if parent is None or parent.created > process.created:
                return
            process = parent


def normal_priority() -> None:
    """Give this process normal CPU, disk and memory priority on Windows; every process it starts inherits it. Task
    Scheduler starts tasks below normal with Low disk priority, which made reads of a busy hard disk 5 to 7 times
    slower (PT3). Does nothing elsewhere and never raises."""
    if os.name != "nt":
        return
    try:
        kernel, ntdll = ctypes.WinDLL("kernel32"), ctypes.WinDLL("ntdll")
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        me = ctypes.c_void_p(kernel.GetCurrentProcess())
        kernel.SetPriorityClass(me, 0x20)  # NORMAL_PRIORITY_CLASS
        for info, value in ((33, 2), (39, 5)):  # ProcessIoPriority and ProcessPagePriority: Normal
            v = ctypes.c_ulong(value)
            ntdll.NtSetInformationProcess(me, info, ctypes.byref(v), ctypes.sizeof(v))
    except Exception:  # noqa: BLE001
        pass


def unix_time(filetime: int) -> float:
    return filetime / 10_000_000 - 11_644_473_600


def snapshot(*, with_task: bool = False) -> Snapshot | None:
    script = (
        "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
        "$ErrorActionPreference = 'Stop'; $action = ''; "
        "$rows = @(Get-CimInstance Win32_Process | ForEach-Object { "
        "if ($_.CreationDate) { @{pid=$_.ProcessId; parent=$_.ParentProcessId; "
        "created=$_.CreationDate.ToFileTimeUtc(); command=[string]$_.CommandLine} } }); "
    )
    if with_task:
        script += (
            "try { $task = Get-ScheduledTask -TaskPath '\\' -TaskName 'autoclip-loop'; "
            "if ($task.State -eq 'Running' -and @($task.Actions).Count -eq 1 -and "
            "[IO.Path]::GetFileName($task.Actions[0].Execute) -ieq 'powershell.exe') "
            "{ $action = $task.Actions[0].Arguments } } catch {} ; "
        )
    script += "ConvertTo-Json -Compress -Depth 4 @{processes=$rows; action=[string]$action}"
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, encoding="utf-8", errors="replace", timeout=12, check=True,
        )
        data = json.loads(result.stdout)
        rows = [Process(**row) for row in data["processes"]]
        return Snapshot({row.pid: row for row in rows}, data["action"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None


def argv(command: str) -> list[str]:
    if not command:
        return []
    from ctypes import wintypes

    parse = ctypes.windll.shell32.CommandLineToArgvW
    parse.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
    parse.restype = ctypes.POINTER(wintypes.LPWSTR)
    free = ctypes.windll.kernel32.LocalFree
    free.argtypes = (wintypes.HLOCAL,)
    free.restype = wintypes.HLOCAL
    count = ctypes.c_int()
    result = parse(command, ctypes.byref(count))
    if not result:
        return []
    try:
        return result[:count.value]
    finally:
        free(result)


_POWERSHELL = re.compile(r'^(?:"(?:[^"]*\\)?powershell\.exe"|[^"\s]*\bpowershell\.exe)\s+(.*)$', re.I | re.S)
_QUOTE = r"['\u2018-\u201b]"
_LITERAL = rf"{_QUOTE}((?:{_QUOTE}{{2}}|[^{_QUOTE[1:-1]}])*){_QUOTE}"
_LOOP_ACTION_HOME = re.compile(rf"^Set-Location (?:-LiteralPath )?{_LITERAL}; \$env:AUTOCLIP_HOME={_LITERAL}; ")


def loop_action_for(command: str, action: str) -> bool:
    match = _POWERSHELL.fullmatch(command)
    return bool(action and match and match[1].rstrip() == action.rstrip())


def loop_task_paths(action: str) -> tuple[str, str] | None:
    """Read the checkout and home from the old or current setup action."""
    action = action.strip()
    encoded = re.search(r" -EncodedCommand ([A-Za-z0-9+/=]+)$", action)
    if encoded:
        try:
            script = base64.b64decode(encoded[1], validate=True).decode("utf-16le")
        except ValueError:
            return None
    else:
        plain = re.search(r' -Command "(.*)"$', action, re.S)
        if not plain:
            return None
        script = plain[1]
    match = _LOOP_ACTION_HOME.match(script)
    if not match or not re.search(r" run --no-sync python -m autoclip loop (?:--home |\*>> )", script):
        return None
    checkout, home = (re.sub(rf"({_QUOTE})\1", r"\1", value) for value in match.groups())
    return checkout, home


@contextmanager
def same_process(process: Process) -> Iterator[bool]:
    """Keep the verified process object open while a caller uses its PID."""
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *((ctypes.POINTER(wintypes.FILETIME),) * 4))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, process.pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        yield False
        return
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            yield False
        else:
            created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            # CIM reports microseconds and FILETIME reports 100 ns ticks.
            yield abs(created - process.created) < 10
    finally:
        kernel.CloseHandle(handle)


def contain_current_process() -> None:
    """Keep this worker and all programs it launches in a kill-on-close job."""
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("per_process_time", ctypes.c_int64), ("per_job_time", ctypes.c_int64),
            ("flags", wintypes.DWORD),
            ("min_working_set", ctypes.c_size_t), ("max_working_set", ctypes.c_size_t),
            ("process_limit", wintypes.DWORD), ("affinity", ctypes.c_size_t),
            ("priority", wintypes.DWORD), ("scheduling_class", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
            ("process_memory_limit", ctypes.c_size_t), ("job_memory_limit", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())):
        error = ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(job)
        raise error
    # The non-inheritable job handle stays open until this process exits.
