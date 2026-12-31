"""Tests for atomic, corruption-free JSONL writes in autoclip.config.log_event."""

from __future__ import annotations

import json
import os
import sys
import threading
import types
from pathlib import Path

import pytest

from autoclip import config


def test_log_event_writes_valid_single_jsonl_line(make_env):
    env = make_env()
    config.log_event(env.cfg, "loop", "info", "tick ok\nwith newline", worker="w1", count=3)
    log_file = env.cfg.logs_dir / "loop.jsonl"
    raw_lines = log_file.read_bytes().splitlines()
    assert len(raw_lines) == 1
    rec = json.loads(raw_lines[0].decode("utf-8"))
    assert rec["stage"] == "loop"
    assert rec["level"] == "info"
    assert rec["msg"] == "tick ok\nwith newline"
    assert rec["worker"] == "w1"
    assert rec["count"] == 3


def test_log_event_concurrent_threads_never_interleave(make_env):
    env = make_env()
    n_threads = 8
    n_per_thread = 60
    big_blob = "X" * 4096
    errors: list[BaseException] = []

    def _worker(tid: int) -> None:
        try:
            for seq in range(n_per_thread):
                config.log_event(env.cfg, "loop", "info", f"t{tid}-{seq}", tid=tid, seq=seq, pad=big_blob)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    lines = (env.cfg.logs_dir / "loop.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == n_threads * n_per_thread
    seen = set()
    for line in lines:
        rec = json.loads(line)
        assert len(rec["pad"]) == 4096
        seen.add((rec["tid"], rec["seq"]))
    assert len(seen) == n_threads * n_per_thread


@pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork required for multi-process test")
def test_log_event_concurrent_processes_never_interleave(tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    cfg = types.SimpleNamespace(logs_dir=logs_dir)
    n_procs = 4
    n_per_proc = 50
    pad = "Z" * 9000
    child_pids: list[int] = []

    for worker_id in range(n_procs):
        pid = os.fork()
        if pid == 0:
            try:
                for seq in range(n_per_proc):
                    config.log_event(cfg, "loop", "info", f"p{worker_id}-{seq}", pid=worker_id, seq=seq, pad=pad)
                os._exit(0)
            except BaseException:
                os._exit(1)
        child_pids.append(pid)

    for pid in child_pids:
        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0

    lines = (logs_dir / "loop.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == n_procs * n_per_proc
    seen = set()
    for line in lines:
        rec = json.loads(line)
        assert len(rec["pad"]) == 9000
        seen.add((rec["pid"], rec["seq"]))
    assert len(seen) == n_procs * n_per_proc


def test_append_jsonl_line_handles_short_os_writes(tmp_path, monkeypatch):
    target = tmp_path / "loop.jsonl"
    real_write = os.write
    calls: list[int] = []

    def _chunked_write(fd: int, data) -> int:
        chunk = bytes(data)[:11]
        calls.append(len(chunk))
        return real_write(fd, chunk)

    monkeypatch.setattr(os, "write", _chunked_write)
    payload = (json.dumps({"stage": "loop", "msg": "chunked-write-test"}) + "\n").encode("utf-8")
    config._append_jsonl_line(target, payload)

    assert len(calls) > 1
    assert target.read_bytes() == payload
    assert json.loads(target.read_text(encoding="utf-8"))["msg"] == "chunked-write-test"


def test_append_jsonl_line_windows_high_offset_lock_and_unlock(tmp_path, monkeypatch):
    target = tmp_path / "loop.jsonl"
    ops: list[tuple] = []

    fake_msvcrt = types.SimpleNamespace(
        LK_LOCK=1,
        LK_UNLCK=0,
        locking=lambda fd, mode, nbytes: ops.append(("lock", mode, nbytes)),
    )
    real_lseek = os.lseek

    def _spy_lseek(fd: int, pos: int, how: int) -> int:
        ops.append(("lseek", pos, how))
        if pos == config._WIN_LOG_LOCK_OFFSET:
            return pos
        return real_lseek(fd, pos, how)

    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr(config.os, "name", "nt")
    monkeypatch.setattr(config.os, "lseek", _spy_lseek)

    payload = b'{"stage":"loop","msg":"win"}\n'
    config._append_jsonl_line(target, payload)

    assert ops == [
        ("lseek", config._WIN_LOG_LOCK_OFFSET, os.SEEK_SET),
        ("lock", fake_msvcrt.LK_LOCK, 1),
        ("lseek", 0, os.SEEK_END),
        ("lseek", config._WIN_LOG_LOCK_OFFSET, os.SEEK_SET),
        ("lock", fake_msvcrt.LK_UNLCK, 1),
    ]
    assert target.read_bytes() == payload


def test_log_event_never_raises_on_io_error(make_env, monkeypatch):
    env = make_env()

    def _deny(*_a, **_k):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(config.os, "open", _deny)
    # Must not raise
    config.log_event(env.cfg, "loop", "error", "cannot write")
