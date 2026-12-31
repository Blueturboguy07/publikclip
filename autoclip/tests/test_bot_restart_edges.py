"""Edge tests for bot restart on app start (BR1 to BR7): halfway changes, failures, odd data.

Written from docs/INVARIANTS.md (BR1 to BR7) and the public contract used by
test_bot_restart_br.py. The status field bot.restart_error is added by the desktop app (Rust),
not by the Python bridge, so it is not checked here. Homes are temporary, sqlite is real. The process list, spawner,
clock and signals are faked through the public parameters unless a test says "real".
Real process tests only ever see processes that the test itself started.
"""
from __future__ import annotations

import contextlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, Phase, seed, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule, run_state_machine_as_test

from abkit import (
    REAL_OS_KILL,
    REAL_POPEN,
    SRC_DIR,
    FakeProc,
    hold_loop_lock,
    run_bridge,
    seed_profile_dir,
    snapshot_dir,
    spawn_standin_loop,
)
from autoclip import appbridge, config, db, loop

OLD = "0" * 64
FRESH = {"age_min": 2.0}


def V() -> str:
    return appbridge.bot_code_version()


def _cfg(home: Path, yaml: str = "accounts: []\n") -> config.Config:
    home.mkdir(parents=True, exist_ok=True)
    (home / "accounts.yaml").write_text(yaml, encoding="utf-8")
    return config.load(home)


def _cmd(home: Path) -> str:
    return f"{sys.executable} -m autoclip loop --home {home.resolve()}"


def _record(home: Path, pid: int, version: str | None) -> None:
    rec = {"pid": pid, "home": str(home.resolve()), "started_at": "2026-12-29T12:00:00+00:00",
           "cmd": _cmd(home).split()}
    if version is not None:
        rec["code_version"] = version
    (home / "bot.pid").write_text(json.dumps(rec), encoding="utf-8")


def _ago(minutes: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(minutes=minutes)


def _clip(conn: sqlite3.Connection, clip_id: str, status: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO campaigns(id, source, url, json, score, status, fetched_at) VALUES (?,?,?,?,?,?,?)",
        ("camp", "contentrewards", "https://example.invalid/c", "{}", 1.0, "active", _ago(60).isoformat()),
    )
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (clip_id, "camp", "a" * 64, f"/nonexistent/{clip_id}.mp4", "{}", 80.0, status, _ago(60).isoformat()),
    )


def _post(conn: sqlite3.Connection, clip_id: str, status: str, error: str | None, key: str = "") -> None:
    conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, error) VALUES (?,?,?,?,?,?)",
        (clip_id, "acct", "youtube", key or f"ik-{clip_id}-{status}", status, error),
    )


def _start_post(cfg: config.Config, clip_id: str = "c1", age_min: float = 2.0) -> None:
    conn = db.connect(cfg)
    try:
        _clip(conn, clip_id, "posting")
        _post(conn, clip_id, "pending", "in_progress", key=f"ik-{clip_id}-{time.monotonic_ns()}")
        db.kv_set(conn, f"posting_since:{clip_id}", _ago(age_min).isoformat())
        conn.commit()
    finally:
        conn.close()


def _end_posts(cfg: config.Config) -> None:
    conn = db.connect(cfg)
    try:
        conn.execute("DELETE FROM kv WHERE key LIKE 'posting_since:%'")
        conn.execute("UPDATE posts SET status='published', error=NULL WHERE status='pending'")
        conn.execute("UPDATE clips SET status='posted' WHERE status='posting'")
        conn.commit()
    finally:
        conn.close()


class _Halt(BaseException):
    """Stops a restart that waits far longer than the test allows."""


