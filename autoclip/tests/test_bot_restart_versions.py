"""Independent tests for bot restart version recording (BR1) and immediate exit failures (BR6).

Derived strictly from docs/INVARIANTS.md (BR1 to BR7), the two behavioural statements
for supervisor/worker code_version recording and immediate-exit start/restart failures,
and the public contract in test_bot_restart_edges.py / abkit.py.
Uses real temporary homes and real OS processes throughout.
"""
from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable

import pytest
from hypothesis import HealthCheck, Phase, given, seed, settings, strategies as st

from abkit import EM_DASH, REAL_OS_KILL, REAL_POPEN, SRC_DIR, STANDIN_LOOP_DIR, spawn_standin_loop
from autoclip import appbridge, config

OLD = "0" * 64
NEWER = "f" * 64
_MISSING = object()


def _current_version() -> str:
    return appbridge.bot_code_version()


def _cfg(home: Path) -> config.Config:
    home.mkdir(parents=True, exist_ok=True)
    (home / "accounts.yaml").write_text("accounts: []\n", encoding="utf-8")
    return config.load(home)


def _ps() -> list[tuple[int, str]]:
    p = REAL_POPEN(["/bin/ps", "-axo", "pid=,command="], stdout=subprocess.PIPE, text=True)
    out, _ = p.communicate(timeout=10)
    rows: list[tuple[int, str]] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            with contextlib.suppress(ValueError):
                rows.append((int(parts[0]), parts[1]))
    return rows


def _only(*procs: subprocess.Popen[Any]) -> Callable[[], list[tuple[int, str]]]:
    def scan() -> list[tuple[int, str]]:
        for proc in procs:
            proc.poll()
        ids = {proc.pid for proc in procs}
        return [row for row in _ps() if row[0] in ids]

    return scan


def _write_supervisor_record(
    home: Path,
    pid: int,
    cmd: list[str],
    code_version: Any = _MISSING,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "pid": pid,
        "home": str(home.resolve()),
        "started_at": "2026-12-29T12:00:00+00:00",
        "cmd": list(cmd),
    }
    if code_version is not _MISSING:
        rec["code_version"] = code_version
    (home / "bot.pid").write_text(json.dumps(rec), encoding="utf-8")
    return rec


def _assert_plain_error(msg: Any) -> None:
    assert isinstance(msg, str) and msg.strip(), f"expected non-empty plain error message, got {msg!r}"
    assert EM_DASH not in msg, f"error message must not contain an em dash: {msg!r}"
    assert "Traceback" not in msg, f"error message must be plain text, not a traceback: {msg!r}"


# ===========================================================================
# Real supervisor + real child worker harness for BR1 (os.getppid is real)
# ===========================================================================

_SUPERVISOR_MAIN = """
import json
import os
import subprocess
import sys

WORKER_SCRIPT = '''
import json, os, sys
from pathlib import Path
from autoclip import appbridge, config

spec = json.loads(sys.argv[1])
cfg = config.load(Path(spec["home"]))
if spec["mode"] == "default":
    ret = appbridge.record_loop_code_version(cfg)
else:
    ret = appbridge.record_loop_code_version(cfg, code_version=spec["code_version"])
print(json.dumps({
    "worker_pid": os.getpid(),
    "worker_ppid": os.getppid(),
    "ret": ret,
}), flush=True)
'''

print(json.dumps({"ready": True, "pid": os.getpid()}), flush=True)
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    req = json.loads(line)
    if req.get("quit"):
        break
    env = dict(os.environ)
    env["PYTHONPATH"] = req["src"]
    env["AUTOCLIP_HOME"] = req["home"]
    env["AUTOCLIP_NO_SYNC"] = "1"
    env.pop("PYTEST_CURRENT_TEST", None)
    child = subprocess.Popen(
        [sys.executable, "-c", WORKER_SCRIPT, json.dumps(req)],
        cwd=req["home"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out, err = child.communicate(timeout=20)
    payload = {"rc": child.returncode, "stdout": out, "stderr": err}
    if child.returncode == 0 and out.strip():
        payload.update(json.loads(out.strip().splitlines()[-1]))
    print(json.dumps(payload), flush=True)
"""


