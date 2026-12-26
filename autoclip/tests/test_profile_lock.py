"""Per-profile-dir lock: one persistent Chrome context per user-data dir.

Written from the contract: profile_lock(home, profile_dir, timeout_s=...) serializes sessions on one resolved
path, never blocks different paths, raises ProfileBusy (a LockBusy) on timeout, and treats a live Chrome that
owns the profile like a held lock.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from autoclip.post import browser as B


def _hold(home: Path, pdir: Path, events: list, name: str, hold_s: float, started: threading.Event | None = None):
    with B.profile_lock(home, pdir, timeout_s=10):
        events.append(f"{name}:in")
        if started:
            started.set()
        time.sleep(hold_s)
        events.append(f"{name}:out")


def test_two_threads_same_path_are_serialized(tmp_path):
    pdir = tmp_path / "prof"
    pdir.mkdir()
    events: list[str] = []
    started = threading.Event()
    t1 = threading.Thread(target=_hold, args=(tmp_path, pdir, events, "a", 0.6, started))
    t2 = threading.Thread(target=_hold, args=(tmp_path, pdir / ".." / "prof", events, "b", 0.0))
    t1.start()
    assert started.wait(5)
    t2.start()
    t1.join(10)
    t2.join(10)
    assert events == ["a:in", "a:out", "b:in", "b:out"]


def test_different_paths_do_not_block(tmp_path):
    p1, p2 = tmp_path / "one", tmp_path / "two"
    p1.mkdir()
    p2.mkdir()
    with B.profile_lock(tmp_path, p1, timeout_s=1):
        t0 = time.monotonic()
        with B.profile_lock(tmp_path, p2, timeout_s=1):
            pass
        assert time.monotonic() - t0 < 0.5


def test_timeout_raises_profile_busy_which_is_a_lockbusy(tmp_path):
    pdir = tmp_path / "prof"
    pdir.mkdir()
    started = threading.Event()
    t = threading.Thread(target=_hold, args=(tmp_path, pdir, [], "a", 1.5, started))
    t.start()
    assert started.wait(5)
    t0 = time.monotonic()
    with pytest.raises(B.ProfileBusy) as ei:
        with B.profile_lock(tmp_path, pdir, timeout_s=0.3):
            pytest.fail("must not get the lock")
    assert isinstance(ei.value, B.LockBusy)
    assert time.monotonic() - t0 < 1.2
    t.join(10)
    with B.profile_lock(tmp_path, pdir, timeout_s=1):  # released after the holder finished
        pass


def test_released_after_body_raises(tmp_path):
    pdir = tmp_path / "prof"
    pdir.mkdir()
    with pytest.raises(RuntimeError):
        with B.profile_lock(tmp_path, pdir, timeout_s=1):
            raise RuntimeError("boom")
    with B.profile_lock(tmp_path, pdir, timeout_s=0.2):
        pass


def test_lock_file_lives_in_home_locks(tmp_path):
    pdir = tmp_path / "prof"
    pdir.mkdir()
    with B.profile_lock(tmp_path, pdir, timeout_s=1):
        files = list((tmp_path / "locks").glob("profile-*.lock"))
        assert len(files) == 1


@pytest.mark.skipif(os.name == "nt", reason="symlink SingletonLock is the posix layout")
def test_live_chrome_singleton_counts_as_held_and_logs_once(tmp_path, caplog):
    pdir = tmp_path / "prof"
    pdir.mkdir()
    os.symlink(f"myhost-{os.getpid()}", pdir / "SingletonLock")  # this test process is a live pid
    B._chrome_warned.clear()
    msgs: list[str] = []
    with caplog.at_level("WARNING", logger="autoclip.profile_lock"):
        with pytest.raises(B.ProfileBusy):
            with B.profile_lock(tmp_path, pdir, timeout_s=0.6, log=msgs.append):
                pytest.fail("must not launch over a running Chrome")
    assert len(msgs) == 1 and "profile in use by a running Chrome, close it" in msgs[0]
    assert sum("running Chrome" in r.message for r in caplog.records) == 1


@pytest.mark.skipif(os.name == "nt", reason="symlink SingletonLock is the posix layout")
def test_stale_singleton_with_dead_pid_is_not_held(tmp_path):
    pdir = tmp_path / "prof"
    pdir.mkdir()
    os.symlink("myhost-2147483000", pdir / "SingletonLock")
    assert B.chrome_holds_profile(pdir) is False
    with B.profile_lock(tmp_path, pdir, timeout_s=0.5):
        pass


def test_open_profile_takes_the_lock_around_the_launch(tmp_path, monkeypatch):
    """Two open_profile calls on one dir never overlap their launched contexts; a timeout is ProfileBusy."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    live: list[str] = []
    overlap: list[bool] = []

    @contextmanager
    def fake_launch(pdir, proxy, headless):
        overlap.append(bool(live))
        live.append("ctx")
        try:
            yield object(), object()
        finally:
            live.pop()

    monkeypatch.setattr(B, "_launch", fake_launch)
    cfg = SimpleNamespace(home=tmp_path, profile_lock_timeout_s=10)
    pdir = tmp_path / "prof"

    def session():
        with B.open_profile(pdir, cfg=cfg):
            time.sleep(0.3)

    ts = [threading.Thread(target=session) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(15)
    assert overlap == [False, False]

    cfg2 = SimpleNamespace(home=tmp_path, profile_lock_timeout_s=0.2)
    inside, release = threading.Event(), threading.Event()

    def holder():
        with B.open_profile(pdir, cfg=cfg):
            inside.set()
            release.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    assert inside.wait(10)
    try:
        with pytest.raises(B.ProfileBusy):
            with B.open_profile(pdir, cfg=cfg2):
                pytest.fail("must time out")
    finally:
        release.set()
        t.join(15)


def test_join_returns_paused_not_failure_when_profile_busy(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from autoclip.submit import contentrewards as CR

    @contextmanager
    def busy(*a, **k):
        raise B.ProfileBusy("held")
        yield

    monkeypatch.setattr(B, "browser_locks", lambda *a, **k: busy())
    cfg = SimpleNamespace(home=tmp_path, settings={}, profiles_dir=tmp_path / "profiles",
                          pause_file=tmp_path / "PAUSE", logs_dir=tmp_path / "logs")
    monkeypatch.setattr(CR, "_marketplace_stopped", lambda c: None)
    res = CR.join_campaign(cfg, "https://example.test/campaign/abc")
    assert res.status == "paused" and "profile busy" in res.detail