class World:
    """A fake process table for one home. Signals, starts and time are all observed here."""

    def __init__(self, home: Path, monkeypatch: pytest.MonkeyPatch, *, yaml: str = "accounts: []\n") -> None:
        self.home = home
        self.cfg = _cfg(home, yaml)
        self.procs: dict[int, str] = {}
        self.signals: list[tuple[int, int, bool]] = []  # pid, signal, a post was active then
        self.spawned: list[int] = []
        self.spawn_error: Exception | None = None
        self.spawn_dead = False
        self.stubborn = False
        self.posting = False
        self.fresh_post = False
        self.db_broken = False
        self.on_scan: Any = None
        self.scans = 0
        self.now = 1000.0
        self.sleeps = 0
        self.on_sleep: Any = None
        self._next = 80000
        monkeypatch.setattr(os, "kill", self._kill)
        if hasattr(os, "killpg"):
            monkeypatch.setattr(os, "killpg", self._killpg)

    # process table
    def bot(self, version: str | None = OLD, *, record: bool = True) -> int:
        self._next += 1
        pid = self._next
        self.procs[pid] = _cmd(self.home)
        if record:
            _record(self.home, pid, version)
        return pid

    def exit_all(self) -> None:
        self.procs.clear()

    def scan(self) -> list[tuple[int, str]]:
        self.scans += 1
        if self.on_scan is not None:
            self.on_scan(self.scans)
        return list(self.procs.items())

    def _kill(self, pid: int, sig: int) -> None:
        if pid not in self.procs:
            raise ProcessLookupError(pid)
        if sig == 0:
            return
        self.signals.append((pid, int(sig), self.posting))
        if not self.stubborn:
            del self.procs[pid]

    def _killpg(self, pgid: int, sig: int) -> None:
        raise ProcessLookupError(pgid)

    def spawn(self, *a: Any, **k: Any) -> FakeProc:
        self._next += 1
        pid = self._next
        self.spawned.append(pid)
        if self.spawn_error is not None:
            raise self.spawn_error
        proc = FakeProc(pid)
        if self.spawn_dead:
            proc.returncode = 1
        else:
            self.procs[pid] = _cmd(self.home)
        return proc

    # posting
    def post_start(self, age_min: float = 2.0) -> None:
        self.fix_db()
        self._next += 1
        _start_post(self.cfg, f"c{self._next}", age_min)
        if age_min < 45:
            self.fresh_post = self.posting = True

    def post_end(self) -> None:
        self.fix_db()
        _end_posts(self.cfg)
        self.fresh_post = self.posting = False

    def break_db(self) -> None:
        path = self.home / "state.db"
        if not path.exists():
            db.connect(self.cfg).close()
        path.chmod(0)
        self.db_broken = True
        self.posting = True  # unknown blocks a stop just like a post

    def fix_db(self) -> None:
        path = self.home / "state.db"
        if self.db_broken:
            path.chmod(0o644)
            self.db_broken = False
            self.posting = self.fresh_post

    # time and calls
    def sleep(self, dt: float) -> None:
        self.sleeps += 1
        self.now += max(float(dt), 0.0)
        if self.sleeps > 200:
            raise _Halt()
        if self.on_sleep is not None:
            self.on_sleep(self.sleeps)

    def clock(self) -> float:
        return self.now

    def restart(self, **kw: Any) -> dict[str, Any]:
        args: dict[str, Any] = dict(procs=self.scan, spawner=self.spawn, timeout_s=0.05, wait_posting=True,
                                    poll_s=1.0, max_wait_s=6.0, sleep=self.sleep, clock=self.clock)
        args.update(kw)
        return appbridge.restart_bot_if_stale(self.cfg, **args)

    def start(self) -> dict[str, Any]:
        return appbridge.verb_bot_start(self.cfg, procs=self.scan, spawner=self.spawn, init_marketplaces=False)

    def stop(self, **kw: Any) -> dict[str, Any]:
        return appbridge.verb_bot_stop(self.cfg, procs=self.scan, timeout_s=0.05, **kw)

    def status(self) -> dict[str, Any]:
        return appbridge.verb_status(self.cfg, procs=self.scan)["bot"]

    def running_version(self) -> str | None:
        return appbridge.running_code_version(self.cfg, procs=self.scan)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    return World(tmp_path / "home", monkeypatch)


# ===========================================================================
# BR1: the hash
# ===========================================================================


def _pkg(root: Path) -> Path:
    src = root / "src" / "autoclip"
    (src / "sub").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (src / "a.py").write_text("A = 1\n", encoding="utf-8")
    (src / "sub" / "b.py").write_text("B = 2\n", encoding="utf-8")
    return root


def test_br1_hash_ignores_the_names_of_install_folders(tmp_path: Path) -> None:
    base = appbridge.bot_code_version(_pkg(tmp_path / "plain"))
    for name in ("fixtures/app", "__pycache__/app", "Application Support/My App (1)", "src/autoclip/app"):
        assert appbridge.bot_code_version(_pkg(tmp_path / name)) == base, f"install path {name!r} changed the hash"


def test_br1_hash_covers_every_py_path_and_byte_and_nothing_else(tmp_path: Path) -> None:
    pkg = _pkg(tmp_path / "pkg")
    src = pkg / "src" / "autoclip"
    seen = [appbridge.bot_code_version(pkg)]

    def changed(label: str) -> None:
        v = appbridge.bot_code_version(pkg)
        assert v not in seen, f"hash did not change for: {label}"
        seen.append(v)

    (src / "my_fixtures.py").write_text("X = 1\n", encoding="utf-8")
    changed("a module whose name only contains 'fixtures'")
    (src / "testfixtures").mkdir()
    (src / "testfixtures" / "c.py").write_text("C = 1\n", encoding="utf-8")
    changed("a folder whose name only contains 'fixtures'")
    (src / "sub" / "b.py").rename(src / "sub" / "b2.py")
    changed("a rename")
    a, b = (src / "a.py").read_bytes(), (src / "sub" / "b2.py").read_bytes()
    (src / "a.py").write_bytes(b)
    (src / "sub" / "b2.py").write_bytes(a)
    changed("two files swapping contents")
    (src / "a.py").write_bytes(b.replace(b"\n", b"\r\n"))
    changed("line endings (bytes)")
    (src / "my_fixtures.py").unlink()
    changed("a removed module")

    # What the product hashes by default is the package folder itself (src/autoclip), so ask for that.
    last = appbridge.bot_code_version(src)
    (pkg / "tests").mkdir()
    included = []
    for extra in ("src/autoclip/data.json", "src/autoclip/notes.txt", "src/autoclip/.DS_Store",
                  "README.md", "tests/test_x.py", "setup.py"):
        (pkg / extra).write_text("x = 1\n", encoding="utf-8")
        if appbridge.bot_code_version(src) != last:
            included.append(extra)
        (pkg / extra).unlink()
    assert included == [], f"files outside the listed set changed the hash: {included}"


# ===========================================================================
# BR1: the record
# ===========================================================================


