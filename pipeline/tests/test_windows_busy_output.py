"""WE5: exercise the final on-disk replacement under a sharing violation."""

import errno
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from hypothesis import Phase, given, seed, settings, strategies as st
import pytest

from publikclip_pipeline.jobs.queue import whole_file


class RetryExceededBudget(BaseException):
    """Stop an unbounded retry loop without treating it as a job error."""


def _hold_output(patch, target, old_data, release_after):
    replace = os.replace
    attempts = []

    def sharing_violation(source, destination, *args, **kwargs):
        if Path(destination) != target:
            return replace(source, destination, *args, **kwargs)
        now = time.perf_counter()
        attempts.append(now)
        elapsed = now - attempts[0]
        if elapsed > 10.5 or len(attempts) > 1000:
            raise RetryExceededBudget("final replacement exceeded its retry budget")
        assert target.read_bytes() == old_data, "old output changed while it was held open"
        if release_after is not None and elapsed >= release_after:
            return replace(source, destination, *args, **kwargs)
        # On POSIX, PermissionError ignores the winerror constructor argument.
        error = PermissionError(errno.EACCES, "Sharing violation", source, 32, destination)
        error.winerror = 32
        raise error

    patch.setattr(os, "replace", sharing_violation)
    return attempts


@seed(28105)
@settings(max_examples=3, deadline=None, phases=(Phase.generate,))
@given(st.integers(min_value=80, max_value=200), st.binary(min_size=1, max_size=128))
def test_WE5_generated_replace_when_file_is_released(held_ms, payload):
    with TemporaryDirectory() as temp, pytest.MonkeyPatch.context() as patch:
        target = Path(temp) / "Clip to replace.mp4"
        old, new = b"old video", b"new video: " + payload
        target.write_bytes(old)
        attempts = _hold_output(patch, target, old, held_ms / 1000)

        with whole_file(target) as pending:
            pending.write_bytes(new)
            assert target.read_bytes() == old

        assert len(attempts) >= 2, "final replacement was never retried"
        assert target.read_bytes() == new
        assert list(target.parent.iterdir()) == [target]


def test_WE5_permanently_busy_output_names_file_and_cleans_up(tmp_path, monkeypatch):
    target = tmp_path / "Clip to close.mp4"
    old = b"existing video"
    target.write_bytes(old)
    attempts = _hold_output(monkeypatch, target, old, None)

    with pytest.raises(Exception) as failure:
        with whole_file(target) as pending:
            pending.write_bytes(b"replacement video")

    duration = time.perf_counter() - attempts[0]
    message = str(failure.value)
    assert target.name in message and "close" in message.replace(target.name, "").lower()
    assert len(attempts) >= 2, "final replacement was never retried"
    assert duration <= 10.25, f"failure took {duration:.2f} s after the first sharing violation"
    assert target.read_bytes() == old
    assert list(tmp_path.iterdir()) == [target]
