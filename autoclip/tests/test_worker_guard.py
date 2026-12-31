"""The shared set-up catches a loop worker that outlives its test (tests/workerguard.py).

Each case runs a real pytest, with a copy of this suite's conftest.py, on small made-up tests."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

_LEFT_BEHIND = '''
import socket, threading
from concurrent.futures import ThreadPoolExecutor

release, tried = threading.Event(), threading.Event()

def job():
    release.wait(30)
    try:
        socket.getaddrinfo("example.invalid", 443)
    except OSError:
        pass
    tried.set()

def test_1_leaves_a_worker_behind():
    ThreadPoolExecutor(max_workers=1, thread_name_prefix="research").submit(job)

def test_2_is_not_blamed(guards):
    release.set()
    assert tried.wait(30)
    assert guards.net == []
'''

_OWN_WORKER = '''
import socket
from concurrent.futures import ThreadPoolExecutor

def job():
    try:
        socket.getaddrinfo("example.invalid", 443)
    except OSError:
        pass

def test_waited_for_by_the_test(guards):
    ThreadPoolExecutor(max_workers=1, thread_name_prefix="heavy").submit(job).result()
    assert not guards.net, "own worker caught"

def test_not_waited_for(guards):
    ThreadPoolExecutor(max_workers=1, thread_name_prefix="research").submit(job)

def test_after(guards):
    assert not guards.net
'''


def _run(tmp_path, monkeypatch, body: str) -> str:
    monkeypatch.undo()  # this test starts one real subprocess: the inner pytest, which has its own guards
    shutil.copy(HERE / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_inner.py").write_text(body, encoding="utf-8")
    import subprocess

    path = os.pathsep.join([str(HERE), str(HERE.parent / "src")])
    env = {**os.environ, "PYTHONPATH": path, "AUTOCLIP_TEST_WORKER_LIMIT": "1"}
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider", "--rootdir", str(tmp_path),
         str(tmp_path / "test_inner.py")], capture_output=True, text=True, env=env, timeout=120, cwd=tmp_path)
    return done.stdout + done.stderr


def test_a_worker_left_behind_fails_the_test_that_started_it_and_no_other(tmp_path, monkeypatch):
    out = _run(tmp_path, monkeypatch, _LEFT_BEHIND)
    assert "1 failed, 1 passed" in out, out
    assert "worker left behind: test_inner.py::test_1_leaves_a_worker_behind" in out, out
    assert "late try by a worker left behind: test_inner.py::test_1_leaves_a_worker_behind: network" in out, out


def test_a_tests_own_worker_that_reaches_the_network_is_still_caught(tmp_path, monkeypatch):
    out = _run(tmp_path, monkeypatch, _OWN_WORKER)
    assert "1 failed, 2 passed" in out, out
    assert "own worker caught" in out, out