@pytest.mark.parametrize(
    "content",
    [None, b"", b"{", b"[]", b"123", b"null", b'"text"', b"\xff\xfe\x00garbage",
     b'{"pid": "abc"}', b'{"code_version": "x"}'],
    ids=["missing", "empty", "cut", "list", "number", "null", "string", "binary", "bad-pid", "no-pid"],
)
def test_br1_br2_missing_or_damaged_record_is_stale_and_repaired(world: World, content: bytes | None) -> None:
    old = world.bot(record=False)
    if content is not None:
        (world.home / "bot.pid").write_bytes(content)
    assert world.status()["running"] is True
    assert world.running_version() is None
    res = world.restart()
    assert res["action"] == "restarted", res
    assert [p for p, _, _ in world.signals] == [old]
    assert len(world.spawned) == 1
    assert world.running_version() == V()


@pytest.mark.parametrize("version", [5, None, "", ["x"], {"v": 1}], ids=["int", "null", "empty", "list", "dict"])
def test_br1_br2_odd_code_version_values_are_stale(world: World, version: Any) -> None:
    pid = world.bot(record=False)
    (world.home / "bot.pid").write_text(
        json.dumps({"pid": pid, "home": str(world.home.resolve()), "code_version": version}), encoding="utf-8")
    assert world.running_version() != V()
    assert world.restart()["action"] == "restarted"


def test_br1_current_version_recorded_for_a_dead_pid_does_not_vouch_for_the_live_bot(world: World) -> None:
    live = world.bot(record=False)
    _record(world.home, 4321, V())
    assert world.running_version() is None
    assert world.restart()["action"] == "restarted"
    assert [p for p, _, _ in world.signals] == [live]


def test_br1_start_on_a_running_old_bot_does_not_restamp_its_record(world: World) -> None:
    world.bot(OLD)
    before = (world.home / "bot.pid").read_bytes()
    world.start()
    assert world.spawned == []
    assert world.running_version() == OLD, "Start on a running bot claimed it runs the new code"
    assert (world.home / "bot.pid").read_bytes() == before


@pytest.mark.parametrize("how", ["refused_post", "refused_unknown", "stubborn"])
def test_br1_refused_or_failed_stop_leaves_the_record_of_the_live_bot(world: World, how: str) -> None:
    pid = world.bot(OLD)
    if how == "refused_post":
        world.post_start()
    elif how == "refused_unknown":
        world.break_db()
    else:
        world.stubborn = True
    res = world.stop(respect_posting=True)
    assert res["ok"] is False, res
    assert pid in world.procs
    assert world.running_version() == OLD
    # The next app start still sees a stale bot and can finish the job.
    world.stubborn = False
    world.fix_db()
    world.post_end()
    assert world.restart()["action"] == "restarted"


def test_br1_a_loop_that_cannot_take_the_lock_writes_no_record(world: World) -> None:
    world.bot(OLD)
    before = (world.home / "bot.pid").read_bytes()
    with hold_loop_lock(world.home / "loop.lock"):
        with contextlib.suppress(Exception, SystemExit):
            loop.run(world.cfg, once=False, max_ticks=1, sleep=lambda _s: None)
        assert (world.home / "bot.pid").exists(), "the second loop removed the first bot's record"
        assert (world.home / "bot.pid").read_bytes() == before


def test_br1_older_record_is_replaced_by_every_new_start(world: World) -> None:
    (world.home / "bot.pid").write_text(json.dumps({"pid": 999999, "code_version": OLD, "extra": 1}), encoding="utf-8")
    assert world.start()["ok"] is True
    rec = json.loads((world.home / "bot.pid").read_text(encoding="utf-8"))
    assert rec["pid"] == world.spawned[0]
    assert rec["code_version"] == V()


# --- real supervisor and worker ---------------------------------------------

_NO_NETWORK = """
import socket, sys
def _no(*a, **k):
    raise OSError("network is off in this test")
socket.socket.connect = _no
socket.socket.connect_ex = _no
socket.getaddrinfo = _no
socket.create_connection = _no
sys.modules["patchright"] = None
sys.modules["playwright"] = None
"""


def _ps() -> list[tuple[int, str]]:
    p = REAL_POPEN(["/bin/ps", "-axo", "pid=,command="], stdout=subprocess.PIPE, text=True)
    out, _ = p.communicate(timeout=10)
    rows = []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            rows.append((int(parts[0]), parts[1]))
    return rows


