"""Process boundaries for the Windows bot contract tests."""
from contextlib import contextmanager
import ctypes
import os
from pathlib import Path
import subprocess
import sys

from abkit import REAL_POPEN, run_bridge
from apphookkit import build_child_env, wait_for_pid_exit


# WB1 to WB5 state no time limit. These only end a test whose program never answers, and a busy or slow Windows PC
# must be able to meet them.
ANSWER_S = 90
EXIT_S = 30


def env_for(home, **extra):
    sandbox_user = str(home.parent / "test-user")
    env = build_child_env(home, extra={
        "HOME": sandbox_user,
        "USERPROFILE": sandbox_user,
        "AUTOCLIP_DATA": str(home / "data"),
        "PUBLIKCLIP_HOME": str(home / "studio"),
        "PUBLIKCLIP_REPO": str(home / "stand-in-repo"),
        "PUBLIKCLIP_WORKTREE": str(home / "stand-in-repo"),
        "WB_TEST": "1",
        **extra,
    })
    env["PYTHONPATH"] = os.pathsep.join((str(Path(__file__).with_name("wb_site_hook")), env["PYTHONPATH"]))
    return env


def app(home, *args, timeout=ANSWER_S, **extra):
    return run_bridge(home, *args, env_extra=env_for(home, **extra), timeout=timeout)[1]


def guarded_app(home, *args, pids, timeout=ANSWER_S, **extra):
    denied = home.parent / "unexpected-process-operation.txt"
    try:
        return app(
            home, *args, timeout=timeout, WB_ALLOWED_PIDS=",".join(map(str, pids)),
            WB_DENIED_PROCESS=str(denied), **extra,
        )
    finally:
        if denied.exists():
            raise AssertionError(denied.read_text(encoding="utf-8"))


def run_process(argv, *, timeout=ANSWER_S, **kwargs):
    with REAL_POPEN(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        assert proc.returncode == 0, (argv, proc.returncode, stdout, stderr)
        return stdout


@contextmanager
def child(argv, **kwargs):
    proc = REAL_POPEN(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=EXIT_S)


@contextmanager
def owned_pid(pid):
    """Retain a Windows process handle or clean up a PID recorded by our own child."""
    if os.name != "nt":
        try:
            yield
        finally:
            if not wait_for_pid_exit(pid, timeout_s=0.15):
                try:
                    os.kill(pid, 9)
                except ProcessLookupError:
                    pass
        return

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.TerminateProcess.argtypes = (ctypes.c_void_p, ctypes.c_uint)
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = kernel.OpenProcess(1, False, pid)
    try:
        yield
    finally:
        if handle:
            kernel.TerminateProcess(handle, 1)
            kernel.CloseHandle(handle)


SLEEP_CHILD = [sys.executable, "-c", "import time; time.sleep(600)"]  # longer than any wait, so it never ends by itself
