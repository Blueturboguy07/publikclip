"""Rules HG1, HG2 and HG3 (docs/INVARIANTS.md): a stuck step never stops the bot.

Real child processes throughout. No signal is sent by a test: every helper process ends by itself when the
test's `stop` file appears, or at its own deadline. A process is "alive" while its heartbeat file grows.
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from hypothesis import HealthCheck, assume, given, seed, settings
from hypothesis import strategies as st

import autoclip
from autoclip import boundrun, captioncheck, fleet, janitor, loop, selfupdate, thumbnails
from autoclip import clip as clipmod
from loopclock import active_clock
from loopkit import loop_accounts, neutralize_stages, pick_campaign, utcnow

# Taken at import, before the suite's per-test guard blocks subprocesses.
_REAL = {n: getattr(subprocess, n) for n in ("Popen", "run", "call", "check_call", "check_output")}
SRC = str(Path(autoclip.__file__).resolve().parents[1])
LONG = ("post", "submit", "scout", "track", "janitor", "fleet_health")

HELPER = r'''
import json, os, subprocess, sys, time
mode, D = sys.argv[1], sys.argv[2]
ME = os.path.abspath(__file__)

def stopped():
    return os.path.exists(os.path.join(D, "stop"))

def beat(name, seconds):
    end = time.time() + seconds
    while time.time() < end and not stopped():
        with open(os.path.join(D, name + ".hb"), "a") as f:
            f.write(".")
        time.sleep(0.05)

def grandchild(name="grand", **kw):
    subprocess.Popen([sys.executable, ME, name, D], stdout=sys.stdout, stderr=sys.stderr, **kw)
    end = time.time() + 15
    while not os.path.exists(os.path.join(D, name + ".hb")) and time.time() < end:
        time.sleep(0.02)

def note(stage):
    from autoclip import config, selfupdate
    selfupdate.note_progress(config.load(), stage)

def own_group():
    return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}

def tree(name, key):
    with open(os.path.join(D, name + ".json")) as f:
        spec = json.load(f)
    node, parent = spec[key], os.getppid()
    for kid in node["kids"]:
        kw = own_group() if spec[kid]["own"] else {}
        out = subprocess.DEVNULL if spec[kid]["quiet"] else None
        subprocess.Popen([sys.executable, "-S", ME, "tree", D, name, kid],
                         stdout=out or sys.stdout, stderr=out or sys.stderr, **kw)
    end = time.time() + 20
    for kid in node["kids"]:  # a node reports only once its whole subtree runs
        while not os.path.exists(os.path.join(D, name + "-" + kid + ".hb")) and time.time() < end:
            time.sleep(0.02)
    mine = os.path.join(D, name + "-" + key)
    end = time.time() + 45
    while time.time() < end and not stopped():
        with open(mine + ".hb", "a") as f:
            f.write(".")
        if node["leaves"]:
            os._exit(0)
        if os.getppid() != parent:
            open(mine + ".orphan", "w").close()
        time.sleep(0.05)

if mode == "tree":
    tree(sys.argv[3], sys.argv[4])
elif mode == "grand":
    beat("grand", 45)
elif mode in ("parent_hang", "parent_exit"):
    grandchild()
    print("parent-up", flush=True)
    if mode == "parent_exit":
        sys.exit(7)
    beat("parent", 45)
elif mode == "hang":
    stage = sys.argv[3]
    if stage != "-":
        note(stage)
    grandchild()
    beat("parent", 30)
elif mode == "busy":
    for i in range(8):
        note("idle")
        note("post")
        time.sleep(0.5)
    sys.exit(0)
elif mode == "note_then_exit":
    stage, seconds, code = sys.argv[3], float(sys.argv[4]), int(sys.argv[5])
    if stage != "-":
        note(stage)
        open(os.path.join(D, "noted"), "w").close()
    beat("parent", seconds)
    sys.exit(code)
elif mode == "hang_once":
    if os.path.exists(os.path.join(D, "ran")):
        sys.exit(0)
    open(os.path.join(D, "ran"), "w").close()
    note("zz_stage")
    beat("parent", 30)
'''


@pytest.fixture
def procs(monkeypatch, guards, tmp_path):
    """Real subprocesses again, a helper script, and no survivor after the test."""
    for name, fn in _REAL.items():
        monkeypatch.setattr(subprocess, name, fn)
    monkeypatch.setenv("PYTHONPATH", SRC)
    d = tmp_path / "kids"
    d.mkdir()
    script = d / "helper.py"
    script.write_text(HELPER, encoding="utf-8")

    class Procs:
        dir = d

        def argv(self, mode, *extra):
            return [sys.executable, str(script), mode, str(d), *map(str, extra)]

        def sizes(self):
            return {p.name: p.stat().st_size for p in d.glob("*.hb")}

        def dead(self, name):
            path = d / f"{name}.hb"
            assert path.exists(), f"{name} never ran, so the test proves nothing"
            before = path.stat().st_size
            time.sleep(0.6)
            return path.stat().st_size == before

    yield Procs()
    for folder in [d, *(p for p in d.iterdir() if p.is_dir())]:
        (folder / "stop").touch()
    deadline = time.time() + 15
    while time.time() < deadline:
        before = {p.name: p.stat().st_size for p in d.rglob("*.hb")}
        time.sleep(0.4)
        if before == {p.name: p.stat().st_size for p in d.rglob("*.hb")}:
            break
    else:
        pytest.fail("a helper process is still alive")


# --------------------------------------------------------------------------- HG1

BIG = 3 * 1024 * 1024
SPEW = ("import sys\n"
        "n, m, code = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])\n"
        "for i in range(0, max(n, m), 4096):\n"
        "    sys.stdout.write('o' * max(0, min(4096, n - i)))\n"
        "    sys.stderr.write('e' * max(0, min(4096, m - i)))\n"
        "sys.exit(code)\n")


@seed(20261229)
@settings(max_examples=6, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(n=st.sampled_from([0, 1, 65535, 65537, BIG]), m=st.sampled_from([0, 1, 65537, BIG]),
       code=st.integers(0, 255), text=st.booleans())
def test_HG1_property_output_and_exit_code_are_the_commands(procs, n, m, code, text):
    r = boundrun.run([sys.executable, "-c", SPEW, str(n), str(m), str(code)], timeout=20, text=text)
    o, e = ("o", "e") if text else (b"o", b"e")
    assert isinstance(r, subprocess.CompletedProcess)
    assert r.returncode == code
    assert len(r.stdout) == n and r.stdout == o * n
    assert len(r.stderr) == m and r.stderr == e * m


def test_HG1_big_output_on_both_streams_does_not_deadlock(procs):
    r = boundrun.run([sys.executable, "-c", SPEW, str(BIG), str(BIG), "3"], timeout=20)
    assert (r.returncode, len(r.stdout), len(r.stderr)) == (3, BIG, BIG)


def test_HG1_cwd_and_env_reach_the_command(procs, tmp_path):
    code = "import os; print(os.getcwd()); print(os.environ.get('HG_MARK'))"
    r = boundrun.run([sys.executable, "-c", code], timeout=20, cwd=str(tmp_path),
                     env=dict(os.environ, HG_MARK="seen"))
    cwd, mark = r.stdout.split()[:-1], r.stdout.split()[-1]
    assert mark == "seen"
    assert Path(" ".join(cwd)).resolve() == tmp_path.resolve()


def test_HG1_a_missing_program_raises_oserror(procs, tmp_path):
    with pytest.raises(OSError):
        boundrun.run([str(tmp_path / "no-such-program")], timeout=5)


def _timed(fn):
    t = time.monotonic()
    try:
        out = fn()
    except subprocess.TimeoutExpired as exc:
        out = exc
    return out, time.monotonic() - t


def test_HG1_a_grandchild_holding_the_pipe_and_selfupdates_commands(procs, tmp_path, monkeypatch):
    """At the same time: a parent that ended while its child holds the pipe, default_run_cmd, and default_git in
    text and in binary form (through a real git alias)."""
    monkeypatch.setattr(selfupdate, "UV_TIMEOUT_S", 2)
    monkeypatch.setattr(selfupdate, "GIT_TIMEOUT_S", 2)

    def hung(label, mode):
        d = procs.dir / label
        d.mkdir()
        return [*procs.argv(mode)[:-1], str(d)]

    def git(label, binary):
        q = " ".join(f'"{Path(a).as_posix()}"' for a in hung(label, "parent_hang"))
        args = ["-c", f"alias.hg-hang=!{q}", "hg-hang"]
        return lambda: _timed(lambda: selfupdate.default_git(args, tmp_path, timeout_s=2, binary=binary))

    ended, cmd = hung("ended", "parent_exit"), hung("cmd", "parent_hang")
    got = _together([lambda: _timed(lambda: boundrun.run(ended, timeout=2)),
                     lambda: _timed(lambda: selfupdate.default_run_cmd(cmd, tmp_path)),
                     git("git", False), git("bytes", True)])
    for out, took in got:
        assert took <= 32, got
    out = got[0][0]
    if not isinstance(out, subprocess.TimeoutExpired):
        assert out.returncode == 7 and "parent-up" in out.stdout
    for out, _ in got[1:]:
        assert out[0] == 124 and not out[1] and out[2].startswith("timed out after"), out
    beats = [procs.dir / label / f"{who}.hb" for label in ("cmd", "git", "bytes") for who in ("parent", "grand")]
    if isinstance(got[0][0], subprocess.TimeoutExpired):
        beats.append(procs.dir / "ended" / "grand.hb")
    assert all(b.exists() for b in beats), "a process never ran"
    before = [b.stat().st_size for b in beats]
    time.sleep(0.6)
    assert [b.stat().st_size for b in beats] == before, "a process is still alive"


def test_HG1_the_caption_transcription_runs_with_a_time_limit(make_env, monkeypatch, tmp_path):
    env = make_env()
    seen = []

    def stuck(argv, timeout, *a, **k):
        seen.append(timeout)
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(boundrun, "run", stuck)
    # The clip engine is not installed here: stand in for where it lives, not for how it is run.
    monkeypatch.setattr(clipmod, "pipeline_env", lambda base=None, *a, **k: dict(base or {}))
    monkeypatch.setattr(clipmod, "pipeline_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(clipmod, "_uv", lambda: "uv")
    monkeypatch.setattr(captioncheck, "resolve_publikclip_home", lambda *a, **k: tmp_path)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    assert captioncheck._transcribe(env.cfg, video) is None
    assert len(seen) == 1 and 0 < seen[0] < float("inf"), seen


# --------------------------------------------------------------------------- HG2

def _made(make_env, *a):
    env = make_env(*a)
    env.cfg.ensure_dirs()  # as the command line does before the bot starts
    return env


def _errors_naming(cfg, stage):
    out = []
    for path in sorted(cfg.logs_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            rec.pop("ts", None)
            if rec.get("level") == "error" and stage in json.dumps(rec):
                out.append(rec)
    return out


def test_HG2_note_progress_writes_the_stage_and_time(make_env):
    env = _made(make_env)
    selfupdate.note_progress(env.cfg, "fetch", now=1000.0)
    path = env.cfg.logs_dir / selfupdate.PROGRESS_FILE
    assert json.loads(path.read_text(encoding="utf-8")) == {"stage": "fetch", "at": 1000.0}
    before = time.time()
    selfupdate.note_progress(env.cfg, "idle")
    got = json.loads(path.read_text(encoding="utf-8"))
    assert got["stage"] == "idle" and before - 1 <= got["at"] <= time.time() + 1


_STAGES = list(LONG) + ["idle", "captions", "fetch", "clip", "research", "recheck", "posting", "update", "heavy"]


@seed(20261229)
@settings(max_examples=250, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(stage=st.sampled_from(_STAGES), note_after=st.integers(0, 10_000),
       over=st.one_of(st.sampled_from([-1.0, -0.5, 0.0, 0.5, 1.0]), st.integers(-8000, 100_000).map(float)))
def test_HG2_property_stuck_exactly_past_the_limit_since_the_last_note(make_env, stage, note_after, over):
    env = _cached_env(make_env)
    limit = 7200.0 if stage in LONG else 3600.0
    started = 1_800_000_000.0
    at = started + note_after
    now = at + limit + over
    assume(now >= at)
    selfupdate.note_progress(env.cfg, stage, now=at)
    got = selfupdate.hung_stage(env.cfg, started, now)
    assert got == (stage if over > 0 else None), (stage, note_after, over, got)


@seed(20261229)
@settings(max_examples=150, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(stage=st.sampled_from(_STAGES), before=st.one_of(st.just(1), st.integers(1, 1_000_000)),
       alive=st.one_of(st.sampled_from([0, 3599, 3600, 7201]), st.integers(0, 100_000)))
def test_HG2_property_an_earlier_workers_note_never_makes_a_new_worker_stuck(make_env, stage, before, alive):
    env = _cached_env(make_env)
    started = 1_800_000_000.0
    selfupdate.note_progress(env.cfg, stage, now=started - before)
    got = selfupdate.hung_stage(env.cfg, started, started + alive)
    if alive <= 3600:
        assert got is None, (stage, before, alive, got)
    elif alive > 7200:  # in between, the supervisor's own "startup" note decides (tested on watched_spawn)
        assert got is not None, (stage, before, alive)


@pytest.mark.parametrize("alive,stuck", [(0, False), (3600, False), (3601, True)])
def test_HG2_a_worker_with_no_note_is_counted_from_its_start(make_env, alive, stuck):
    env = _made(make_env)
    got = selfupdate.hung_stage(env.cfg, 5_000_000.0, 5_000_000.0 + alive)
    assert got == ("startup" if stuck else None), got


@pytest.mark.parametrize("stage,running", [("captions", 1236), ("post", 2800)])
def test_HG2_a_healthy_slow_step_is_left_alone(make_env, stage, running):
    """Seen on the real computer: a caption step of 1,236 s. Neither of these is stuck."""
    env = _made(make_env)
    selfupdate.note_progress(env.cfg, stage, now=1_800_000_000.0)
    assert selfupdate.hung_stage(env.cfg, 1_799_999_000.0, 1_800_000_000.0 + running) is None


_ENV: dict = {}


def _cached_env(make_env):
    """One environment for all examples of one property test."""
    key = os.environ.get("PYTEST_CURRENT_TEST", "")
    if key not in _ENV:
        _ENV.clear()
        _ENV[key] = _made(make_env)
    return _ENV[key]


@pytest.fixture
def watch(make_env, procs, monkeypatch):
    env = _made(make_env)

    def limits(short, long):
        monkeypatch.setattr(selfupdate, "WATCH_EVERY_S", 0.2)
        monkeypatch.setattr(selfupdate, "HANG_LIMIT_S", float(short))
        monkeypatch.setattr(selfupdate, "HANG_LIMIT_LONG_S", float(long))

    def run(mode, *extra):
        t = time.monotonic()
        code = selfupdate.watched_spawn(env.cfg)(procs.argv(mode, *extra))
        return code, time.monotonic() - t

    class Watch:
        pass

    w = Watch()
    w.env, w.limits, w.run, w.procs = env, limits, run, procs
    return w


@pytest.mark.parametrize("stage,limit,long", [("zz_stage", 2.5, 20), ("post", 1.5, 3.5)])
def test_HG2_a_stuck_worker_is_stopped_and_named_once(watch, stage, limit, long):
    watch.limits(limit, long)
    due = long if stage in LONG else limit
    code, took = watch.run("hang", stage)
    assert code == selfupdate.UPDATE_EXIT == 75, (code, took)
    assert due - 0.5 <= took <= due + 6, took
    assert watch.procs.dead("parent")
    assert len(_errors_naming(watch.env.cfg, stage)) == 1, _errors_naming(watch.env.cfg, stage)


def test_HG2_a_worker_that_hangs_before_its_first_note_is_replaced(watch):
    watch.limits(2, 20)
    code, took = watch.run("hang", "-")
    assert code == 75 and 1.5 <= took <= 8, (code, took)
    assert watch.procs.dead("parent")
    assert len(_errors_naming(watch.env.cfg, "startup")) == 1


def test_HG2_a_silent_new_worker_is_in_startup_whatever_note_was_left(watch):
    watch.limits(2, 30)
    selfupdate.note_progress(watch.env.cfg, "post", now=time.time() - 100)  # a long stage, left behind
    code, took = watch.run("hang", "-")
    assert code == 75 and 1.5 <= took <= 8, (code, took)
    assert len(_errors_naming(watch.env.cfg, "startup")) == 1, _errors_naming(watch.env.cfg, "startup")
    assert not _errors_naming(watch.env.cfg, "stuck in post")


def test_HG2_a_worker_that_keeps_noting_progress_is_left_alone(watch):
    # The limit under test is the long one (the worker notes "post"), and it is shorter than the worker's 4 s of
    # work. The short one only covers the time up to the first note, which on a loaded computer is many seconds.
    watch.limits(60, 2.5)
    code, took = watch.run("busy")
    assert code == 0 and took >= 4, (code, took)
    assert not _errors_naming(watch.env.cfg, "post")


def test_HG2_a_worker_that_exits_by_itself_keeps_its_exit_code(watch):
    watch.limits(10, 20)
    code, _ = watch.run("note_then_exit", "zz_stage", 0.5, 7)
    assert code == 7
    assert not _errors_naming(watch.env.cfg, "zz_stage")


def test_HG2_a_stale_note_does_not_stop_a_new_worker(watch):
    watch.limits(3, 20)
    selfupdate.note_progress(watch.env.cfg, "zz_stage", now=time.time() - 3600)
    code, _ = watch.run("note_then_exit", "-", 1.5, 5)
    assert code == 5
    assert not _errors_naming(watch.env.cfg, "zz_stage")


@pytest.mark.parametrize("clocks", [("time",), ("time", "monotonic")], ids=["wall", "wall_and_monotonic"])
@pytest.mark.parametrize("life,limit,expected", [(2.0, 4, 7), (25.0, 2, 75)], ids=["goes_on", "then_hangs"])
def test_HG2_the_limit_counts_from_the_wake_of_a_sleeping_computer(watch, monkeypatch, clocks, life, limit,
                                                                  expected):
    watch.limits(limit, 20)
    offset = [0.0]
    for name in clocks:
        real = getattr(time, name)
        monkeypatch.setattr(time, name, lambda real=real: real() + offset[0])
    noted = watch.procs.dir / "noted"
    done = threading.Event()
    woke = []

    def sleep_computer():
        while not noted.exists():
            if done.wait(0.05):
                return
        if not done.wait(1.0):
            woke.append(True)
            offset[0] = 3600.0

    thread = threading.Thread(target=sleep_computer)
    thread.start()
    try:
        start = time.perf_counter()
        code = selfupdate.watched_spawn(watch.env.cfg)(watch.procs.argv("note_then_exit", "zz_stage", life, 7))
        took = time.perf_counter() - start
    finally:
        done.set()
        thread.join()
    assert woke, "the clock never jumped, so the test proves nothing"
    assert code == expected, (code, took)
    if expected == 75:
        assert took >= 1.0 + limit - 0.5, f"stopped {took:.1f} s after start: less than a limit after the wake"


def test_HG2_supervise_replaces_a_stuck_worker_with_a_new_one(watch, monkeypatch):
    watch.limits(2.5, 20)
    flags_seen, pulls = [], []

    def command(flags):
        flags_seen.append(list(flags))
        return watch.procs.argv("hang_once")

    monkeypatch.setattr(selfupdate, "worker_command", command)
    start = time.monotonic()
    code = selfupdate.supervise(["--hg-flag"], pull=lambda: pulls.append(1), cfg=watch.env.cfg)
    assert code == 0, "the second worker's own exit code ends the supervisor"
    assert time.monotonic() - start <= 14
    assert flags_seen == [["--hg-flag"]] and pulls == [1]
    assert watch.procs.dead("parent")
    assert len(_errors_naming(watch.env.cfg, "zz_stage")) == 1


# --------------------------------------------------------------- HG1, HG2: whole process trees

def _node(own=False, quiet=False, leaves=False):
    return {"kids": [], "own": own, "quiet": quiet, "leaves": leaves}


def _forest(rng, count=8):
    """Chains and branches, 1 to 4 levels below c, each node maybe in a session of its own or off the pipe."""
    forest = []
    for i in range(count):
        spec, level = {"0": _node()}, {"0": 0}

        def add(parent):
            key = str(len(spec))
            own = True if i % 4 == 3 else rng.random() < 0.45
            spec[key], level[key] = _node(own=own, quiet=rng.random() < 0.3), level[parent] + 1
            spec[parent]["kids"].append(key)
            return key

        tip = "0"
        for _ in range(1 + (i + i // 4) % 4):
            tip = add(tip)
        for _ in range(0 if i < 4 else rng.randint(2, 4)):
            add(rng.choice([k for k in spec if level[k] < 4]))
        forest.append((spec, level))
    levels = [lv for _, level in forest for lv in level.values()]
    assert set(levels) == {0, 1, 2, 3, 4}
    assert {level[k] for spec, level in forest for k in spec if spec[k]["own"]} >= {1, 2, 3, 4}
    assert any(len(n["kids"]) > 1 for spec, _ in forest for n in spec.values())
    return forest


def _plant(procs, name, spec):
    (procs.dir / f"{name}.json").write_text(json.dumps(spec), encoding="utf-8")
    return procs.argv("tree", name, "0")


def _together(jobs):
    """Run the callables at the same time; their results, in order."""
    out = [None] * len(jobs)

    def go(i):
        try:
            out[i] = jobs[i]()
        except BaseException as exc:  # noqa: BLE001  (handed back to the test)
            out[i] = exc

    threads = [threading.Thread(target=go, args=(i,), daemon=True) for i in range(len(jobs))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
        assert not t.is_alive(), "a call never returned"
    return out


def _growing(procs, names, wait=0.6):
    """The heartbeat files that still grow: those processes are alive."""
    missing = [n for n in names if not (procs.dir / f"{n}.hb").exists()]
    assert not missing, f"never ran, so the test proves nothing: {missing}"
    before = procs.sizes()
    time.sleep(wait)
    after = procs.sizes()
    return [n for n in names if after[f"{n}.hb"] != before[f"{n}.hb"]]


@pytest.mark.parametrize("sd", [20261229])
def test_HG1_property_no_descendant_at_any_depth_outlives_a_timeout(procs, sd):
    forest = _forest(random.Random(sd))
    argvs = [_plant(procs, f"t{i}", spec) for i, (spec, _) in enumerate(forest)]
    out = _together([lambda a=a: _timed(lambda: boundrun.run(a, timeout=4)) for a in argvs])
    for result, took in out:
        assert isinstance(result, subprocess.TimeoutExpired), result
        assert took <= 34, took
    alive = _growing(procs, [f"t{i}-{k}" for i, (spec, _) in enumerate(forest) for k in spec])
    assert not alive, {n: forest[int(n[1:n.index("-")])][0] for n in alive}


@pytest.mark.parametrize("sd", [20261230])
def test_HG2_property_a_stuck_worker_is_stopped_with_descendants_at_any_depth(watch, sd):
    watch.limits(4, 20)
    forest = _forest(random.Random(sd))
    argvs = [_plant(watch.procs, f"w{i}", spec) for i, (spec, _) in enumerate(forest)]
    out = _together([lambda a=a: selfupdate.watched_spawn(watch.env.cfg)(a) for a in argvs])
    assert out == [75] * len(argvs), out
    alive = _growing(watch.procs, [f"w{i}-{k}" for i, (spec, _) in enumerate(forest) for k in spec])
    assert not alive, {n: forest[int(n[1:n.index("-")])][0] for n in alive}


def _orphan_spec(leaving, below, quiet):
    """c -> `leaving` parents that end -> one process that stays, with a chain of `below` under it."""
    spec, tip = {"0": _node()}, "0"
    for i in range(1, leaving + below + 2):
        key = str(i)
        spec[key] = _node(quiet=quiet and i == 1, leaves=i <= leaving)
        spec[tip]["kids"].append(key)
        tip = key
    return spec


@pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX process group")
def test_HG1_property_a_process_in_the_group_of_c_whose_parent_ended_is_stopped(procs):
    shapes = [(leaving, below, quiet) for leaving in (1, 2) for below in (0, 1) for quiet in (False, True)]
    argvs = [_plant(procs, f"o{i}", _orphan_spec(*shape)) for i, shape in enumerate(shapes)]
    out = _together([lambda a=a: _timed(lambda: boundrun.run(a, timeout=3)) for a in argvs])
    for result, took in out:
        assert isinstance(result, subprocess.TimeoutExpired), result
        assert took <= 33, took
    stay = []
    for i, (leaving, below, _) in enumerate(shapes):
        assert (procs.dir / f"o{i}-{leaving + 1}.orphan").exists(), "its parent never ended"
        stay += [f"o{i}-{k}" for k in range(leaving + 1, leaving + below + 2)]
    alive = _growing(procs, stay)
    assert not alive, {n: shapes[int(n[1:n.index("-")])] for n in alive}


def test_HG1_HG2_a_process_outside_the_tree_is_never_stopped(watch):
    """Bystanders run the same program from the same folder: one in the test's group, one in its own session,
    small trees, and a second bounded command that is not timed out. A timeout and a stuck worker at once."""
    procs = watch.procs
    own = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    spec = {"0": _node(), "1": _node()}
    spec["0"]["kids"] = ["1"]
    bystanders = [subprocess.Popen(_plant(procs, "same", spec)),
                  subprocess.Popen(_plant(procs, "apart", spec), **own)]
    names = ["same-0", "same-1", "apart-0", "apart-1"]
    deadline = time.time() + 15
    while not all((procs.dir / f"{n}.hb").exists() for n in names) and time.time() < deadline:
        time.sleep(0.05)
    target, _ = _forest(random.Random(7))[5]
    timed, stuck = _plant(procs, "timed", target), _plant(procs, "stuck", target)
    neighbour = [sys.executable, "-c", "import time; time.sleep(4.5); print('done')"]
    watch.limits(3, 20)
    got, code, other = _together([lambda: _timed(lambda: boundrun.run(timed, timeout=3))[0],
                                  lambda: selfupdate.watched_spawn(watch.env.cfg)(stuck),
                                  lambda: boundrun.run(neighbour, timeout=25)])
    assert isinstance(got, subprocess.TimeoutExpired) and code == 75, (got, code)
    assert (other.returncode, other.stdout.strip()) == (0, "done"), other
    assert not _growing(procs, [f"{t}-{k}" for t in ("timed", "stuck") for k in target])
    assert sorted(_growing(procs, names)) == sorted(names), "a process outside the tree was stopped"
    assert [p.poll() for p in bystanders] == [None, None]
    (procs.dir / "stop").touch()
    for p in bystanders:
        p.wait(timeout=15)


# --------------------------------------------------------------------------- HG3

class Tick:
    def __init__(self, env, monkeypatch):
        self.env = env
        self.crash: set[str] = set()
        self.seen: list[tuple[str, str]] = []  # (stage running, stage in the note at that moment)
        self.notes: list[str] = []
        neutralize_stages(monkeypatch)
        real_note = selfupdate.note_progress

        def note(cfg, stage, now=None, lane=""):
            if not lane:
                self.notes.append(stage)
            return real_note(cfg, stage, now, lane=lane)

        monkeypatch.setattr(selfupdate, "note_progress", note)
        from autoclip import scout, track

        def stage(name, result):
            def fn(*a, **k):
                path = env.cfg.logs_dir / selfupdate.PROGRESS_FILE
                got = json.loads(path.read_text(encoding="utf-8"))["stage"] if path.exists() else "<none>"
                self.seen.append((name, got))
                self.notes.append(f"<{name}>")
                if name in self.crash:
                    raise RuntimeError(f"{name} broke")
                return result
            return fn

        monkeypatch.setattr(loop, "post_stage", stage("post", []))
        monkeypatch.setattr(loop, "submit_stage", stage("submit", []))
        monkeypatch.setattr(janitor, "sweep", stage("janitor", {"deleted": [], "freed_bytes": 0, "errors": []}))
        monkeypatch.setattr(fleet, "write_fleet_health", stage("fleet_health", {"ok": True}))
        monkeypatch.setattr(scout, "run", stage("scout", []))
        monkeypatch.setattr(track, "run", stage("track", []))
        monkeypatch.setattr(loop, "heavy_job", lambda *a, **k: "idle")
        pick_campaign(env)

    def run(self, crash=()):
        self.crash, self.seen, self.notes = set(crash), [], []
        self.env.conn.execute("DELETE FROM kv")
        self.env.conn.commit()
        try:
            loop.tick(self.env.conn, self.env.cfg, loop.State(), wait_heavy=True, now=utcnow(), check_updates=False)
        except RuntimeError:
            pass

    def last_note(self):
        return json.loads((self.env.cfg.logs_dir / selfupdate.PROGRESS_FILE).read_text(encoding="utf-8"))["stage"]


@pytest.fixture
def ticker(make_env, monkeypatch):
    return Tick(_made(make_env, loop_accounts()), monkeypatch)


def _check_tick(ticker):
    for running, noted in ticker.seen:
        assert noted == running, f"while {running} ran, the note named {noted!r}"
    for i, entry in enumerate(ticker.notes):
        if entry.startswith("<"):
            after = [n for n in ticker.notes[i + 1:] if not n.startswith("<")]
            assert after and after[0] == "idle", f"after {entry[1:-1]} ended the note was {after[:1]}"
    assert ticker.last_note() == "idle"


def test_HG3_every_stage_of_a_tick_is_named_while_it_runs(ticker):
    ticker.run()
    assert {n for n, _ in ticker.seen} == set(LONG), ticker.seen
    _check_tick(ticker)


@seed(20261229)
@settings(max_examples=14, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(crash=st.sets(st.sampled_from(LONG), min_size=1))
def test_HG3_property_the_note_is_idle_after_a_stage_that_raised(ticker, crash):
    ticker.run(crash)
    assert any(n in crash for n, _ in ticker.seen), ticker.seen
    _check_tick(ticker)


# --------------------------------------------------------------------------- HG1, the git commands of thumbnails

LIMIT = 12  # seconds: long enough for git, its shell and two Pythons to start on a loaded computer


def _shell_path(value):
    return '"' + str(value).replace("\\", "/") + '"'


def test_HG1_a_thumbnail_git_call_at_its_limit_leaves_no_descendant(procs, tmp_path):
    """A real git, whose alias runs a shell, a child and a grandchild that keeps git's output open. Works on Windows
    too: git brings its own shell."""
    alias = "alias.hang=!" + " ".join(_shell_path(a) for a in procs.argv("parent_hang"))
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        thumbnails.git(["-c", alias, "hang"], tmp_path, timeout=LIMIT)
    assert time.monotonic() - started <= LIMIT + 30
    assert procs.dead("parent"), "git's child is still running"
    assert procs.dead("grand"), "git's grandchild is still running"


def test_HG1_a_thumbnail_fetch_that_reaches_its_limit_leaves_no_descendant(procs, tmp_path):
    """The same through the public read of a branch: the remote never answers."""
    helper = " ".join(str(a).replace("\\", "/").replace("%", "%%").replace(" ", "% ")
                      for a in procs.argv("hang", "-"))  # prints nothing: git keeps waiting for the remote
    name = "clip-1." + "0" * 16 + ".jpg"
    assert thumbnails.NAME.fullmatch(name), name
    started = time.monotonic()
    thumbnails.fetch(tmp_path / "cache", "ext::" + helper, {name}, timeout=LIMIT,
                     git_config=("-c", "protocol.ext.allow=always"))
    assert LIMIT - 1 <= time.monotonic() - started <= LIMIT + 30, "the fetch did not end at its limit"
    assert procs.dead("parent"), "the fetch's child is still running"
    assert procs.dead("grand"), "the fetch's grandchild is still running"