def _wait(pred: Any, seconds: float = 12.0) -> bool:
    end = time.monotonic() + seconds
    pause = threading.Event()
    while time.monotonic() < end:
        if pred():
            return True
        pause.wait(0.1)
    return False


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_br1_br2_real_loop_with_worker_records_this_code_and_is_up_to_date(tmp_path: Path) -> None:
    home = tmp_path / "real home"  # a space, like "Application Support"
    cfg = _cfg(home)
    (home / "PAUSE").write_text("paused\n", encoding="utf-8")
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(_NO_NETWORK, encoding="utf-8")
    env = dict(os.environ, HOME=str(tmp_path / "userhome"), AUTOCLIP_HOME=str(home), AUTOCLIP_NO_SYNC="1",
               PYTHONPATH=f"{SRC_DIR}{os.pathsep}{hook}")
    env.pop("PYTEST_CURRENT_TEST", None)
    log = open(tmp_path / "loop.out", "wb")
    top = REAL_POPEN([sys.executable, "-m", "autoclip", "loop", "--home", str(home)], env=env, stdout=log,
                     stderr=subprocess.STDOUT, start_new_session=True)
    threading.Thread(target=top.wait, daemon=True).start()

    def mine() -> list[tuple[int, str]]:
        return [(p, c) for p, c in _ps() if str(home) in c and "autoclip" in c]

    def locked() -> bool:
        import fcntl

        path = home / "loop.lock"
        if not path.exists():
            return False
        with open(path, "a+b") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False

    try:
        out = lambda: (tmp_path / "loop.out").read_text(errors="replace")[-1500:]
        assert _wait(lambda: locked() and (home / "bot.pid").exists()), f"real loop never started: {out()}"
        _, payload = run_bridge(home, "status", env_extra={"HOME": str(tmp_path / "userhome")})
        bot = payload["bot"]
        rec = (home / "bot.pid").read_text(encoding="utf-8")
        assert bot["running"] is True, (bot, rec, mine())
        assert bot["running_code_version"] == bot["code_version"], (bot, rec, mine())
        spawned: list[Any] = []
        res = appbridge.restart_bot_if_stale(
            cfg, procs=mine, spawner=lambda *a, **k: spawned.append(a) or FakeProc(1), timeout_s=3.0)
        assert res["action"] == "up_to_date", (res, rec, mine())
        assert spawned == []
        _, stopped = run_bridge(home, "bot-stop", env_extra={"HOME": str(tmp_path / "userhome")})
        assert stopped["ok"] is True, (stopped, mine())
        assert _wait(lambda: not mine(), 8), f"bot-stop left processes of this home alive: {mine()}"
        assert not locked(), "bot-stop left loop.lock held, so a restart could not work"
    finally:
        with contextlib.suppress(OSError):
            os.killpg(top.pid, signal.SIGKILL)  # only the group this test created
        top.wait(timeout=5)
        log.close()


# ===========================================================================
# BR2 and BR3: the world changes while the restart waits
# ===========================================================================


@pytest.mark.parametrize("at", [1, 3, 6])
@pytest.mark.parametrize("event", ["stops_itself", "restarted_new_code"])
def test_br3_bot_changes_while_waiting_cancels_even_at_the_last_poll(world: World, at: int, event: str) -> None:
    world.bot(OLD)
    world.post_start()

    def on_sleep(n: int) -> None:
        if n == at:
            world.exit_all()
            if event == "restarted_new_code":
                world.bot(V())
            world.post_end()

    world.on_sleep = on_sleep
    res = world.restart()
    assert world.signals == [], (res, world.signals)
    assert world.spawned == []
    assert res["action"] != "restarted"
    if event == "stops_itself":
        assert not world.procs


@pytest.mark.parametrize("event", ["stops_itself", "restarted_new_code"])
def test_br3_bot_changes_while_waiting_and_the_post_is_still_active(world: World, event: str) -> None:
    world.bot(OLD)
    world.post_start()

    def on_sleep(n: int) -> None:
        if n == 2:
            world.exit_all()
            if event == "restarted_new_code":
                world.bot(V())

    world.on_sleep = on_sleep
    res = world.restart()
    assert res["action"] != "wait_posting", "no longer stale, so the wait must cancel: " + repr(res)
    assert world.signals == [] and world.spawned == []
    assert world.sleeps <= 3


def test_br3_replaced_by_another_old_bot_while_waiting_stops_that_one_once(world: World) -> None:
    world.bot(OLD)
    world.post_start()
    new: list[int] = []

    def on_sleep(n: int) -> None:
        if n == 2:
            world.exit_all()
            new.append(world.bot("9" * 64))
        if n == 4:
            world.post_end()

    world.on_sleep = on_sleep
    assert world.restart()["action"] == "restarted"
    assert [(p, active) for p, _, active in world.signals] == [(new[0], False)]
    assert len(world.spawned) == 1
    assert world.running_version() == V()


@pytest.mark.parametrize("kind", ["next_post", "unknown", "back_to_back"])
def test_br3_posting_changes_at_each_poll_never_signals_while_active(world: World, kind: str) -> None:
    world.bot(OLD)
    world.post_start()

    def on_sleep(n: int) -> None:
        if n == 1:
            world.post_end()
            if kind == "next_post":
                world.post_start()
            elif kind == "unknown":
                world.break_db()
            else:
                world.post_start()
        if n == 3:
            if kind == "back_to_back":
                world.post_end()
                world.post_start()
            else:
                world.fix_db()
                world.post_end()
        if n == 5:
            world.post_end()

    world.on_sleep = on_sleep
    res = world.restart(max_wait_s=20.0)
    assert res["action"] == "restarted", res
    assert [active for _, _, active in world.signals] == [False]
    assert world.sleeps >= (5 if kind == "back_to_back" else 3)


def test_br3_default_arguments_send_no_signal_while_posting(world: World) -> None:
    world.bot(OLD)
    world.post_start()

    def on_sleep(n: int) -> None:
        if n >= 3:
            raise _Halt()

    world.on_sleep = on_sleep
    with contextlib.suppress(_Halt):
        appbridge.restart_bot_if_stale(world.cfg, procs=world.scan, spawner=world.spawn, timeout_s=0.05,
                                       sleep=world.sleep, clock=world.clock)
    assert world.signals == [] and world.spawned == []


