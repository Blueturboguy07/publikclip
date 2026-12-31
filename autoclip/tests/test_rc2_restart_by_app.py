"""RC2 (restart by the app): `app bot-start` with AUTOCLIP_RESTART=1 restarts a bot that runs older code and never
answers something the app can only show as "Unknown bot error."; without the variable it starts a stopped bot and
leaves a running one alone.

Written from the rule text and the public contract. The command line entry point runs in its own process, finds real
processes and stops them for real. Only the loop it starts is swapped for the harmless stand-in (same command words),
so nothing is scouted or posted.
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

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import appbridge, config, db
from abkit import (REAL_OS_KILL, REAL_POPEN, STANDIN_LOOP_DIR, bot_pid_record, child_env, parse_single_json_line,
                   spawn_standin_loop)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="stops real stand-in processes with POSIX signals")

# Runs `python -m autoclip app ...` with the started loop replaced by the stand-in; FAULT breaks one thing.
WRAPPER = r"""
import os, runpy, subprocess, sys
real = subprocess.Popen
standin, record, fault = os.environ["T_STANDIN"], os.environ["T_RECORD"], os.environ.get("T_FAULT", "")
class Popen(real):
    def __init__(self, args, *a, **k):
        words = [str(w) for w in args] if isinstance(args, (list, tuple)) else []
        if "autoclip" in words and "loop" in words:
            if fault == "start fails":
                raise OSError("cannot start")
            env = dict(k.get("env") or os.environ)
            env["PYTHONPATH"] = standin
            env.pop("AUTOCLIP_STANDIN_WAIT_STDIN", None)
            k["env"], k["cwd"] = env, standin
            super().__init__(args, *a, **k)
            with open(record, "a") as f:
                f.write(f"{self.pid}\n")
            return
        super().__init__(args, *a, **k)
subprocess.Popen = Popen
if fault == "stop fails":
    real_kill = os.kill
    def kill(pid, sig):
        if sig:
            raise PermissionError("not permitted")
        return real_kill(pid, sig)
    os.kill = kill
    def killpg(pgid, sig):
        raise PermissionError("not permitted")
    os.killpg = killpg
sys.argv = ["autoclip", "app", "bot-start"]
runpy.run_module("autoclip", run_name="__main__")
"""


def alive(pid: int) -> bool:
    try:
        REAL_OS_KILL(pid, 0)
    except ProcessLookupError:
        return False
    p = REAL_POPEN(["/bin/ps", "-o", "state=", "-p", str(pid)], stdout=subprocess.PIPE, text=True)
    state = p.communicate(timeout=10)[0].strip()
    return bool(state) and not state.startswith("Z")


class World:
    def __init__(self, root: Path):
        self.home = root / "home"
        self.home.mkdir(parents=True)
        (self.home / "accounts.yaml").write_text("accounts: []\n", encoding="utf-8")
        self.cfg = config.load(self.home)
        db.connect(self.cfg).close()
        self.record = root / "started.txt"
        self.current = appbridge.bot_code_version()

    def started(self) -> list[int]:
        return [int(x) for x in self.record.read_text().split()] if self.record.exists() else []

    @contextlib.contextmanager
    def running(self, code: str | None):
        """A bot of this folder already runs; `code` is the version it recorded (None: an old bot, none)."""
        with spawn_standin_loop(self.home) as child:
            reaper = threading.Thread(target=child.wait, daemon=True)
            reaper.start()
            rec = json.loads(bot_pid_record(child.pid, self.home.resolve()))
            rec.pop("code_version", None)
            if code is not None:
                rec["code_version"] = code
            (self.home / "bot.pid").write_text(json.dumps(rec), encoding="utf-8")
            try:
                yield child
            finally:
                if child.poll() is None:
                    with contextlib.suppress(OSError):
                        REAL_OS_KILL(child.pid, signal.SIGTERM)
                reaper.join(timeout=10)

    def bot_start(self, restart: str | None, fault: str = "") -> dict:
        env = child_env(self.home, {"T_STANDIN": str(STANDIN_LOOP_DIR), "T_RECORD": str(self.record),
                                    "T_FAULT": fault})
        env.pop("AUTOCLIP_RESTART", None)
        if restart is not None:
            env["AUTOCLIP_RESTART"] = restart
        p = REAL_POPEN([sys.executable, "-c", WRAPPER], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True)
        out, err = p.communicate(timeout=90)
        assert p.returncode == 0, (p.returncode, out, err)
        return parse_single_json_line(out)  # ok is true or false, and false always says why

    def cleanup(self) -> None:
        for pid in self.started():  # only processes this world started
            if alive(pid):
                with contextlib.suppress(OSError):
                    REAL_OS_KILL(pid, signal.SIGKILL)


@pytest.fixture
def guards():
    """These tests start real stand-in processes; the program's process runs outside this one."""
    return None


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.cleanup()


