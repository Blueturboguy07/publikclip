"""Cross-platform unit tests for tests/winkit.py.

Runs on both macOS/POSIX and Windows, covering:
- pid_alive (real live/exited processes plus Win32 OpenProcess + GetExitCodeProcess logic)
- locked_file_fingerprint and read_file_or_locked_fingerprint (detecting create, remove, resize, write)
- install_fake_win_proc_tools (taskkill/tasklist faking and blocking all other subprocesses)
- make_unreadable, unreadable_file, UnreadableFiles, and is_readable_file (including Win32 CreateFileW logic)
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path

import pytest

import abkit
import winkit


# ---------------------------------------------------------------------------
# pid_alive
# ---------------------------------------------------------------------------

def test_pid_alive_current_invalid_and_child_lifecycle():
    assert winkit.pid_alive(os.getpid()) is True
    assert winkit.pid_alive(0) is False
    assert winkit.pid_alive(-42) is False

    child = abkit.REAL_POPEN(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert winkit.pid_alive(child.pid) is True
    finally:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
    assert winkit.pid_alive(child.pid) is False


def test_win_pid_alive_logic_all_branches():
    closed: list[int] = []

    class FakeK32:
        def __init__(self, handle: int, ok: bool, code: int, err: int = 0) -> None:
            self._handle = handle
            self._ok = ok
            self._code = code
            self.err = err
            self.open_args: list[tuple[int, bool, int]] = []

        def OpenProcess(self, access: int, inherit: bool, pid: int) -> int:
            self.open_args.append((access, inherit, pid))
            return self._handle

        def GetExitCodeProcess(self, handle: int, ptr: object) -> bool:
            assert handle == self._handle
            if self._ok:
                ctypes.cast(ptr, ctypes.POINTER(ctypes.c_uint32))[0] = self._code
            return self._ok

        def CloseHandle(self, handle: int) -> bool:
            closed.append(handle)
            return True

    # Running process (STILL_ACTIVE == 259)
    k_alive = FakeK32(handle=0x101, ok=True, code=winkit.STILL_ACTIVE)
    assert winkit._win_pid_alive_with(k_alive, lambda: k_alive.err, 1234) is True
    assert k_alive.open_args == [(winkit.PROCESS_QUERY_LIMITED_INFORMATION, False, 1234)]
    assert closed[-1] == 0x101

    # Exited process whose handle still exists (exit code 0)
    k_dead = FakeK32(handle=0x102, ok=True, code=0)
    assert winkit._win_pid_alive_with(k_dead, lambda: k_dead.err, 1235) is False
    assert closed[-1] == 0x102

    # GetExitCodeProcess failure -> False and still closes handle
    k_fail = FakeK32(handle=0x103, ok=False, code=0)
    assert winkit._win_pid_alive_with(k_fail, lambda: k_fail.err, 1236) is False
    assert closed[-1] == 0x103

    # Missing process (OpenProcess returns 0, last error 87)
    k_missing = FakeK32(handle=0, ok=False, code=0, err=87)
    assert winkit._win_pid_alive_with(k_missing, lambda: k_missing.err, 999999) is False

    # Protected process owned by another user (ERROR_ACCESS_DENIED == 5 -> alive)
    k_denied = FakeK32(handle=0, ok=False, code=0, err=winkit.ERROR_ACCESS_DENIED)
    assert winkit._win_pid_alive_with(k_denied, lambda: k_denied.err, 4) is True

    # Invalid PID never calls OpenProcess
    k_zero = FakeK32(handle=0x999, ok=True, code=winkit.STILL_ACTIVE)
    assert winkit._win_pid_alive_with(k_zero, lambda: 0, 0) is False
    assert k_zero.open_args == []


# ---------------------------------------------------------------------------
# locked_file_fingerprint and snapshot_dir
# ---------------------------------------------------------------------------

def test_locked_file_fingerprint_detects_resize_write_create_and_remove(tmp_path: Path, monkeypatch):
    root = tmp_path / "snap"
    root.mkdir()
    normal = root / "normal.txt"
    normal.write_bytes(b"hello")
    lock = root / "loop.lock"
    lock.write_bytes(b"1")

    fp1 = winkit.locked_file_fingerprint(lock)
    assert fp1.startswith(b"<LOCKED:")
    assert fp1 == winkit.locked_file_fingerprint(lock)

    # Resize / append is noticed
    lock.write_bytes(b"12345")
    fp2 = winkit.locked_file_fingerprint(lock)
    assert fp2 != fp1

    # Same-size write past byte 0 is noticed even if mtime were unchanged
    st_before = os.stat(lock)
    lock.write_bytes(b"19999")
    os.utime(lock, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    fp3 = winkit.locked_file_fingerprint(lock)
    assert fp3 != fp2

    # mtime-only touch is noticed
    os.utime(lock, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 2_000_000_000))
    fp4 = winkit.locked_file_fingerprint(lock)
    assert fp4 != fp3

    # Simulated Windows PermissionError on loop.lock inside snapshot_dir:
    # normal.txt still gets full raw bytes, lock gets fingerprint, and mutations are caught.
    real_read_bytes = Path.read_bytes

    def fake_read_bytes(self: Path) -> bytes:
        if self.name == "loop.lock":
            raise PermissionError(13, "Permission denied")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)
    monkeypatch.setattr(winkit.os, "name", "nt")

    snap_a = abkit.snapshot_dir(root)
    assert snap_a["normal.txt"] == b"hello"
    assert snap_a["loop.lock"].startswith(b"<LOCKED:")
    assert abkit.snapshot_dir(root) == snap_a

    # Writing to loop.lock changes snapshot
    lock.write_bytes(b"1abcd")
    assert abkit.snapshot_dir(root) != snap_a

    # Removing loop.lock changes snapshot
    lock.unlink()
    snap_removed = abkit.snapshot_dir(root)
    assert "loop.lock" not in snap_removed
    assert snap_removed != snap_a

    # Creating loop.lock again changes snapshot
    lock.write_bytes(b"1")
    snap_created = abkit.snapshot_dir(root)
    assert "loop.lock" in snap_created
    assert snap_created != snap_removed


def test_read_file_or_locked_fingerprint_reraises_permission_error_on_posix(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(winkit.os, "name", "posix")
    p = tmp_path / "secret.bin"
    p.write_bytes(b"abc")

    def boom(self: Path) -> bytes:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(Path, "read_bytes", boom)
    with pytest.raises(PermissionError):
        winkit.read_file_or_locked_fingerprint(p)


def test_snapshot_dir_with_real_held_loop_lock(tmp_path: Path):
    home = tmp_path / "held"
    home.mkdir()
    (home / "data.txt").write_bytes(b"keep")
    lock = home / "loop.lock"
    with abkit.hold_loop_lock(lock):
        s1 = abkit.snapshot_dir(home)
        s2 = abkit.snapshot_dir(home)
        assert s1 == s2
        assert s1["data.txt"] == b"keep"
        assert "loop.lock" in s1


# ---------------------------------------------------------------------------
# FakeWinProcTools (taskkill / tasklist)
# ---------------------------------------------------------------------------

def test_fake_win_proc_tools_records_only_taskkill_and_tracks_liveness(monkeypatch):
    fake = winkit.install_fake_win_proc_tools(monkeypatch, alive_pids={5001, 5002})

    # tasklist tells the truth and never appends to killed
    r1 = subprocess.run(["tasklist", "/FI", "PID eq 5001", "/NH"], capture_output=True, text=True, timeout=5)
    assert "5001" in r1.stdout
    r_dead = subprocess.run(["tasklist", "/FI", "PID eq 9999", "/NH"], capture_output=True, text=True, timeout=5)
    assert "9999" not in r_dead.stdout
    assert fake.killed == []
    assert fake.list_queries == [5001, 9999]

    # taskkill records only the stopped PID and marks it dead while leaving 5002 alive
    rk = subprocess.run(["taskkill", "/PID", "5001", "/T"], capture_output=True, timeout=10)
    assert rk.returncode == 0
    assert isinstance(rk.stdout, bytes)
    assert fake.killed == [5001]
    assert fake.kill_calls == [(5001, False)]

    r1_after = subprocess.run(["tasklist", "/FI", "PID eq 5001", "/NH"], capture_output=True, text=True, timeout=5)
    assert "5001" not in r1_after.stdout
    r2_after = subprocess.run(["tasklist", "/FI", "PID eq 5002", "/NH"], capture_output=True, text=True, timeout=5)
    assert "5002" in r2_after.stdout

    # Forced kill records force=True
    rk2 = subprocess.run(["taskkill.exe", "/PID", "5002", "/T", "/F"], capture_output=True, text=True, timeout=10)
    assert rk2.returncode == 0
    assert isinstance(rk2.stdout, str)
    assert fake.killed == [5001, 5002]
    assert fake.kill_calls == [(5001, False), (5002, True)]

    # Every other command and shell=True remain blocked by conftest.guards
    with pytest.raises(OSError, match="subprocess is blocked"):
        subprocess.run([sys.executable, "-c", "print(1)"])
    with pytest.raises(OSError, match="subprocess is blocked"):
        subprocess.run(["taskkill", "/PID", "5001"], shell=True)
    with pytest.raises(OSError, match="subprocess is blocked"):
        subprocess.run(["taskkill", "/IM", "python.exe"])


# ---------------------------------------------------------------------------
# make_unreadable / unreadable_file / UnreadableFiles / is_readable_file
# ---------------------------------------------------------------------------

def test_unreadable_file_blocks_reads_and_always_restores(tmp_path: Path):
    p = tmp_path / "clip.bin"
    p.write_bytes(b"video-bytes")
    assert winkit.is_readable_file(p) is True

    can_block = (os.name == "nt") or (hasattr(os, "geteuid") and os.geteuid() != 0)
    with winkit.unreadable_file(p):
        assert p.is_file() is True
        if can_block:
            assert winkit.is_readable_file(p) is False
            with pytest.raises(PermissionError):
                p.read_bytes()

    assert winkit.is_readable_file(p) is True
    assert p.read_bytes() == b"video-bytes"
    p.unlink()
    assert not p.exists()


def test_unreadable_files_collector_restores_multiple_on_exception(tmp_path: Path):
    p1 = tmp_path / "a.bin"
    p2 = tmp_path / "b.bin"
    p1.write_bytes(b"aaa")
    p2.write_bytes(b"bbb")

    with pytest.raises(RuntimeError, match="boom"):
        with winkit.UnreadableFiles() as u:
            u.lock(p1)
            u.lock(p2)
            raise RuntimeError("boom")

    assert p1.read_bytes() == b"aaa"
    assert p2.read_bytes() == b"bbb"


def test_win_make_unreadable_logic_createfilew_and_idempotent_close(tmp_path: Path):
    target = tmp_path / "sample.mp4"
    target.write_bytes(b"mp4")

    calls: list[tuple] = []
    closed: list[int] = []

    class FakeK32:
        def __init__(self, handle: object, err: int = 0) -> None:
            self._handle = handle
            self._err = err

        def CreateFileW(self, path, access, share, sec, disp, attrs, tmpl):
            calls.append((path, access, share, disp, attrs))
            return self._handle

        def CloseHandle(self, handle) -> bool:
            closed.append(handle)
            return True

    k_ok = FakeK32(handle=0x555)
    restore = winkit._win_make_unreadable_with(k_ok, lambda: 0, target)
    assert calls == [
        (str(target), winkit.GENERIC_READ, winkit.FILE_SHARE_NONE, winkit.OPEN_EXISTING, winkit.FILE_ATTRIBUTE_NORMAL)
    ]
    restore()
    restore()  # idempotent
    assert closed == [0x555]

    k_bad = FakeK32(handle=winkit.INVALID_HANDLE_VALUE, err=32)
    with pytest.raises(OSError):
        winkit._win_make_unreadable_with(k_bad, lambda: 32, target)