def test_br3_long_post_is_waited_out_without_a_wait_limit(world: World) -> None:
    """A post may take many minutes. Without max_wait_s the restart still happens after it ends."""
    world.bot(OLD)
    world.post_start()
    world.on_sleep = lambda n: world.post_end() if world.now - 1000.0 >= 30 * 60 else None
    res = world.restart(max_wait_s=None, poll_s=60.0)
    assert res["action"] == "restarted", res
    assert [active for _, _, active in world.signals] == [False]


def _probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str, at: int) -> tuple[World, dict[str, Any], bool]:
    """Run one restart in which `event` happens at the `at`-th look at the process list."""
    world = World(tmp_path / f"{event}-{at}", monkeypatch)
    world.bot(OLD)
    fired: list[bool] = []
    newer: list[int] = []

    def on_scan(n: int) -> None:
        if n != at or world.signals or world.spawned:
            return
        fired.append(True)
        if event == "post_starts":
            world.post_start()
        elif event == "owner_stops":
            world.exit_all()
            (world.home / "bot.pid").unlink(missing_ok=True)
        elif event == "new_code_bot":
            world.exit_all()
            newer.append(world.bot(V()))

    world.on_scan = on_scan
    res = world.restart()
    world.newer = newer  # type: ignore[attr-defined]
    return world, res, bool(fired)


@pytest.mark.parametrize("event", ["post_starts", "owner_stops", "new_code_bot"])
def test_br2_br3_br4_change_between_any_two_looks_at_the_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    bad: list[str] = []
    for at in range(1, 12):
        world, res, fired = _probe(tmp_path, monkeypatch, event, at)
        if not fired:
            continue
        if event == "post_starts" and any(active for _, _, active in world.signals):
            bad.append(f"look {at}: signal sent while a post was active, result {res['action']}")
        if event == "owner_stops" and world.spawned:
            bad.append(f"look {at}: bot stopped by the owner was started again, result {res['action']}")
        if event == "new_code_bot" and any(p in world.newer for p, _, _ in world.signals):
            bad.append(f"look {at}: a bot already on the new code was stopped, result {res['action']}")
    assert not bad, "\n".join(bad)


# ===========================================================================
# BR3: odd post rows
# ===========================================================================


def _db_case(tmp_path: Path, rows: Any) -> config.Config:
    cfg = _cfg(tmp_path / "db")
    conn = db.connect(cfg)
    try:
        rows(conn)
        conn.commit()
    finally:
        conn.close()
    return cfg


def _since(conn: sqlite3.Connection, clip_id: str, value: str) -> None:
    db.kv_set(conn, f"posting_since:{clip_id}", value)


def _pending(conn: sqlite3.Connection, clip_id: str, clip_status: str = "posting",
             error: str | None = "in_progress") -> None:
    _clip(conn, clip_id, clip_status)
    _post(conn, clip_id, "pending", error)


def _zone(minutes_ago: float, hours: float) -> str:
    return _ago(minutes_ago).astimezone(timezone(timedelta(hours=hours))).isoformat()


ACTIVE_ROWS = {
    "just_inside_45": lambda c: _since(c, "a", _ago(45 - 0.1).isoformat()),
    "zulu": lambda c: _since(c, "a", _ago(5).strftime("%Y-%m-%dT%H:%M:%SZ")),
    "offset_west": lambda c: _since(c, "a", _zone(5, -8)),
    "offset_east": lambda c: _since(c, "a", _zone(44, 5.5)),
    "clock_ahead": lambda c: _since(c, "a", _ago(-3).isoformat()),
    "colon_in_clip_id": lambda c: _since(c, "a:b:c", _ago(3).isoformat()),
    "stuck_then_fresh": lambda c: (_since(c, "a", _ago(500).isoformat()), _since(c, "z", _ago(1).isoformat())),
    "fresh_then_stuck": lambda c: (_since(c, "a", _ago(1).isoformat()), _since(c, "z", _ago(500).isoformat())),
    "stuck_plus_other_untimed": lambda c: (_pending(c, "a"), _since(c, "a", _ago(90).isoformat()), _pending(c, "b")),
    "untimed_plus_done": lambda c: (_pending(c, "b"), _clip(c, "d", "posted"), _post(c, "d", "published", None)),
    "other_error_but_clip_posting": lambda c: _pending(c, "a", "posting", "timeout once"),
    "in_progress_orphan": lambda c: _post(c, "ghost", "pending", "in_progress"),
    "garbage_time_with_pending_post": lambda c: (_pending(c, "a"), _since(c, "a", "not a time")),
    "empty_time_with_pending_post": lambda c: (_pending(c, "a"), _since(c, "a", "")),
}

IDLE_ROWS = {
    "just_past_45": lambda c: _since(c, "a", _ago(45.02).isoformat()),
    "stuck_offset": lambda c: _since(c, "a", _zone(46, 9)),
    "stuck_west": lambda c: _since(c, "a", _zone(46, -11)),
    "stuck_with_start": lambda c: (_pending(c, "a"), _since(c, "a", _ago(60).isoformat())),
    "failed_in_progress_text": lambda c: (_clip(c, "a", "ready"), _post(c, "a", "failed", "in_progress")),
    "pending_waiting_clip_ready": lambda c: _pending(c, "a", "ready", None),
}


