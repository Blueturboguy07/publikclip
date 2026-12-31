"""No loop worker may outlive the test that started it.

The loop runs its jobs on pools named "heavy" and "research" (and posts on the "post-lane" thread) and does
not wait for them when it stops. A job left running after its test ended reaches the next test's network
guards, and that test fails for something it never did. So when a test's setup, body or teardown ends, the
jobs it started are waited for, up to LIMIT seconds. One that is still running then fails the test that
STARTED it, and its later tries are kept out of every other test's record (see `abandoned`).
"""
from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

LIMIT = float(os.environ.get("AUTOCLIP_TEST_WORKER_LIMIT", "60"))
POOLS = ("heavy", "research")
THREADS = ("post-lane",)

LATE: list[str] = []  # tries made by abandoned workers: "starting test: what was tried"
_monotonic = time.monotonic  # tests fake the clock; the limit is in real seconds
_local = threading.local()
_lock = threading.Lock()
_running: list[tuple[str, str, object]] = []  # (starting test, worker name, "is it done?")
_current: list[str] = []


def _install() -> None:
    if getattr(ThreadPoolExecutor, "_workerguard", False):
        return
    submit, start = ThreadPoolExecutor.submit, threading.Thread.start

    def _submit(pool, fn, /, *args, **kwargs):
        prefix = getattr(pool, "_thread_name_prefix", "")
        inherited = getattr(_local, "owner", None)  # a job started by a job belongs to the same test
        owner = inherited or (_current[-1] if _current and prefix.startswith(POOLS) else None)
        if owner is None:
            return submit(pool, fn, *args, **kwargs)

        def _owned(*a, **k):
            before = getattr(_local, "owner", None)
            _local.owner = owner
            try:
                return fn(*a, **k)
            finally:
                _local.owner = before

        future = submit(pool, _owned, *args, **kwargs)
        with _lock:
            _running.append((owner, prefix or "pool", future.done))
        return future

    def _start(thread):
        owner = getattr(_local, "owner", None) or (_current[-1] if _current and thread.name in THREADS else None)
        if owner is None or thread.name not in THREADS:
            return start(thread)
        run = thread.run

        def _owned():
            _local.owner = owner
            run()

        thread.run = _owned
        start(thread)
        with _lock:
            _running.append((owner, thread.name, lambda: not thread.is_alive()))

    ThreadPoolExecutor.submit = _submit
    threading.Thread.start = _start
    ThreadPoolExecutor._workerguard = True


def abandoned(what: str) -> bool:
    """True when this thread is a worker of an earlier test, noting `what` against that test."""
    owner = getattr(_local, "owner", None)
    if owner is None or (_current and owner == _current[-1]):
        return False
    LATE.append(f"{owner}: {what}")
    return True


def drain(owner: str) -> list[str]:
    """Wait for the workers `owner` started; the names of those still running after LIMIT (then dropped)."""
    end = _monotonic() + LIMIT
    pause = threading.Event()
    while True:
        with _lock:
            _running[:] = [r for r in _running if not r[2]()]
            left = [r for r in _running if r[0] == owner]
        if not left or _monotonic() >= end:
            break
        pause.wait(0.005)
    with _lock:
        _running[:] = [r for r in _running if r[0] != owner]
    return sorted(name for _, name, _ in left)


def _after_phase(item, phase: str):
    try:
        result = yield
    except BaseException:
        drain(item.nodeid)  # the phase already failed: wait, and keep its own failure
        raise
    left = drain(item.nodeid)
    if left:
        pytest.fail(
            f"worker left behind: {item.nodeid} started a loop worker ({', '.join(left)}) that was still running "
            f"{LIMIT:g} s after its {phase} ended. Let it finish or stop it inside this test.",
            pytrace=False,
        )
    return result


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    _install()
    _current.append(item.nodeid)
    try:
        return (yield)
    finally:
        _current.pop()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item):
    return (yield from _after_phase(item, "setup"))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    return (yield from _after_phase(item, "body"))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    return (yield from _after_phase(item, "teardown"))


def pytest_terminal_summary(terminalreporter):
    for line in LATE:
        terminalreporter.write_line(f"late try by a worker left behind: {line}")