OLDER = ["0" * 64, None]


@pytest.mark.parametrize("code", OLDER, ids=["another version", "no version recorded"])
def test_RC2_restart_replaces_a_bot_running_older_code(world, code):
    with world.running(code) as old:
        answer = world.bot_start("1")
        assert answer["ok"] is True, answer
        assert not alive(old.pid), "the old bot still runs"
        new = world.started()
        assert len(new) == 1 and alive(new[0]), new
        assert json.loads((world.home / "bot.pid").read_text())["code_version"] == world.current


def test_RC2_restart_leaves_a_bot_on_the_same_code(world):
    with world.running(world.current) as old:
        answer = world.bot_start("1")
        assert answer["ok"] is True, answer
        assert alive(old.pid) and world.started() == []


@pytest.mark.parametrize("restart", [None, "0", ""], ids=["unset", "0", "empty"])
def test_RC2_without_the_variable_a_stopped_bot_is_started(world, restart):
    answer = world.bot_start(restart)
    assert answer["ok"] is True, answer
    new = world.started()
    assert len(new) == 1 and alive(new[0]), new


@pytest.mark.parametrize("code", [*OLDER, "current"], ids=["another version", "no version recorded", "same code"])
@pytest.mark.parametrize("restart", [None, "0"], ids=["unset", "0"])
def test_RC2_without_the_variable_a_running_bot_is_left_alone(world, restart, code):
    with world.running(world.current if code == "current" else code) as old:
        answer = world.bot_start(restart)
        assert answer["ok"] is True, answer
        assert alive(old.pid) and world.started() == []


@pytest.mark.parametrize("fault", ["start fails", "stop fails"])
def test_RC2_a_restart_that_cannot_happen_says_why(world, fault):
    with world.running("0" * 64) as old:
        answer = world.bot_start("1", fault)
        assert answer["ok"] is False, answer
        assert answer["error"] != "Unknown bot error."
        assert world.started() == []
        assert alive(old.pid) is (fault == "stop fails")


@seed(20261230)
@settings(max_examples=12, deadline=None, database=None, suppress_health_check=list(HealthCheck))
@given(restart=st.sampled_from(["1", "1", None, "0"]), bot=st.sampled_from(["stopped", "older", "none", "same"]),
       fault=st.sampled_from(["", "", "start fails", "stop fails"]))
def test_RC2_property_every_answer_is_readable_and_at_most_one_bot_runs(tmp_path_factory, restart, bot, fault):
    w = World(tmp_path_factory.mktemp("rc2"))
    code = {"older": "0" * 64, "none": None, "same": w.current, "stopped": ""}[bot]
    with (w.running(code) if bot != "stopped" else contextlib.nullcontext()) as old:
        try:
            answer = w.bot_start(restart, fault)  # parse_single_json_line holds "never an unreadable answer"
            assert answer.get("error") != "Unknown bot error."
            new = w.started()
            assert len(new) <= 1
            running = [p for p in ([old.pid] if old else []) + new if alive(p)]
            assert len(running) <= 1, running
            if old and (restart != "1" or bot == "same"):
                assert running == [old.pid] and not new
            if old and restart == "1" and bot != "same" and not fault:
                assert running == new and len(new) == 1 and answer["ok"] is True, answer
            if not old and restart != "1":
                assert (len(new), answer["ok"]) == ((0, False) if fault == "start fails" else (1, True)), answer
        finally:
            w.cleanup()