class _RealSupervisor:
    """Real parent process whose argv is `[python, -m, autoclip, loop, --home, <home>]`.

    Spawns real worker child processes on demand so `os.getppid()` inside the worker
    genuinely equals the supervisor's PID.
    """

    def __init__(self, home: Path, scratch: Path) -> None:
        self.home = home
        self.scratch = scratch
        self.proc: subprocess.Popen[str] | None = None
        self.cmd: list[str] = [
            sys.executable,
            "-m",
            "autoclip",
            "loop",
            "--home",
            str(home.resolve()),
            "--supervisor-tag",
            "keep-cmd",
        ]

    def __enter__(self) -> "_RealSupervisor":
        pkg = self.scratch / "sup_pkg" / "autoclip"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "__main__.py").write_text(_SUPERVISOR_MAIN, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["PYTHONPATH"] = str(pkg.parent)
        env["AUTOCLIP_NO_SYNC"] = "1"
        kwargs: dict[str, Any] = dict(
            cwd=str(pkg.parent),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if os.name != "nt":
            kwargs["start_new_session"] = True
        self.proc = REAL_POPEN(
            [sys.executable, "-m", "autoclip", "loop", "--home", str(self.home.resolve())],
            **kwargs,
        )
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline().strip()
        if not line:
            err = self.proc.stderr.read() if self.proc.stderr else ""
            raise AssertionError(f"supervisor failed to start: {err!r}")
        info = json.loads(line)
        assert info.get("ready") is True and info.get("pid") == self.proc.pid
        return self

    @property
    def pid(self) -> int:
        assert self.proc is not None
        return self.proc.pid

    def poll(self) -> int | None:
        assert self.proc is not None
        return self.proc.poll()

    def procs(self) -> list[tuple[int, str]]:
        assert self.proc is not None
        return _only(self.proc)()

    def run_worker(self, *, mode: str = "explicit", code_version: Any = None) -> dict[str, Any]:
        assert self.proc is not None and self.proc.stdin is not None and self.proc.stdout is not None
        req = {
            "home": str(self.home.resolve()),
            "src": str(SRC_DIR),
            "mode": mode,
            "code_version": code_version,
        }
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()
        reply_line = self.proc.stdout.readline().strip()
        if not reply_line:
            err = self.proc.stderr.read() if self.proc.stderr else ""
            raise AssertionError(f"supervisor closed before worker reply: {err!r}")
        reply = json.loads(reply_line)
        assert reply["rc"] == 0, f"worker exited with {reply['rc']}: {reply.get('stderr', '')}"
        assert reply["worker_ppid"] == self.pid, f"expected real parent pid {self.pid}, got {reply['worker_ppid']}"
        assert reply["worker_pid"] != self.pid, "worker must be a distinct child process"
        return reply

    def __exit__(self, *_exc: Any) -> None:
        proc = self.proc
        if proc is None:
            return
        with contextlib.suppress(OSError):
            if proc.stdin is not None:
                proc.stdin.write(json.dumps({"quit": True}) + "\n")
                proc.stdin.flush()
                proc.stdin.close()
        if proc.poll() is None:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    if os.name != "nt":
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=3)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


# ===========================================================================
# Real-process spawners for BR6 (already-ended processes & healthy recovery)
# ===========================================================================

_EXIT_MODES = ["exit_0", "exit_1", "exit_2", "sigterm", "sigkill"]


def _spawn_ended_real_process(mode: str) -> subprocess.Popen[str]:
    if mode == "exit_0":
        code = "import sys; sys.exit(0)"
        expected_rc = 0
    elif mode == "exit_1":
        code = "import sys; sys.exit(1)"
        expected_rc = 1
    elif mode == "exit_2":
        code = "import sys; sys.exit(2)"
        expected_rc = 2
    elif mode == "sigterm":
        if os.name == "nt":
            pytest.skip("POSIX signal exit codes only")
        code = "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
        expected_rc = -int(signal.SIGTERM)
    elif mode == "sigkill":
        if os.name == "nt":
            pytest.skip("POSIX signal exit codes only")
        code = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"
        expected_rc = -int(signal.SIGKILL)
    else:
        raise ValueError(f"unknown exit mode: {mode!r}")

    proc = REAL_POPEN(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    proc.wait(timeout=10)
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()
    assert proc.poll() == expected_rc, f"expected real process rc={expected_rc}, got {proc.poll()!r}"
    return proc


def _spawn_healthy_standin(home: Path) -> subprocess.Popen[str]:
    resolved = str(home.resolve())
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(STANDIN_LOOP_DIR)
    env["AUTOCLIP_STANDIN_WAIT_STDIN"] = "1"
    child = REAL_POPEN(
        [sys.executable, "-m", "autoclip", "loop", "--home", resolved],
        cwd=str(STANDIN_LOOP_DIR),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert child.stdout is not None
    ready = child.stdout.readline().strip()
    if ready != "READY":
        err = child.stderr.read() if child.stderr else ""
        child.kill()
        child.wait(timeout=3)
        raise AssertionError(f"healthy stand-in failed to start: ready={ready!r} err={err!r}")
    threading.Thread(target=child.wait, daemon=True).start()
    return child


def _cleanup_procs(procs: list[subprocess.Popen[Any]]) -> None:
    for proc in procs:
        with contextlib.suppress(OSError):
            if proc.stdin is not None:
                proc.stdin.close()
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                REAL_OS_KILL(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    REAL_OS_KILL(proc.pid, signal.SIGKILL)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=3)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


# ===========================================================================
# Statement A (BR1): supervisor + real worker child version recording
# ===========================================================================


@pytest.mark.parametrize(
    "prior_version",
    [
        OLD,
        NEWER,
        _MISSING,
        "",
        "   ",
        12345,
        None,
        ["v1"],
        {"v": 1},
        True,
    ],
    ids=[
        "older",
        "newer",
        "missing",
        "empty",
        "blank",
        "non_text_int",
        "non_text_null",
        "non_text_list",
        "non_text_dict",
        "non_text_bool",
    ],
)
def test_br1_worker_updates_supervisor_record_from_any_prior_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prior_version: Any,
) -> None:
    monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    home = tmp_path / "app home"
    cfg = _cfg(home)
    current = _current_version()

    with _RealSupervisor(home, tmp_path) as sup:
        _write_supervisor_record(home, sup.pid, sup.cmd, code_version=prior_version)
        sup.run_worker(mode="explicit", code_version=current)

        rec = json.loads((home / "bot.pid").read_text(encoding="utf-8"))
        assert rec["pid"] == sup.pid, f"BR1: recorded pid must stay supervisor pid {sup.pid}, got {rec!r}"
        assert rec["cmd"] == sup.cmd, f"BR1: recorded cmd must be kept, got {rec!r}"
        assert rec["code_version"] == current, f"BR1: recorded code_version was not updated: {rec!r}"

        assert appbridge.running_code_version(cfg, procs=sup.procs) == current
        st_bot = appbridge.verb_status(cfg, procs=sup.procs)["bot"]
        assert st_bot["running"] is True
        assert st_bot["running_code_version"] == current

        spawned: list[Any] = []
        res = appbridge.restart_bot_if_stale(
            cfg,
            procs=sup.procs,
            spawner=lambda *a, **k: spawned.append(a) or pytest.fail("must not spawn when up to date"),
            timeout_s=1.0,
        )
        assert res["action"] == "up_to_date", res
        assert spawned == []
        assert sup.poll() is None, "BR1/BR2: up-to-date supervisor must not be signalled"


def test_br1_worker_default_code_version_overwrites_older_supervisor_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    home = tmp_path / "default_ver_home"
    cfg = _cfg(home)
    current = _current_version()

    with _RealSupervisor(home, tmp_path) as sup:
        _write_supervisor_record(home, sup.pid, sup.cmd, code_version=OLD)
        sup.run_worker(mode="default")

        rec = json.loads((home / "bot.pid").read_text(encoding="utf-8"))
        assert rec["pid"] == sup.pid
        assert rec["cmd"] == sup.cmd
        assert rec["code_version"] == current
        assert appbridge.running_code_version(cfg, procs=sup.procs) == current

        res = appbridge.restart_bot_if_stale(
            cfg,
            procs=sup.procs,
            spawner=lambda *a, **k: pytest.fail("must not spawn when up to date"),
            timeout_s=1.0,
        )
        assert res["action"] == "up_to_date", res
        assert sup.poll() is None


def test_br1_worker_can_update_to_older_newer_and_current_versions_in_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    home = tmp_path / "sequence_home"
    cfg = _cfg(home)
    current = _current_version()

    with _RealSupervisor(home, tmp_path) as sup:
        _write_supervisor_record(home, sup.pid, sup.cmd, code_version="1" * 64)

        for target in (NEWER, OLD, "a" * 64, current):
            sup.run_worker(mode="explicit", code_version=target)
            rec = json.loads((home / "bot.pid").read_text(encoding="utf-8"))
            assert rec["pid"] == sup.pid
            assert rec["cmd"] == sup.cmd
            assert rec["code_version"] == target
            assert appbridge.running_code_version(cfg, procs=sup.procs) == target

        res = appbridge.restart_bot_if_stale(
            cfg,
            procs=sup.procs,
            spawner=lambda *a, **k: pytest.fail("must not spawn when version matches"),
            timeout_s=1.0,
        )
        assert res["action"] == "up_to_date", res
        assert sup.poll() is None


def test_br1_property_sequences_of_worker_versions_preserve_supervisor_and_match_running_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fixed-seed Hypothesis property over sequences of worker versions using a real supervisor and child workers."""
    monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    home = tmp_path / "prop_home"
    cfg = _cfg(home)
    current = _current_version()

    prior_st = st.sampled_from([_MISSING, "", OLD, NEWER, current, 7, None, ["x"], {"v": 1}])
    ver_st = st.one_of(
        st.just(current),
        st.text(alphabet="0123456789abcdef", min_size=12, max_size=64),
    )

    with _RealSupervisor(home, tmp_path) as sup:

        @seed(20261229)
        @settings(
            max_examples=10,
            deadline=None,
            database=None,
            suppress_health_check=list(HealthCheck),
            phases=(Phase.generate,),
        )
        @given(
            prior=prior_st,
            versions=st.lists(ver_st, min_size=1, max_size=4),
        )
        def _check(prior: Any, versions: list[str]) -> None:
            _write_supervisor_record(home, sup.pid, sup.cmd, code_version=prior)
            for ver in versions:
                sup.run_worker(mode="explicit", code_version=ver)
                rec = json.loads((home / "bot.pid").read_text(encoding="utf-8"))
                assert rec["pid"] == sup.pid
                assert rec["cmd"] == sup.cmd
                assert rec["code_version"] == ver
                assert appbridge.running_code_version(cfg, procs=sup.procs) == ver
                if ver == current:
                    res = appbridge.restart_bot_if_stale(
                        cfg,
                        procs=sup.procs,
                        spawner=lambda *a, **k: pytest.fail("must not spawn for current version"),
                        timeout_s=1.0,
                    )
                    assert res["action"] == "up_to_date", res
                    assert sup.poll() is None

            if versions[-1] != current:
                sup.run_worker(mode="explicit", code_version=current)
                assert appbridge.running_code_version(cfg, procs=sup.procs) == current
                res = appbridge.restart_bot_if_stale(
                    cfg,
                    procs=sup.procs,
                    spawner=lambda *a, **k: pytest.fail("must not spawn after worker records current version"),
                    timeout_s=1.0,
                )
                assert res["action"] == "up_to_date", res
                assert sup.poll() is None

        _check()


# ===========================================================================
# Statement B (BR6): already-ended started process fails start and restart
# ===========================================================================


@pytest.mark.parametrize("mode", _EXIT_MODES)
def test_br6_plain_start_fails_when_started_process_has_already_ended(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    home = tmp_path / f"plain_start_{mode}"
    cfg = _cfg(home)
    current = _current_version()
    tracked: list[subprocess.Popen[Any]] = []

    def dead_spawner(*_a: Any, **_k: Any) -> subprocess.Popen[str]:
        proc = _spawn_ended_real_process(mode)
        tracked.append(proc)
        return proc

    def live_spawner(*_a: Any, **_k: Any) -> subprocess.Popen[str]:
        proc = _spawn_healthy_standin(home)
        tracked.append(proc)
        return proc

    def procs() -> list[tuple[int, str]]:
        return _only(*tracked)()

    try:
        res = appbridge.verb_bot_start(cfg, procs=procs, spawner=dead_spawner, init_marketplaces=False)
        assert res["ok"] is False, f"BR6: start must fail for ended process ({mode}), got {res!r}"
        _assert_plain_error(res.get("error"))
        assert not (home / "bot.pid").exists(), (
            f"BR6: failed start ({mode}) must not leave a new bot.pid: {(home / 'bot.pid').read_text(errors='replace')}"
        )
        assert appbridge.running_code_version(cfg, procs=procs) is None
        assert appbridge.verb_status(cfg, procs=procs)["bot"]["running"] is False

        # A later start works and records the live process cleanly.
        res2 = appbridge.verb_bot_start(cfg, procs=procs, spawner=live_spawner, init_marketplaces=False)
        assert res2["ok"] is True, f"BR6: later start after {mode} failure did not work: {res2!r}"
        live = tracked[-1]
        assert live.poll() is None
        rec = json.loads((home / "bot.pid").read_text(encoding="utf-8"))
        assert rec["pid"] == live.pid
        assert rec["code_version"] == current
        assert appbridge.running_code_version(cfg, procs=procs) == current
        assert appbridge.verb_status(cfg, procs=procs)["bot"]["running"] is True
    finally:
        _cleanup_procs(tracked)


@pytest.mark.parametrize("mode", ["exit_0", "exit_1"])
def test_br6_plain_start_with_prior_dead_pid_file_does_not_claim_new_ended_bot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    home = tmp_path / f"stale_pid_{mode}"
    cfg = _cfg(home)
    current = _current_version()
    _write_supervisor_record(
        home,
        999_999,
        [sys.executable, "-m", "autoclip", "loop", "--home", str(home.resolve())],
        code_version=OLD,
    )
    tracked: list[subprocess.Popen[Any]] = []

    def dead_spawner(*_a: Any, **_k: Any) -> subprocess.Popen[str]:
        proc = _spawn_ended_real_process(mode)
        tracked.append(proc)
        return proc

    def live_spawner(*_a: Any, **_k: Any) -> subprocess.Popen[str]:
        proc = _spawn_healthy_standin(home)
        tracked.append(proc)
        return proc

    def procs() -> list[tuple[int, str]]:
        return _only(*tracked)()

    try:
        res = appbridge.verb_bot_start(cfg, procs=procs, spawner=dead_spawner, init_marketplaces=False)
        assert res["ok"] is False, f"BR6: start must fail for ended process ({mode}), got {res!r}"
        _assert_plain_error(res.get("error"))
        dead_pid = tracked[0].pid
        if (home / "bot.pid").exists():
            rec = json.loads((home / "bot.pid").read_text(encoding="utf-8"))
            assert rec.get("pid") != dead_pid, f"BR6: bot.pid must not claim ended pid {dead_pid}: {rec!r}"
        assert appbridge.running_code_version(cfg, procs=procs) is None
        assert appbridge.verb_status(cfg, procs=procs)["bot"]["running"] is False

        res2 = appbridge.verb_bot_start(cfg, procs=procs, spawner=live_spawner, init_marketplaces=False)
        assert res2["ok"] is True, res2
        live = tracked[-1]
        rec = json.loads((home / "bot.pid").read_text(encoding="utf-8"))
        assert rec["pid"] == live.pid
        assert rec["code_version"] == current
        assert appbridge.running_code_version(cfg, procs=procs) == current
    finally:
        _cleanup_procs(tracked)


@pytest.mark.parametrize("mode", _EXIT_MODES)
def test_br6_restart_fails_when_started_process_has_already_ended(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    home = tmp_path / f"restart_{mode}"
    cfg = _cfg(home)
    current = _current_version()
    (home / "PAUSE").write_text("paused by owner\n", encoding="utf-8")
    tracked: list[subprocess.Popen[Any]] = []
    dead_spawns: list[subprocess.Popen[str]] = []

    def dead_spawner(*_a: Any, **_k: Any) -> subprocess.Popen[str]:
        proc = _spawn_ended_real_process(mode)
        dead_spawns.append(proc)
        tracked.append(proc)
        return proc

    def live_spawner(*_a: Any, **_k: Any) -> subprocess.Popen[str]:
        proc = _spawn_healthy_standin(home)
        tracked.append(proc)
        return proc

    try:
        with spawn_standin_loop(home) as old:
            threading.Thread(target=old.wait, daemon=True).start()
            tracked.append(old)
            _write_supervisor_record(
                home,
                old.pid,
                [sys.executable, "-m", "autoclip", "loop", "--home", str(home.resolve())],
                code_version=OLD,
            )

            def procs() -> list[tuple[int, str]]:
                return _only(*tracked)()

            res = appbridge.restart_bot_if_stale(cfg, procs=procs, spawner=dead_spawner, timeout_s=3.0)
            assert res["ok"] is False, f"BR6: restart must fail (ok=False) for {mode}, got {res!r}"
            assert res["action"] == "failed", f"BR6: restart action must be 'failed' for {mode}, got {res!r}"
            _assert_plain_error(res.get("error") or res.get("restart_error"))
            assert old.poll() is not None, "old stale bot should have been stopped"
            assert len(dead_spawns) == 1, f"BR6: restart must not retry failed start, got {len(dead_spawns)} starts"
            assert not (home / "bot.pid").exists(), (
                f"BR6: failed restart ({mode}) must not leave a bot.pid claiming a running bot"
            )
            assert appbridge.running_code_version(cfg, procs=procs) is None
            assert appbridge.verb_status(cfg, procs=procs)["bot"]["running"] is False
            assert (home / "PAUSE").read_text(encoding="utf-8") == "paused by owner\n"

            # A second restart attempt sees a stopped bot and does not start one.
            res_again = appbridge.restart_bot_if_stale(
                cfg,
                procs=procs,
                spawner=lambda *a, **k: pytest.fail("stopped bot must not be started by restart"),
                timeout_s=1.0,
            )
            assert res_again["action"] == "not_running", res_again

            # A later manual start works cleanly.
            res_start = appbridge.verb_bot_start(cfg, procs=procs, spawner=live_spawner, init_marketplaces=False)
            assert res_start["ok"] is True, f"BR6: later start after restart failure ({mode}) failed: {res_start!r}"
            live = tracked[-1]
            assert live.poll() is None
            rec = json.loads((home / "bot.pid").read_text(encoding="utf-8"))
            assert rec["pid"] == live.pid
            assert rec["code_version"] == current
            assert appbridge.running_code_version(cfg, procs=procs) == current
            assert appbridge.verb_status(cfg, procs=procs)["bot"]["running"] is True
    finally:
        _cleanup_procs(tracked)
