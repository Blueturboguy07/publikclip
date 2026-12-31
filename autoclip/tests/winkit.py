"""Small Windows-safe test helpers shared across autoclip tests.

All helpers keep POSIX/Mac behaviour unchanged while using native Win32 APIs
or accurate Windows subprocess fakes when running on Windows (os.name == "nt").
"""
from __future__ import annotations

import contextlib
import ctypes
import hashlib
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
ERROR_ACCESS_DENIED = 5

GENERIC_READ = 0x80000000
FILE_SHARE_NONE = 0
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_TASKLIST_PID_RE = re.compile(r"^PID\s+eq\s+(\d+)$", re.IGNORECASE)


def _get_win_kernel32() -> Any:
    """Return a kernel32 WinDLL with explicit 64-bit-safe argtypes and restypes."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p

    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    k32.GetExitCodeProcess.restype = ctypes.c_int

    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int

    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p
    return k32


def _win_pid_alive_with(
    kernel32: Any,
    get_last_error: Callable[[], int],
    pid: int,
) -> bool:
    """Core Win32 liveness check using OpenProcess + GetExitCodeProcess (testable on any OS)."""
    if pid <= 0:
        return False
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return get_last_error() == ERROR_ACCESS_DENIED
    try:
        exit_code = ctypes.c_uint32(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        if not ok:
            return False
        return int(exit_code.value) == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid: int) -> bool:
    """Return True if process `pid` is still running (POSIX kill(0), Win32 OpenProcess + GetExitCodeProcess)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        return _win_pid_alive_with(_get_win_kernel32(), ctypes.get_last_error, pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def locked_file_fingerprint(path: Path) -> bytes:
    """Metadata and unlocked-tail fingerprint for a file whose bytes cannot be read due to a Windows lock.

    Detects creation, removal, resizing, writes (via mtime_ns and unlocked tail bytes),
    and file replacement (via dev/ino/ctime_ns). Omits atime so probing never perturbs it.
    """
    st = os.lstat(path)
    tail_sig = "unreadable"
    try:
        with path.open("rb") as fh:
            if st.st_size > 1:
                fh.seek(1)
                tail_sig = hashlib.sha256(fh.read()).hexdigest()
            else:
                tail_sig = "empty"
    except OSError:
        tail_sig = "unreadable"
    return (
        f"<LOCKED:dev={st.st_dev}:ino={st.st_ino}:size={st.st_size}:"
        f"mtime_ns={st.st_mtime_ns}:ctime_ns={st.st_ctime_ns}:tail={tail_sig}>"
    ).encode("utf-8")


def read_file_or_locked_fingerprint(path: Path) -> bytes:
    """Read raw bytes of `path`; on Windows only, fall back to a lock fingerprint on PermissionError."""
    try:
        return path.read_bytes()
    except PermissionError:
        if os.name == "nt":
            return locked_file_fingerprint(path)
        raise


def _win_make_unreadable_with(
    kernel32: Any,
    get_last_error: Callable[[], int],
    path: Path,
) -> Callable[[], None]:
    """Core Win32 exclusive-open (FILE_SHARE_NONE) helper (testable on any OS)."""
    handle = kernel32.CreateFileW(
        str(path),
        GENERIC_READ,
        FILE_SHARE_NONE,
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle in (None, 0, INVALID_HANDLE_VALUE):
        err = get_last_error()
        raise OSError(err, f"CreateFileW failed to lock {path} with share_mode=0 (winerror={err})")

    closed = False

    def _restore() -> None:
        nonlocal closed
        if not closed:
            closed = True
            kernel32.CloseHandle(handle)

    return _restore


def make_unreadable(path: Path) -> Callable[[], None]:
    """Make an existing file unreadable to open('rb') and return an idempotent cleanup callable.

    On POSIX, uses chmod(0o000) and restores the previous mode.
    On Windows, holds a CreateFileW handle with dwShareMode=0 (FILE_SHARE_NONE), which causes
    any subsequent open() to fail with PermissionError (WinError 32) even under Administrator,
    while os.stat() / Path.is_file() still succeed; cleanup closes the handle cleanly.
    """
    if os.name == "nt":
        return _win_make_unreadable_with(_get_win_kernel32(), ctypes.get_last_error, path)

    old_mode = stat.S_IMODE(path.stat().st_mode) or 0o644
    os.chmod(path, 0o000)
    restored = False

    def _restore() -> None:
        nonlocal restored
        if not restored:
            restored = True
            try:
                if path.exists():
                    os.chmod(path, old_mode)
            except OSError:
                pass

    return _restore


@contextlib.contextmanager
def unreadable_file(path: Path) -> Iterator[None]:
    """Context manager that makes `path` unreadable for the duration of the block and always restores it."""
    restore = make_unreadable(path)
    try:
        yield
    finally:
        restore()


class UnreadableFiles:
    """Collector of unreadable files whose locks/modes are guaranteed to be undone on restore() / exit."""

    def __init__(self) -> None:
        self._restorers: list[Callable[[], None]] = []

    def lock(self, path: Path) -> None:
        self._restorers.append(make_unreadable(path))

    def restore(self) -> None:
        while self._restorers:
            fn = self._restorers.pop()
            try:
                fn()
            except OSError:
                pass

    def __enter__(self) -> UnreadableFiles:
        return self

    def __exit__(self, *exc: object) -> None:
        self.restore()


def is_readable_file(path: Path) -> bool:
    """Return True iff `path` can actually be opened and read (unlike os.access on Windows)."""
    try:
        with path.open("rb") as fh:
            fh.read(1)
        return True
    except OSError:
        return False


def _parse_taskkill_pid(cmd: list[str]) -> tuple[int, bool] | None:
    pid: int | None = None
    forced = False
    i = 1
    while i < len(cmd):
        tok = cmd[i].lower()
        if tok == "/pid" and i + 1 < len(cmd):
            try:
                pid = int(cmd[i + 1])
            except ValueError:
                return None
            i += 2
            continue
        if tok == "/f":
            forced = True
        i += 1
    if pid is None:
        return None
    return pid, forced


def _parse_tasklist_pid(cmd: list[str]) -> int | None:
    i = 1
    while i < len(cmd):
        if cmd[i].lower() == "/fi" and i + 1 < len(cmd):
            m = _TASKLIST_PID_RE.fullmatch(cmd[i + 1].strip())
            if m:
                return int(m.group(1))
            return None
        i += 1
    return None


class FakeWinProcTools:
    """Fake Windows taskkill/tasklist subprocess.run handler that never touches real processes."""

    def __init__(self, alive_pids: Iterable[int] = ()) -> None:
        self.alive: set[int] = {int(p) for p in alive_pids}
        self.killed: list[int] = []
        self.kill_calls: list[tuple[int, bool]] = []
        self.list_queries: list[int] = []

    def handle_run(
        self,
        prev_run: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        if kwargs.get("shell"):
            return prev_run(*args, **kwargs)
        raw_cmd = args[0] if args else kwargs.get("args")
        if not isinstance(raw_cmd, (list, tuple)) or not raw_cmd:
            return prev_run(*args, **kwargs)
        cmd = [str(x) for x in raw_cmd]
        exe = Path(cmd[0]).name.lower()

        text_mode = bool(kwargs.get("text") or kwargs.get("universal_newlines") or kwargs.get("encoding"))

        def _fmt(s: str) -> str | bytes:
            return s if text_mode else s.encode("utf-8")

        if exe in ("taskkill", "taskkill.exe"):
            parsed = _parse_taskkill_pid(cmd)
            if parsed is None:
                return prev_run(*args, **kwargs)
            pid, forced = parsed
            self.killed.append(pid)
            self.kill_calls.append((pid, forced))
            was_alive = pid in self.alive
            self.alive.discard(pid)
            if was_alive:
                out = f"SUCCESS: Sent termination signal to the process with PID {pid}.\n"
                return subprocess.CompletedProcess(cmd, 0, stdout=_fmt(out), stderr=_fmt(""))
            err = f'ERROR: The process "{pid}" not found.\n'
            return subprocess.CompletedProcess(cmd, 128, stdout=_fmt(""), stderr=_fmt(err))

        if exe in ("tasklist", "tasklist.exe"):
            pid = _parse_tasklist_pid(cmd)
            if pid is None:
                return prev_run(*args, **kwargs)
            self.list_queries.append(pid)
            if pid in self.alive:
                out = f"python.exe {pid:>20} Console                    1     10,000 K\n"
            else:
                out = "INFO: No tasks are running which match the specified criteria.\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=_fmt(out), stderr=_fmt(""))

        return prev_run(*args, **kwargs)


def install_fake_win_proc_tools(
    monkeypatch: Any,
    *,
    alive_pids: Iterable[int] = (),
) -> FakeWinProcTools:
    """Patch subprocess.run so taskkill/tasklist are faked cleanly while all other subprocesses stay blocked."""
    fake = FakeWinProcTools(alive_pids=alive_pids)
    base_run = getattr(subprocess.run, "_winkit_base_run", subprocess.run)

    def _wrapped_run(*args: Any, **kwargs: Any) -> Any:
        return fake.handle_run(base_run, args, kwargs)

    _wrapped_run._winkit_base_run = base_run  # type: ignore[attr-defined]
    monkeypatch.setattr(subprocess, "run", _wrapped_run)
    return fake