@pytest.mark.parametrize("name", list(ACTIVE_ROWS))
def test_br3_active_post_data_blocks_the_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    cfg = _db_case(tmp_path, ACTIVE_ROWS[name])
    assert appbridge.is_posting(cfg) is not False, name
    world = World(tmp_path / "db", monkeypatch)
    world.bot(OLD)
    assert world.stop(respect_posting=True)["code"] == "post_in_progress"
    assert world.restart(max_wait_s=2.0)["action"] == "wait_posting"
    assert world.signals == [] and world.spawned == []


@pytest.mark.parametrize("name", list(IDLE_ROWS))
def test_br3_stuck_or_idle_data_does_not_hold_the_restart(tmp_path: Path, name: str) -> None:
    cfg = _db_case(tmp_path, IDLE_ROWS[name])
    assert appbridge.is_posting(cfg) is False, name


@pytest.mark.parametrize("kind", ["cut_short", "directory", "locked"])
def test_br3_database_that_cannot_be_read_is_never_idle(world: World, kind: str) -> None:
    world.post_start()
    path = world.home / "state.db"
    holder: sqlite3.Connection | None = None
    for side in ("-wal", "-shm"):
        if kind != "locked":
            (world.home / f"state.db{side}").unlink(missing_ok=True)
    if kind == "cut_short":
        path.write_bytes(path.read_bytes()[:700])
    elif kind == "directory":
        path.unlink()
        path.mkdir()
    else:
        holder = sqlite3.connect(path, isolation_level=None)
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute("DELETE FROM posts WHERE 0")
    try:
        world.bot(OLD)
        assert appbridge.is_posting(world.cfg) is not False
        assert world.restart(max_wait_s=2.0)["action"] == "wait_posting"
        assert world.signals == [] and world.spawned == []
    finally:
        if holder is not None:
            holder.close()


# ===========================================================================
# BR4: everything the owner set stays
# ===========================================================================

_RUNTIME = ("bot.pid", "loop.lock", "state.db", "state.db-wal", "state.db-shm")


def _owner_files(home: Path) -> dict[str, bytes]:
    return {k: v for k, v in snapshot_dir(home).items()
            if k not in _RUNTIME and not k.endswith(".log") and not k.startswith("logs/")}


def _tables(home: Path) -> dict[str, list[tuple[Any, ...]]]:
    if not (home / "state.db").exists():
        return {}
    conn = sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True)
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {n: sorted(conn.execute(f'SELECT * FROM "{n}"').fetchall(), key=repr) for n in names}
    finally:
        conn.close()


@pytest.mark.parametrize("state", ["rich_paused", "rich_unpaused", "no_accounts_no_db", "empty_db", "empty_pause"])
def test_br4_whole_owner_folder_is_unchanged_over_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    world = World(tmp_path / "owner", monkeypatch, yaml="# mine\naccounts: []   # none yet\n")
    home = world.home
    if state.startswith("rich"):
        seed_profile_dir(home, "profiles/demo")
        (home / "settings.json").write_text('{ "llm" : "claude",  "extra": [1, 2] }', encoding="utf-8")
        (home / "settings.yaml").write_text("llm: claude # keep\n", encoding="utf-8")
        conn = db.connect(world.cfg)
        try:
            for key, val in (("custom", "keep"), ("llm", "claude"), ("posting_on", "0"), ("marketplaces", "[]")):
                db.kv_set(conn, key, val)
            _clip(conn, "done", "posted")
            _post(conn, "done", "published", None)
            _clip(conn, "wait", "ready")
            _post(conn, "wait", "pending", None)
            _clip(conn, "old", "posting")
            _post(conn, "old", "pending", "in_progress")
            _since(conn, "old", _ago(300).isoformat())  # stuck: does not hold the restart
            conn.commit()
        finally:
            conn.close()
    if state == "rich_paused":
        (home / "PAUSE").write_bytes(b"paused by owner \xf0\x9f\x9b\x91\r\n")
    if state == "empty_pause":
        (home / "PAUSE").write_bytes(b"")
    if state == "no_accounts_no_db":
        (home / "accounts.yaml").unlink()
    if state == "empty_db":
        db.connect(world.cfg).close()
    world.bot(OLD)
    files, tables = _owner_files(home), _tables(home)
    res = world.restart()
    assert res["action"] == "restarted", res
    now = _owner_files(home)
    assert {k: now.get(k) for k in files} == files, "something the owner had was changed or removed"
    added = {k: v for k, v in now.items() if k not in files and v != b"<DIR>"}
    assert added == {}, f"the restart wrote new files into the owner's folder: {sorted(added)}"
    after = _tables(home)
    if tables:
        assert after == tables
    else:
        assert not any(rows for name, rows in after.items() if name in ("kv", "clips", "posts", "campaigns")), after


# ===========================================================================
# BR5: homes that look alike (real processes)
# ===========================================================================


@contextlib.contextmanager
def _standin(home: Path):
    with spawn_standin_loop(home) as child:
        threading.Thread(target=child.wait, daemon=True).start()
        try:
            yield child
        finally:
            with contextlib.suppress(OSError):
                if child.poll() is None:
                    REAL_OS_KILL(child.pid, signal.SIGTERM)


def _only(*kids: Any) -> Any:
    def scan() -> list[tuple[int, str]]:
        for k in kids:
            k.poll()
        ids = {k.pid for k in kids}
        return [r for r in _ps() if r[0] in ids]

    return scan


