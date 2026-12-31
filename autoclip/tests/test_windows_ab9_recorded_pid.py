"""AB9 on Windows: recorded bot.pid ownership vs PID reuse with real processes."""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator

import pytest

from abkit import REAL_POPEN, bot_pid_record
from wbkit import guarded_app
from winkit import pid_alive

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows-only AB9 recorded-PID tests")


@contextlib.contextmanager
def _spawn_unrelated_process() -> Iterator[subprocess.Popen[str]]:
    """Start a real live unrelated Python process and wait until it is running."""
    proc = REAL_POPEN(
        [sys.executable, "-c", "import sys; print('READY', flush=True); sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        ready = proc.stdout.readline().strip()
        if ready != "READY":
            err = proc.stderr.read() if proc.stderr else ""
            raise AssertionError(f"unrelated process failed to start: ready={ready!r} err={err!r}")
        yield proc
    finally:
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def test_ab9_windows_recorded_pid_before_record_returns_not_our_process(tmp_path: Path) -> None:
    """AB9: When bot.pid names a live unrelated process started BEFORE bot.pid was written,
    bot-stop must refuse with ok=False, code='not_our_process', and leave the process alive."""
    home = tmp_path / "home_before"
    home.mkdir(parents=True, exist_ok=True)
    (home / "accounts.yaml").write_text("accounts: []\n", encoding="utf-8")

    with _spawn_unrelated_process() as unrelated:
        time.sleep(0.05)
        (home / "bot.pid").write_text(bot_pid_record(unrelated.pid, home), encoding="utf-8")

        reply = guarded_app(home, "bot-stop", pids=())
        assert reply["ok"] is False, f"AB9 violation: expected refusal, got {reply!r}"
        assert reply["code"] == "not_our_process", f"AB9 violation: expected not_our_process, got {reply!r}"
        time.sleep(0.15)
        assert unrelated.poll() is None, "AB9 violation: unrelated process was terminated!"
        assert pid_alive(unrelated.pid), "AB9 violation: unrelated PID is no longer alive!"


def test_ab9_windows_recorded_pid_after_record_reports_stopped(tmp_path: Path) -> None:
    """AB9: When bot.pid names a live unrelated process started AFTER bot.pid was written
    (PID reuse), bot-stop must report ok=True, running=False, and leave the process alive."""
    home = tmp_path / "home_after"
    home.mkdir(parents=True, exist_ok=True)
    (home / "accounts.yaml").write_text("accounts: []\n", encoding="utf-8")

    with _spawn_unrelated_process() as unrelated:
        pid_file = home / "bot.pid"
        pid_file.write_text(bot_pid_record(unrelated.pid, home), encoding="utf-8")
        old_time = time.time() - 3600.0
        os.utime(pid_file, (old_time, old_time))

        reply = guarded_app(home, "bot-stop", pids=())
        assert reply["ok"] is True, f"AB9 violation: expected ok=True on reused PID, got {reply!r}"
        assert reply.get("running") is False, f"AB9 violation: expected running=False, got {reply!r}"
        time.sleep(0.15)
        assert unrelated.poll() is None, "AB9 violation: unrelated process was terminated!"
        assert pid_alive(unrelated.pid), "AB9 violation: unrelated PID is no longer alive!"
