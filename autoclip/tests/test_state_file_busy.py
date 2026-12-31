"""AB21: model Windows sharing violations at the filesystem boundary."""
from contextlib import ExitStack, contextmanager, nullcontext
import errno
import json
import os
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import appbridge, signin
from conftest import MIDDAY
from loopclock import FakeClock


class ModuleOverride:
    def __init__(self, original, **overrides):
        self.original = original
        self.__dict__.update(overrides)

    def __getattr__(self, name):
        return getattr(self.original, name)


def sharing_error(path):
    error = PermissionError(errno.EACCES, "The process cannot access the file because it is being used", path)
    error.winerror = 32  # ERROR_SHARING_VIOLATION
    return error


class HeldFile:
    def __init__(self, monkeypatch, path, hold_ms, windows=True):
        self.path = path
        self.release = hold_ms / 1000
        self.ticks = 0
        self.samples = [path.read_bytes()]
        replace = os.replace
        lock_accounts = appbridge._accounts_lock

        @contextmanager
        def lock_on_host(target):
            # The lock file itself uses the host locking API. Only the destination
            # file replacement is subject to the simulated Windows sharing rule.
            stack = ExitStack()
            try:
                with monkeypatch.context() as host:
                    host.setattr(appbridge, "os", os)
                    stack.enter_context(lock_accounts(target))
                yield
            finally:
                with monkeypatch.context() as host:
                    host.setattr(appbridge, "os", os)
                    stack.close()

        monkeypatch.setattr(appbridge, "_accounts_lock", lock_on_host)

        def guarded_replace(src, dst, *args, **kwargs):
            if Path(dst) == self.path and self.now < self.release:
                raise sharing_error(dst) if windows else PermissionError(errno.EACCES, "Permission denied", dst)
            return replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", guarded_replace)
        for module in (appbridge, signin):
            monkeypatch.setattr(module, "os", ModuleOverride(os, name="nt" if windows else "posix"))
            monkeypatch.setattr(module, "time", ModuleOverride(module.time, monotonic=lambda: self.now, sleep=self.sleep))

    @property
    def now(self):
        return self.ticks / 1_000_000

    def sleep(self, seconds):
        self.samples.append(self.path.read_bytes())
        self.ticks += round(seconds * 1_000_000)
        assert self.now <= 6, "AB21: retry ran beyond the deadline"


def check_write(make_env, monkeypatch, kind, hold_ms, payload, windows=True):
    env = make_env()
    if kind == "session":
        path = signin._session_file(env.home, "test-session")
        write = lambda value: signin._write_session(path, {"state": value})
    elif kind == "bot":
        FakeClock(MIDDAY).install(monkeypatch)
        path = env.home / appbridge.BOT_PID_FILE
        write = lambda value: appbridge._write_pid_record(env.cfg, 123, [value])
    else:
        path = env.home / "accounts.yaml"
        path.write_text("accounts:\n  - id: busy\n    platform: instagram\n    handle: seed\n", encoding="utf-8")
        write = lambda value: appbridge.yaml_update_account(path, "busy", {"handle": value})

    write(payload)
    new = path.read_bytes()
    write("previous-value")
    old = path.read_bytes()
    assert new != old and payload.encode() in new
    old_stat = path.stat()
    with monkeypatch.context() as patch:
        held = HeldFile(patch, path, hold_ms, windows)
        before_files = {entry.name for entry in path.parent.iterdir()}
        # A physical Windows reader would keep denying replacement after the simulated
        # release. The simulated polling readers still sample both sides of that release.
        reader_context = nullcontext() if os.name == "nt" else path.open("rb")
        with reader_context as reader:
            if windows and hold_ms < 5000:
                write(payload)
                assert held.release <= held.now <= 5, "AB21: wait for release within five seconds"
                assert path.read_bytes() == new, "AB21: replace with the whole new document"
                if reader is not None:
                    reader.seek(0)
                    assert reader.read() == old, "AB21: existing reader sees the whole old document"
            elif windows and hold_ms == 5000:
                # AB21 specifies strict less-than and longer holds. Either result at equality
                # must be atomic and use the same deadline.
                try:
                    write(payload)
                except PermissionError:
                    assert path.read_bytes() == old
                else:
                    assert path.read_bytes() == new
                assert held.now == 5
            else:
                with pytest.raises(PermissionError) as refused:
                    write(payload)
                assert refused.value.errno == errno.EACCES and Path(refused.value.filename) == path
                if windows:
                    assert refused.value.winerror == 32
                assert held.now == (5 if windows else 0), "AB21: retry only for five seconds on Windows"
                assert path.read_bytes() == old
                assert path.stat().st_mtime_ns == old_stat.st_mtime_ns, "AB21: refusal leaves original intact"
        assert all(sample in (old, new) for sample in held.samples), "AB21: readers never see mixed bytes"
        assert {entry.name for entry in path.parent.iterdir()} == before_files, "AB21: no orphan temporary file"


@pytest.mark.parametrize("kind", ["session", "accounts", "bot"])
@pytest.mark.parametrize("hold_ms", [0, 250, 4999, 5000, 5001])
def test_ab21_state_writes_at_deadline(make_env, monkeypatch, kind, hold_ms):
    check_write(make_env, monkeypatch, kind, hold_ms, "replacement")


@pytest.mark.parametrize("kind", ["session", "accounts", "bot"])
def test_ab21_posix_refusal_is_immediate(make_env, monkeypatch, kind):
    check_write(make_env, monkeypatch, kind, 400, "replacement", windows=False)


@seed(4121)
@settings(max_examples=18, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.sampled_from(["session", "accounts", "bot"]), st.integers(1, 6000), st.text("abc012", min_size=1, max_size=40))
def test_ab21_shared_file_release_property(make_env, monkeypatch, kind, hold_ms, payload):
    check_write(make_env, monkeypatch, kind, hold_ms, "new-" + payload)


def test_ab21_first_refused_session_read_is_retried(make_env, monkeypatch):
    env = make_env()
    session_id = "8f344bdb0b344fada6bd29af7a1c8edd"
    path = signin._session_file(env.home, session_id)
    stored = {"session_id": session_id, "status": "connected", "handle": "@reader"}
    signin._write_session(path, stored)
    before = path.stat().st_mtime_ns
    read = Path.read_text
    released = False

    def guarded_read(target, *args, **kwargs):
        nonlocal released
        if target == path and not released:
            released = True
            raise sharing_error(path)
        return read(target, *args, **kwargs)

    monkeypatch.setattr(signin, "os", ModuleOverride(os, name="nt"))
    monkeypatch.setattr(appbridge, "os", ModuleOverride(os, name="nt"))
    monkeypatch.setattr(Path, "read_text", guarded_read)
    status = signin.verb_account_signin_status(env.cfg, session_id=session_id)
    assert released, "AB21: a reader encountered the simulated sharing violation"
    assert status["ok"] is True and status["status"] == "connected", (
        f"AB21: recover the session on its first refused read, got {status}"
    )
    assert json.loads(path.read_bytes()) == stored and path.stat().st_mtime_ns == before