@pytest.mark.parametrize("other", ["bot 2", "bot old/x", "bot2", "bot-x", "bot/nested", "parent"])
def test_br5_lookalike_home_is_never_signalled(tmp_path: Path, other: str) -> None:
    home = tmp_path / "p" / "bot"
    home2 = home.parent if other == "parent" else tmp_path / "p" / other
    cfg = _cfg(home)
    home2.mkdir(parents=True, exist_ok=True)
    (home2 / "mark").write_text("x", encoding="utf-8")
    _record(home, 4_000_000, OLD)
    with _standin(home2) as theirs:
        before = (home2 / "mark").read_bytes()
        res = appbridge.restart_bot_if_stale(cfg, procs=_only(theirs),
                                             spawner=lambda *a, **k: pytest.fail("started"), timeout_s=1.0)
        assert res["action"] != "restarted", res
        with contextlib.suppress(Exception):
            appbridge.verb_bot_stop(cfg, procs=_only(theirs), timeout_s=1.0)
        assert theirs.poll() is None, f"signalled the bot of {other!r}"
        assert (home2 / "mark").read_bytes() == before


@pytest.mark.parametrize("name", ["Application Support/PublikClip bot", "bot (1)"])
def test_br5_br2_own_home_with_spaces_is_found_and_restarted(tmp_path: Path, name: str) -> None:
    home = tmp_path / name
    cfg = _cfg(home)
    with _standin(home) as old:
        _record(home, old.pid, OLD)
        res = appbridge.restart_bot_if_stale(cfg, procs=_only(old), spawner=lambda *a, **k: FakeProc(4_000_001),
                                             timeout_s=3.0)
        assert res["action"] == "restarted", res
        assert old.poll() is not None


def test_br5_symlink_to_the_home_is_the_same_home_and_other_links_are_not(tmp_path: Path) -> None:
    home, home2 = tmp_path / "real", tmp_path / "other"
    _cfg(home)
    _cfg(home2)
    alias = tmp_path / "alias"
    alias.symlink_to(home, target_is_directory=True)
    cfg = config.load(alias)
    with _standin(home) as mine, _standin(home2) as theirs:
        _record(home, mine.pid, OLD)
        _record(home2, theirs.pid, OLD)
        before = snapshot_dir(home2)
        res = appbridge.restart_bot_if_stale(cfg, procs=_only(mine, theirs),
                                             spawner=lambda *a, **k: FakeProc(4_000_002), timeout_s=3.0)
        assert res["action"] == "restarted", res
        assert mine.poll() is not None
        assert theirs.poll() is None
        assert snapshot_dir(home2) == before


@pytest.mark.parametrize("command", [
    "/usr/bin/grep -r autoclip loop --home {h}",
    "/bin/zsh -c tail -f log # python -m autoclip loop --home {h}",
    "/usr/bin/vim notes-about-autoclip-loop --home {h}",
    "{py} -m autoclip app status --home {h}",
])
def test_br5_a_process_that_only_mentions_the_loop_is_not_signalled(world: World, command: str) -> None:
    world.procs[70001] = command.format(h=world.home.resolve(), py=sys.executable)
    _record(world.home, 70001, OLD)
    res = world.restart()
    assert world.signals == [], (command, res)
    assert world.spawned == []


# ===========================================================================
# BR6: a failure at each step
# ===========================================================================


START_FAILURES = [OSError("no"), FileNotFoundError("python is gone"), PermissionError("denied"), OSError()]
START_IDS = ["oserror", "missing", "denied", "empty_message"]


@pytest.mark.parametrize("failure", START_FAILURES, ids=START_IDS)
def test_br6_failed_start_leaves_no_false_record_and_start_works(world: World, failure: Exception) -> None:
    world.bot(OLD)
    (world.home / "PAUSE").write_text("p", encoding="utf-8")
    world.spawn_error = failure
    res = world.restart()
    assert res["action"] == "failed", res
    assert str(res.get("error") or "").strip() and chr(0x2014) not in res["error"]
    assert len(world.spawned) == 1 and len(world.signals) == 1
    assert world.running_version() is None
    assert world.status()["running"] is False
    assert (world.home / "PAUSE").read_text(encoding="utf-8") == "p"
    assert world.restart()["action"] == "not_running"
    assert len(world.spawned) == 1

    world.spawn_error = None
    assert world.start()["ok"] is True
    rec = json.loads((world.home / "bot.pid").read_text(encoding="utf-8"))
    assert rec["pid"] == world.spawned[-1] and rec["code_version"] == V()


def test_br6_a_new_bot_that_dies_at_once_is_not_reported_as_restarted(world: World) -> None:
    world.bot(OLD)
    world.spawn_dead = True
    res = world.restart()
    assert res["action"] == "failed", res
    world.spawn_dead = False
    assert world.start()["ok"] is True and world.running_version() == V()


