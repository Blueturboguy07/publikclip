"""The loop lock is free for the next loop once it was released, whatever a helper started meanwhile still holds."""
from __future__ import annotations

import os

import pytest

from autoclip.loop import LoopLock


@pytest.mark.skipif(os.name == "nt", reason="a Windows helper does not get a copy of the lock file")
def test_a_released_lock_is_free_even_while_a_forked_helper_lives(tmp_path):
    path = tmp_path / "loop.lock"
    first = LoopLock(path)
    assert first.acquire()
    ready_r, ready_w = os.pipe()
    stop_r, stop_w = os.pipe()
    pid = os.fork()
    if pid == 0:  # the helper: holds copies of every open file until told to end
        os.close(stop_w)
        os.write(ready_w, b"x")
        os.read(stop_r, 1)
        os._exit(0)
    try:
        assert os.read(ready_r, 1) == b"x"
        assert not LoopLock(path).acquire(), "while the first loop runs a second one is refused"
        first.release()
        second = LoopLock(path)
        assert second.acquire(), "the first loop ended: its helper must not keep the next one out"
        second.release()
    finally:
        os.close(stop_w)
        os.waitpid(pid, 0)
        for fd in (ready_r, ready_w, stop_r):
            os.close(fd)