@pytest.mark.parametrize("how", ["stubborn", "denied"])
def test_br6_failed_stop_leaves_the_old_bot_and_a_later_stop_and_start_work(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    pid = world.bot(OLD)
    if how == "stubborn":
        world.stubborn = True
    else:
        def deny(p: int, sig: int) -> None:
            if sig:
                raise PermissionError("no")

        monkeypatch.setattr(os, "kill", deny)
    res = world.restart()
    assert res["action"] == "failed" and str(res.get("error") or "").strip(), res
    assert world.spawned == []
    assert world.running_version() == OLD
    monkeypatch.setattr(os, "kill", world._kill)
    world.stubborn = False
    assert world.stop()["ok"] is True
    assert pid not in world.procs
    assert world.start()["ok"] is True and world.running_version() == V()


def test_br6_waiting_for_a_post_is_not_a_failure(world: World) -> None:
    world.bot(OLD)
    world.post_start()
    assert world.restart(max_wait_s=2.0)["action"] == "wait_posting"
    assert not world.status().get("restart_error")
    assert world.status()["posting"] is True
    assert world.spawned == []


# ===========================================================================
# Seeded state machines: random orders, every clause checked after every step
# ===========================================================================

EVENTS = ("none", "post_start", "post_end", "stuck_post", "db_break", "db_fix", "bot_exit", "outside_new",
          "outside_old")


def _apply(w: World, event: str) -> None:
    if event == "post_start":
        w.post_start()
    elif event == "post_end":
        w.post_end()
    elif event == "stuck_post" and not w.db_broken:
        w.post_start(age_min=200.0)
    elif event == "db_break":
        w.break_db()
    elif event == "db_fix":
        w.fix_db()
    elif event == "bot_exit":
        w.exit_all()
    elif event in ("outside_new", "outside_old"):
        w.exit_all()
        w.bot(V() if event == "outside_new" else OLD)


def _machine(root: Path, monkeypatch: pytest.MonkeyPatch, counter: list[int]) -> type[RuleBasedStateMachine]:
    class Machine(RuleBasedStateMachine):
        def __init__(self) -> None:
            super().__init__()
            counter[0] += 1
            self.w = World(root / f"m{counter[0]}", monkeypatch)
            (self.w.home / "PAUSE").write_text("owner", encoding="utf-8")
            self.version: dict[int, str | None] = {}

        def teardown(self) -> None:
            self.w.fix_db()

        @rule(event=st.sampled_from(EVENTS))
        def outside(self, event: str) -> None:
            _apply(self.w, event)

        @rule(stubborn=st.booleans(), fail=st.booleans())
        def faults(self, stubborn: bool, fail: bool) -> None:
            self.w.stubborn = stubborn
            self.w.spawn_error = OSError("injected") if fail else None

        @rule(during=st.lists(st.sampled_from(EVENTS), max_size=5))
        def app_start(self, during: list[str]) -> None:
            w = self.w
            script = list(during)
            w.on_sleep = lambda n: _apply(w, script.pop(0)) if script else None
            signals, spawned = len(w.signals), len(w.spawned)
            running = bool(w.procs)
            version = w.running_version()
            res = w.restart()
            new_signals = w.signals[signals:]
            new_spawns = w.spawned[spawned:]
            assert not any(active for _, _, active in new_signals), "BR3 signal during a post"
            assert len(new_spawns) <= 1, "BR2 more than one start"
            assert len({p for p, _, _ in new_signals}) <= 1, "BR2 more than one stop"
            assert not any(s == int(signal.SIGKILL) for _, s, a in new_signals if a), "BR3 forced kill"
            if not running or version == V():
                assert not new_signals and not new_spawns, ("BR2/BR4 acted on a bot that is not stale", res)
            if res["action"] == "restarted":
                assert len(new_spawns) == 1 and w.running_version() == V(), ("BR2 success claim", res)
            if res["action"] == "failed":
                assert str(res.get("error") or "").strip(), ("BR6 failure without a message", res)
            if not new_signals:
                assert not new_spawns, ("BR4 started a bot it had not stopped", res)
            if new_spawns and w.spawn_error is None:
                assert res["action"] == "restarted", res
            w.on_sleep = None

        @rule()
        def manual_start(self) -> None:
            was_running = bool(self.w.procs)
            before = self.w.running_version()
            with contextlib.suppress(OSError):
                res = self.w.start()
                if res["ok"]:
                    assert self.w.running_version() == (before if was_running else V()), "BR1 record after Start"

        @rule()
        def manual_stop(self) -> None:
            before = self.w.running_version()
            signals = len(self.w.signals)
            res = self.w.stop()
            assert not any(a and s == int(signal.SIGKILL) for _, s, a in self.w.signals[signals:]), "BR3 forced kill"
            if res["ok"]:
                assert not self.w.procs
            elif self.w.procs:
                assert self.w.running_version() == before, "BR1 record changed by a stop that did not happen"

        @invariant()
        def holds(self) -> None:
            w = self.w
            assert (w.home / "PAUSE").read_text(encoding="utf-8") == "owner", "BR4 pause changed"
            if not w.procs:
                assert w.running_version() is None, "BR1 version reported for no bot"
            payload = appbridge.verb_status(w.cfg, procs=w.scan)
            if w.db_broken and not payload["ok"]:
                return  # status may refuse as a whole while state.db cannot be read
            assert payload["bot"]["running"] is bool(w.procs)
            assert payload["bot"]["code_version"] == V()

    return Machine


@pytest.mark.parametrize("seed_value", [20261229, 7, 4242])
def test_br1_to_br6_state_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed_value: int) -> None:
    monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    machine = _machine(tmp_path, monkeypatch, [0])
    seed(seed_value)(machine)
    run_state_machine_as_test(
        machine,
        settings=settings(max_examples=25, stateful_step_count=12, deadline=None, database=None,
                          suppress_health_check=list(HealthCheck), phases=(Phase.generate,)),
    )

