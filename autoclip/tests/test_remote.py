"""Remote desk (spec: remote-spec.md). Written from the spec and the public names only.

What is under test, by name:
  autoclip.remote.ALLOWED_ACTIONS
  autoclip.remote.validate(cmd) -> str | None          (error text, or None when the command is fine)
  autoclip.remote.tick(conn, cfg, now=None, git=..., runner=..., loop_alive=..., start_loop=..., publish=...) -> dict

Conventions used here:
  * The git runner is `git(args, cwd) -> (returncode, stdout, stderr)` (same as selfupdate). `args` may or may not
    start with "git". Real git only runs inside pytest's tmp_path; every runner refuses any other directory.
  * `runner(action, args) -> (ok, text)`, `loop_alive() -> list of pids (empty = dead)`, `start_loop() -> (ok, text)`,
    `publish(*a, **k)` records whatever it is handed. Nothing in this file starts a process or touches the network.
  * The spec does not name the keys of the status dict, so status checks look the information up by key name
    fragment ("paused", "muted", "ready", ...), at any depth, and by value.
  * The ops repo and the engine repo are pointed at temp dirs by replacing selfupdate.repos / ops_root /
    ops_autoclip_dir (and the same names inside autoclip.remote when it binds them itself). The command file is read
    from <ops repo>/autoclip/remote/commands.json.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from conftest import MIDDAY, make_campaign
from selfimprovekit import insert_signature, sig_row

_REAL_POPEN = subprocess.Popen  # captured at import, before the suite-wide subprocess guard is installed

NOW = MIDDAY
EXPECTED_ACTIONS = {"restart_loop", "start_loop", "unmute", "reclip", "clean", "start_overlay", "status", "resume_account"}
UUID = "3f2b8c1e-5a47-4d1c-9b6e-0a1d2c3b4e5f"
SIG = "abcdef123456"
SIG_B = "fedcba654321"
LANE_A = "post:instagram"
LANE_B = "post:youtube"
OPS_REL = Path("autoclip") / "remote" / "commands.json"

# values copied from the fixture log used by the selfheal redaction tests
LEAK_SESSION = "7%3Ak3JdPq9xT2mVw8LrZ4nB6yHc1sUo5GaE%3A0aF9"
LEAK_CSRF = "Zy8WqL3mN7vB2xK9pD5rT1cH6jF4gS0a"
LEAK_BEARER = "ya29.a0AfH6SMBx9Qk2LmN8pRt4VwXy7ZaB1cD3eF5gH7iJ"
LEAK_PASSWORD = "hunter2-Pl4nted!"
LEAKS = [LEAK_SESSION, LEAK_CSRF, LEAK_BEARER, LEAK_PASSWORD]
ACCOUNTS_YAML_SECRET = "ProxyPw-9Qz7Lk2Xv"


# ----------------------------------------------------------------------------------------------------------------
# fakes
# ----------------------------------------------------------------------------------------------------------------
class FakeGit:
    """Answers per repo directory. Records (args, cwd). Never touches the disk.

    "pull" answers with the scripted pull result; every other subcommand answers with the repo's head sha, so
    rev-parse, log and friends all report the same thing."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], str]] = []
        self.heads: dict[str, str] = {}
        self.pull: dict[str, tuple[int, str, str]] = {}

    def repo(self, path: Path, head: str, pull=(0, "Already up to date.\n", "")) -> None:
        key = str(Path(path).resolve())
        self.heads[key] = head
        self.pull[key] = pull

    def set_head(self, path: Path, head: str) -> None:
        self.heads[str(Path(path).resolve())] = head

    def __call__(self, args, cwd):
        a = tuple(str(x) for x in args)
        if a and a[0] == "git":
            a = a[1:]
        where = str(Path(cwd).resolve())
        self.calls.append((a, where))
        if where not in self.heads:
            return 0, "", ""
        if "pull" in a:
            return self.pull[where]
        return 0, self.heads[where] + "\n", ""

    def subcommands(self) -> set[str]:
        return {next((x for x in a if not x.startswith("-")), "") for a, _ in self.calls}


class Runner:
    """Records every (action, args). Scripted results by action."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list]] = []
        self.results: dict[str, tuple] = {}
        self.boom: dict[str, Exception] = {}

    def __call__(self, action, args=None):
        self.calls.append((action, list(args or [])))
        if action in self.boom:
            raise self.boom[action]
        return self.results.get(action, (True, f"ran {action} fine"))

    @property
    def actions(self) -> list[str]:
        return [a for a, _ in self.calls]


class Alive:
    def __init__(self, pids=()) -> None:
        self.pids = list(pids)
        self.calls = 0

    def __call__(self, *a, **k):
        self.calls += 1
        return list(self.pids)


class Starter:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, *a, **k):
        self.calls += 1
        return True, "loop started"


class Publisher:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.error: Exception | None = None

    def __call__(self, *a, **k):
        self.calls.append((a, k))
        if self.error is not None:
            raise self.error
        return None


# ----------------------------------------------------------------------------------------------------------------
# real git inside tmp_path (end to end tests)
# ----------------------------------------------------------------------------------------------------------------
def _git_env() -> dict:
    env = dict(os.environ)
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               GIT_AUTHOR_NAME="remote-test", GIT_AUTHOR_EMAIL="remote-test@example.invalid",
               GIT_COMMITTER_NAME="remote-test", GIT_COMMITTER_EMAIL="remote-test@example.invalid")
    return env


def sh_git(args, cwd) -> tuple[int, str, str]:
    a = [str(x) for x in args]
    if a and a[0] == "git":
        a = a[1:]
    p = _REAL_POPEN(["git", *a], cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    env=_git_env())
    out, err = p.communicate(timeout=60)
    return p.returncode, out, err


def g(cwd, *args) -> str:
    rc, out, err = sh_git(args, cwd)
    assert rc == 0, f"git {' '.join(map(str, args))} failed in {cwd}: {err}"
    return out


def guarded_git(root: Path):
    """A real git runner that refuses any directory outside `root`. Records every call."""
    root = Path(root).resolve()
    calls: list[tuple[tuple[str, ...], str]] = []

    def run(args, cwd):
        where = Path(cwd).resolve()
        assert where == root or root in where.parents, f"git was pointed at {where}, outside the temp dir {root}"
        a = tuple(str(x) for x in args)
        if a and a[0] == "git":
            a = a[1:]
        calls.append((a, str(where)))
        return sh_git(a, where)

    run.calls = calls  # type: ignore[attr-defined]
    return run


class World:
    """A bare origin, the clone the PC runs from (`repo`) and a second clone (`pusher`) the owner pushes from."""

    def __init__(self, base: Path, name: str) -> None:
        self.origin = base / f"{name}-origin.git"
        self.repo = base / f"{name}-run"
        self.pusher = base / f"{name}-pusher"
        seed = base / f"{name}-seed"
        g(base, "init", "--bare", "-b", "main", str(self.origin))
        g(base, "clone", "-q", str(self.origin), str(seed))
        g(seed, "symbolic-ref", "HEAD", "refs/heads/main")
        (seed / "README.md").write_text("base\n")
        g(seed, "add", "README.md")
        g(seed, "commit", "-q", "-m", "base")
        g(seed, "push", "-q", "-u", "origin", "main")
        g(base, "clone", "-q", str(self.origin), str(self.repo))
        g(base, "clone", "-q", str(self.origin), str(self.pusher))

    def push_commands(self, commands: list[dict]) -> str:
        target = self.pusher / OPS_REL
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"commands": commands}, indent=2))
        g(self.pusher, "add", str(OPS_REL))
        g(self.pusher, "commit", "-q", "-m", "owner sends commands")
        g(self.pusher, "push", "-q", "origin", "main")
        return self.head(self.pusher)

    def head(self, repo: Path | None = None) -> str:
        return g(repo or self.repo, "rev-parse", "HEAD").strip()

    def porcelain(self) -> str:
        return g(self.repo, "status", "--porcelain")


# ----------------------------------------------------------------------------------------------------------------
# status readers (the spec does not name the keys, so look things up by fragment)
# ----------------------------------------------------------------------------------------------------------------
def walk(obj, path=()):
    """Yield (path of lower-cased dict keys, node) for every node, containers included."""
    yield path, obj
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from walk(v, path + (str(k).lower(),))
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from walk(v, path)


def leaves(obj):
    for _, v in walk(obj):
        if not isinstance(v, (dict, list, tuple)):
            yield v


def under(status: dict, fragment: str) -> list:
    """Every node whose key path has a key containing `fragment` (the node is the value of that key or below it)."""
    out = []
    for path, v in walk(status):
        if any(fragment in p for p in path):
            out.append(v)
    return out


def leaves_under(status: dict, fragment: str) -> list:
    out = []
    for node in under(status, fragment):
        out.extend(leaves(node))
    return out


def values_of_key(status: dict, fragment: str) -> list:
    """Direct values of every key whose name contains `fragment`."""
    out = []
    for path, v in walk(status):
        if path and fragment in path[-1]:
            out.append(v)
    return out


def dump(status) -> str:
    return json.dumps(status, default=str)


def posts_for(status: dict, account: str):
    """Posts-today count for one account, from a dict {account: n} or a list of {"account": id, "count": n}."""
    for path, v in walk(status):
        if not path or "post" not in path[0]:
            continue
        if isinstance(v, dict) and account in v:
            n = v[account]
            if isinstance(n, dict):
                n = next((x for x in n.values() if isinstance(x, int) and not isinstance(x, bool)), None)
            if isinstance(n, int):
                return n
        if isinstance(v, dict) and account in [str(x) for x in v.values() if isinstance(x, str)]:
            n = next((x for x in v.values() if isinstance(x, int) and not isinstance(x, bool)), None)
            if n is not None:
                return n
    return None


# ----------------------------------------------------------------------------------------------------------------
# the desk
# ----------------------------------------------------------------------------------------------------------------
class Desk:
    def __init__(self, env, tmp_path: Path, monkeypatch) -> None:
        self.env = env
        self.tmp = tmp_path
        self.mp = monkeypatch
        self.ops = tmp_path / "ops-repo"
        self.engine = tmp_path / "engine-repo"
        (self.ops / OPS_REL).parent.mkdir(parents=True)
        self.engine.mkdir()
        self.git = FakeGit()
        self.git.repo(self.ops, "1" * 40)
        self.git.repo(self.engine, "2" * 40)
        self.runner = Runner()
        self.alive = Alive([4242])
        self.starter = Starter()
        self.publish = Publisher()
        self.patch_repos(self.ops, self.engine)

    # -- wiring
    def patch_repos(self, ops: Path, engine: Path) -> None:
        self.ops, self.engine = ops, engine
        from autoclip import selfupdate

        fakes = {"repos": lambda *a, **k: [ops, engine], "ops_root": lambda *a, **k: ops,
                 "ops_autoclip_dir": lambda *a, **k: ops / "autoclip"}
        mods = [selfupdate]
        try:
            mods.append(importlib.import_module("autoclip.remote"))
        except ImportError:
            pass
        for mod in mods:
            for name, fn in fakes.items():
                if mod is selfupdate or hasattr(mod, name):
                    self.mp.setattr(mod, name, fn, raising=False)

    # -- inputs
    @property
    def commands_path(self) -> Path:
        return self.ops / OPS_REL

    def send(self, *commands: dict) -> None:
        self.commands_path.parent.mkdir(parents=True, exist_ok=True)
        self.commands_path.write_text(json.dumps({"commands": list(commands)}))

    def write_raw(self, text: str) -> None:
        self.commands_path.parent.mkdir(parents=True, exist_ok=True)
        self.commands_path.write_text(text)

    @property
    def home(self) -> Path:
        return self.env.home

    @property
    def status_file(self) -> Path:
        return self.home / "remote-status.json"

    @property
    def done_file(self) -> Path:
        return self.home / "remote-done.json"

    # -- the call
    def tick(self, now=NOW, **over) -> dict:
        from autoclip import remote

        kw = dict(git=self.git, runner=self.runner, loop_alive=self.alive, start_loop=self.starter,
                  publish=self.publish)
        kw.update(over)
        return remote.tick(self.env.conn, self.env.cfg, now=now, **kw)

    def mute(self, sig: str = SIG, lane: str = LANE_A, *, age: timedelta = timedelta(hours=1), now=NOW,
             status: str = "needs_owner") -> None:
        """Put a signature in `status` (muting) on `lane`, muted `age` before `now`. Re-mutes an existing one."""
        if sig_row(self.env.conn, sig) is None:
            insert_signature(self.env.conn, sig, lane=lane, status=status, muted_at=now - age)
        else:
            self.env.conn.execute("UPDATE fix_signatures SET status=?, muted_at=?, count=3 WHERE sig=?",
                                  (status, (now - age).isoformat(), sig))
            self.env.conn.commit()

    def status_of(self, sig: str = SIG) -> str:
        return sig_row(self.env.conn, sig)["status"]


def _reload_cfg(env, settings: dict):
    from autoclip import config

    path = env.home / "accounts.yaml"
    doc = json.loads(path.read_text())
    doc = doc if "accounts" in doc else {"accounts": doc}
    doc["settings"] = settings
    path.write_text(json.dumps(doc))
    cfg = config.load()
    assert cfg.settings.get("watchdog", None) == settings.get("watchdog", None)
    env.cfg = cfg
    return cfg


@pytest.fixture
def desk(make_env, tmp_path, monkeypatch):
    env = make_env()
    return Desk(env, tmp_path, monkeypatch)


@pytest.fixture
def desk_no_watchdog(make_env, tmp_path, monkeypatch):
    env = make_env()
    _reload_cfg(env, {"watchdog": False})
    return Desk(env, tmp_path, monkeypatch)


def cmd(id_: str, action: str, *args: str) -> dict:
    return {"id": id_, "action": action, "args": list(args)}


# ================================================================================================================
# ALLOWED_ACTIONS and validate
# ================================================================================================================
def test_allowed_actions_are_exactly_the_eight_in_the_spec():
    from autoclip import remote

    assert set(remote.ALLOWED_ACTIONS) == EXPECTED_ACTIONS


@pytest.mark.parametrize("good", [
    cmd("a1", "restart_loop"), cmd("a2", "start_loop"), cmd("a3", "unmute", "abcdef"),
    cmd("a4", "unmute", "0123456789abcdef0123456789abcdef01234567"), cmd("a5", "unmute", SIG),
    cmd("a6", "reclip", UUID), cmd("a7", "clean"), cmd("a8", "start_overlay"), cmd("a9", "status"),
], ids=lambda c: f"{c['action']}-{(c['args'] or [''])[0][:8]}")
def test_validate_accepts_every_allowed_action_with_good_args(good):
    from autoclip import remote

    assert remote.validate(good) is None


@pytest.mark.parametrize("action", [
    "format_disk", "rm", "shell", "powershell", "run", "exec", "RESTART_LOOP", "Restart_Loop", " restart_loop",
    "restart_loop ", "restart_loop; whoami", "restart_loop && calc", "", None, 7, ["restart_loop"],
])
def test_validate_refuses_an_action_that_is_not_on_the_list(action):
    from autoclip import remote

    err = remote.validate({"id": "x1", "action": action, "args": []})
    assert isinstance(err, str) and err.strip()


@pytest.mark.parametrize("sig", [
    "abc12",                                   # 5 chars, too short
    "ABCDEF123456",                            # upper case hex
    "abcdef; rm -rf /",                        # shell metacharacter
    "abcdef && calc.exe",
    "abcdef | more",
    "$(whoami)abcdef",
    "`whoami`abcdef",
    "abcdef\n",                                # a trailing newline must not slip through a "$" anchor
    "abcdef\nrm -rf /",
    "abcdef 123456",
    "ghijkl",                                  # not hex
    "a" * 41,                                  # too long
    "",
    "../../abcdef",
    "abcdef.exe",
    "-abcdef",
])
def test_validate_refuses_a_bad_unmute_signature(sig):
    from autoclip import remote

    err = remote.validate(cmd("u1", "unmute", sig))
    assert isinstance(err, str) and err.strip(), f"signature {sig!r} was accepted"


@pytest.mark.parametrize("args", [[], [SIG, SIG_B], [123456], [None], SIG, None, {"sig": SIG}])
def test_validate_refuses_unmute_with_the_wrong_argument_shape(args):
    from autoclip import remote

    err = remote.validate({"id": "u1", "action": "unmute", "args": args})
    assert isinstance(err, str) and err.strip()


@pytest.mark.parametrize("campaign", [
    "cr-1", "123", "not-a-uuid", "../../etc/passwd", UUID + ";ls", UUID + "\n", UUID + " && calc",
    "{" + UUID + "}", UUID[:-1], UUID + "0", "", "a" * 36, "$(whoami)", UUID.replace("-", "_"),
])
def test_validate_refuses_a_campaign_id_that_is_not_a_uuid(campaign):
    from autoclip import remote

    err = remote.validate(cmd("r1", "reclip", campaign))
    assert isinstance(err, str) and err.strip(), f"campaign {campaign!r} was accepted"


def test_validate_accepts_a_freshly_generated_uuid_for_reclip():
    from autoclip import remote

    for _ in range(5):
        assert remote.validate(cmd("r1", "reclip", str(uuid.uuid4()))) is None


@pytest.mark.parametrize("args", [[], [UUID, UUID], [5], UUID])
def test_validate_refuses_reclip_with_the_wrong_argument_shape(args):
    from autoclip import remote

    err = remote.validate({"id": "r1", "action": "reclip", "args": args})
    assert isinstance(err, str) and err.strip()


@pytest.mark.parametrize("action", ["restart_loop", "start_loop", "clean", "start_overlay", "status"])
def test_validate_refuses_arguments_on_actions_that_take_none(action):
    from autoclip import remote

    err = remote.validate({"id": "n1", "action": action, "args": ["; shutdown /s"]})
    assert isinstance(err, str) and err.strip()


@pytest.mark.parametrize("bad_id", [None, "", 5, ["x"], {"id": 1}])
def test_validate_refuses_a_command_without_a_usable_id(bad_id):
    from autoclip import remote

    err = remote.validate({"id": bad_id, "action": "status", "args": []})
    assert isinstance(err, str) and err.strip()
    err = remote.validate({"action": "status", "args": []})
    assert isinstance(err, str) and err.strip()


@pytest.mark.parametrize("junk", [None, "restart_loop", 5, ["restart_loop"], [], 1.5, True])
def test_validate_returns_error_text_for_something_that_is_not_a_command_and_never_raises(junk):
    from autoclip import remote

    err = remote.validate(junk)
    assert isinstance(err, str) and err.strip()


# ================================================================================================================
# the command file: refusal, order, once only
# ================================================================================================================
def test_refused_commands_never_reach_the_runner_and_are_reported_in_status(desk):
    desk.send(
        cmd("bad-action", "format_disk"),
        cmd("bad-sig", "unmute", "abcdef; rm -rf /"),
        cmd("bad-sig-nl", "unmute", "abcdef\n"),
        cmd("bad-campaign", "reclip", "cr-1"),
        cmd("bad-campaign-inj", "reclip", UUID + " && calc"),
        {"id": "bad-args-shape", "action": "unmute", "args": SIG},
        cmd("good", "clean"),
    )
    status = desk.tick()
    assert desk.runner.calls == [("clean", [])], "only the one valid command may reach the runner"
    text = dump(status)
    for refused in ("bad-action", "bad-sig", "bad-sig-nl", "bad-campaign", "bad-campaign-inj", "bad-args-shape"):
        assert refused in text, f"refused command {refused} is not reported in status"
    assert "good" in text


def test_a_refused_command_is_still_not_run_on_the_next_tick(desk):
    desk.send(cmd("bad", "unmute", "zz; whoami"), cmd("bad2", "wipe_everything"))
    desk.tick()
    desk.tick(now=NOW + timedelta(minutes=5))
    desk.tick(now=NOW + timedelta(minutes=10))
    assert desk.runner.calls == []


def test_commands_run_in_file_order(desk):
    desk.send(cmd("c3", "clean"), cmd("c1", "unmute", SIG), cmd("c2", "reclip", UUID), cmd("c4", "start_overlay"),
              cmd("c5", "restart_loop"))
    desk.tick()
    assert desk.runner.calls == [("clean", []), ("unmute", [SIG]), ("reclip", [UUID]), ("start_overlay", []),
                                 ("restart_loop", [])]


def test_each_id_runs_once_across_ticks(desk):
    desk.send(cmd("once-1", "clean"), cmd("once-2", "unmute", SIG))
    desk.tick()
    desk.tick(now=NOW + timedelta(minutes=5))
    desk.tick(now=NOW + timedelta(minutes=10))
    assert desk.runner.calls == [("clean", []), ("unmute", [SIG])]


def test_a_new_id_added_later_runs_and_the_old_one_does_not(desk):
    desk.send(cmd("one", "clean"))
    desk.tick()
    desk.send(cmd("one", "clean"), cmd("two", "unmute", SIG))
    desk.tick(now=NOW + timedelta(minutes=5))
    assert desk.runner.calls == [("clean", []), ("unmute", [SIG])]


def test_the_same_id_twice_in_one_file_runs_once(desk):
    desk.send(cmd("dup", "clean"), cmd("dup", "clean"))
    desk.tick()
    assert desk.runner.actions == ["clean"]


def test_an_id_runs_once_even_when_the_runner_said_it_failed(desk):
    desk.runner.results["clean"] = (False, "janitor exploded: disk busy")
    desk.send(cmd("flaky", "clean"))
    status = desk.tick()
    desk.tick(now=NOW + timedelta(minutes=5))
    assert desk.runner.actions == ["clean"]
    text = dump(status)
    assert "flaky" in text and "janitor exploded: disk busy" in text


def test_the_runner_result_text_and_id_are_in_the_status_of_the_tick_that_ran_them(desk):
    desk.runner.results["reclip"] = (True, "reclipped 2 clips marker-77")
    desk.send(cmd("rc-1", "reclip", UUID))
    status = desk.tick()
    text = dump(status)
    assert "rc-1" in text and "reclipped 2 clips marker-77" in text
    later = desk.tick(now=NOW + timedelta(minutes=5))
    assert "marker-77" not in dump(later), "results of commands run this tick only"


def test_ids_already_done_survive_a_fresh_process(desk):
    from autoclip import db, remote

    desk.send(cmd("persist-1", "clean"), cmd("persist-2", "unmute", SIG))
    desk.tick()
    assert desk.runner.actions == ["clean", "unmute"]

    # "fresh process": new module state, new db connection, new runner. Only files in the home survive.
    importlib.reload(remote)
    desk.patch_repos(desk.ops, desk.engine)
    desk.env.conn.close()
    desk.env.conn = db.connect(desk.env.cfg)
    desk.runner = Runner()
    desk.send(cmd("persist-1", "clean"), cmd("persist-2", "unmute", SIG), cmd("persist-3", "reclip", UUID))
    desk.tick(now=NOW + timedelta(hours=1))
    assert desk.runner.calls == [("reclip", [UUID])]


def test_done_file_records_the_id_the_result_and_the_time(desk):
    desk.runner.results["clean"] = (True, "swept 12 files marker-done")
    desk.send(cmd("done-1", "clean"))
    desk.tick()
    assert desk.done_file.exists(), "<home>/remote-done.json must exist after a command ran"
    text = desk.done_file.read_text(encoding="utf-8")
    json.loads(text)
    assert "done-1" in text
    assert "marker-done" in text, "the result is recorded"
    assert "2026-12-01" in text, "the time (from the injected now) is recorded"


def test_a_runner_that_raises_does_not_crash_the_tick_and_is_reported(desk):
    desk.runner.boom["clean"] = RuntimeError("janitor-went-boom-31337")
    desk.send(cmd("boom-1", "clean"))
    status = desk.tick()
    assert isinstance(status, dict)
    assert "boom-1" in dump(status)
    assert desk.status_file.exists()
    assert len(desk.publish.calls) == 1


def test_status_action_is_accepted_and_the_status_is_written(desk):
    desk.send(cmd("st-1", "status"))
    status = desk.tick()
    assert isinstance(status, dict) and desk.status_file.exists()
    assert desk.runner.actions in ([], ["status"]), "status is a no-op: it may be skipped or passed to the runner"


# ================================================================================================================
# malformed command files
# ================================================================================================================
@pytest.mark.parametrize("raw", [
    "{not json at all",
    "",
    "\x00\x01\x02 binary \xff",
    "[]",
    '"just a string"',
    "null",
    '{"commands": "clean"}',
    '{"commands": {"id": "x", "action": "clean"}}',
    '{"commands": [1, "two", null, ["three"]]}',
    '{"commands": [{"id": "only-id"}]}',
    '{"commands": [{"action": "clean"}]}',
    '{"nothing": []}',
], ids=["broken-json", "empty", "binary", "list", "string", "null", "commands-str", "commands-dict", "junk-entries",
        "no-action", "no-id", "no-commands-key"])
def test_a_malformed_command_file_does_not_crash_the_tick_runs_nothing_and_is_reported(desk, raw):
    desk.write_raw(raw)
    status = desk.tick()
    assert isinstance(status, dict)
    assert desk.runner.calls == []
    assert desk.status_file.exists() and len(desk.publish.calls) == 1
    reported = [v for v in values_of_key(status, "error") if v]
    assert reported, f"nothing reported as an error for {raw!r}"


def test_a_missing_command_file_is_not_an_error_and_status_is_still_written(desk):
    assert not desk.commands_path.exists()
    status = desk.tick()
    assert desk.runner.calls == []
    assert desk.status_file.exists()
    assert not [v for v in values_of_key(status, "error") if v]


def test_a_healthy_tick_with_no_commands_reports_no_errors(desk):
    desk.send()
    status = desk.tick()
    assert isinstance(status, dict)
    assert not [v for v in values_of_key(status, "error") if v]


# ================================================================================================================
# PAUSE
# ================================================================================================================
def test_pause_refuses_restart_loop_and_start_loop_but_lets_other_commands_run(desk):
    desk.env.touch_pause()
    desk.send(cmd("p-restart", "restart_loop"), cmd("p-start", "start_loop"), cmd("p-clean", "clean"),
              cmd("p-unmute", "unmute", SIG))
    status = desk.tick()
    assert desk.runner.calls == [("clean", []), ("unmute", [SIG])]
    text = dump(status)
    assert "p-restart" in text and "p-start" in text
    assert "paused by owner" in text


def test_without_pause_restart_loop_and_start_loop_reach_the_runner(desk):
    desk.send(cmd("g-restart", "restart_loop"), cmd("g-start", "start_loop"))
    desk.tick()
    assert desk.runner.actions == ["restart_loop", "start_loop"]


def test_pause_is_reported_in_status_and_its_absence_too(desk):
    clear = desk.tick()
    assert values_of_key(clear, "paused"), "status must say whether the desk is paused"
    assert not any(values_of_key(clear, "paused"))
    desk.env.touch_pause()
    paused = desk.tick(now=NOW + timedelta(minutes=5))
    assert any(v is True or v == "yes" or v == 1 for v in values_of_key(paused, "paused"))


def test_pause_stops_the_watchdog(desk):
    desk.env.touch_pause()
    desk.alive.pids = []
    desk.tick()
    desk.tick(now=NOW + timedelta(minutes=10))
    desk.tick(now=NOW + timedelta(hours=1))
    assert desk.starter.calls == 0


# ================================================================================================================
# watchdog
# ================================================================================================================
def test_watchdog_starts_a_dead_loop(desk):
    desk.alive.pids = []
    desk.tick()
    assert desk.starter.calls == 1


def test_watchdog_leaves_a_live_loop_alone(desk):
    desk.alive.pids = [4242, 4243]
    desk.tick()
    desk.tick(now=NOW + timedelta(minutes=10))
    assert desk.starter.calls == 0


def test_watchdog_starts_the_loop_at_most_once_per_five_minutes(desk):
    desk.alive.pids = []
    desk.tick(now=NOW)
    assert desk.starter.calls == 1
    desk.tick(now=NOW + timedelta(minutes=1))
    desk.tick(now=NOW + timedelta(minutes=2))
    desk.tick(now=NOW + timedelta(minutes=4))
    assert desk.starter.calls == 1, "the loop was started again inside five minutes"
    desk.tick(now=NOW + timedelta(minutes=6))
    assert desk.starter.calls == 2, "five minutes later the watchdog must try again"
    desk.tick(now=NOW + timedelta(minutes=8))
    assert desk.starter.calls == 2
    desk.tick(now=NOW + timedelta(minutes=12))
    assert desk.starter.calls == 3


def test_watchdog_off_in_settings_never_starts_the_loop(desk_no_watchdog):
    desk = desk_no_watchdog
    desk.alive.pids = []
    desk.tick()
    desk.tick(now=NOW + timedelta(minutes=10))
    desk.tick(now=NOW + timedelta(hours=2))
    assert desk.starter.calls == 0


def test_watchdog_is_on_when_settings_do_not_mention_it(desk):
    assert "watchdog" not in desk.env.cfg.settings
    desk.alive.pids = []
    desk.tick()
    assert desk.starter.calls == 1


def test_watchdog_explicitly_true_starts_a_dead_loop(make_env, tmp_path, monkeypatch):
    env = make_env()
    _reload_cfg(env, {"watchdog": True})
    desk = Desk(env, tmp_path, monkeypatch)
    desk.alive.pids = []
    desk.tick()
    assert desk.starter.calls == 1


def test_the_loop_coming_back_by_itself_stops_the_watchdog(desk):
    desk.alive.pids = []
    desk.tick(now=NOW)
    assert desk.starter.calls == 1
    desk.alive.pids = [9001]
    desk.tick(now=NOW + timedelta(minutes=10))
    desk.tick(now=NOW + timedelta(minutes=20))
    assert desk.starter.calls == 1


def test_the_loop_state_is_reported_in_status_dead_and_alive(desk):
    desk.alive.pids = []
    dead = desk.tick(now=NOW)
    assert values_of_key(dead, "alive"), "status must say whether the loop is alive"
    assert not any(values_of_key(dead, "alive"))
    desk.alive.pids = [4242]
    alive = desk.tick(now=NOW + timedelta(minutes=10))
    assert any(values_of_key(alive, "alive"))
    assert values_of_key(alive, "pid"), "status must carry the loop pids"


# ================================================================================================================
# pull
# ================================================================================================================
def test_tick_pulls_the_ops_repo_fast_forward_only_and_nothing_else_that_writes(desk):
    desk.tick()
    ops = str(desk.ops.resolve())
    pulls = [a for a, cwd in desk.git.calls if cwd == ops and "pull" in a]
    assert pulls, "the tick must pull the ops repo"
    assert all("--ff-only" in a for a in pulls)
    assert not (desk.git.subcommands() & {"push", "reset", "checkout", "clean", "merge", "rebase", "commit", "add",
                                          "stash", "switch", "restore"}), desk.git.subcommands()


def test_a_failed_pull_is_reported_and_the_tick_still_runs_commands_and_writes_status(desk):
    desk.git.repo(desk.ops, "1" * 40, pull=(1, "", "fatal: Not possible to fast-forward, aborting."))
    desk.send(cmd("after-pull-fail", "clean"))
    status = desk.tick()
    assert desk.runner.actions == ["clean"], "commands already on disk still run when the pull fails"
    reported = " ".join(str(v) for v in values_of_key(status, "error") if v)
    assert reported, "the pull failure is not in the errors"
    assert "pull" in reported.lower() or "fast-forward" in reported.lower()
    assert desk.status_file.exists()
    assert len(desk.publish.calls) == 1


def test_a_pull_that_raises_does_not_crash_the_tick(desk):
    def exploding_git(args, cwd):
        raise OSError("git is not installed on this machine")

    desk.send(cmd("g1", "clean"))
    status = desk.tick(git=exploding_git)
    assert isinstance(status, dict)
    assert desk.status_file.exists()
    assert [v for v in values_of_key(status, "error") if v]


def test_head_shas_are_in_the_status(desk):
    desk.git.set_head(desk.ops, "a1b2c3d" + "0" * 33)
    desk.git.set_head(desk.engine, "e5f6a7b" + "9" * 33)
    status = desk.tick()
    ops_leaves = " ".join(str(x) for x in leaves_under(status, "ops"))
    engine_leaves = " ".join(str(x) for x in leaves_under(status, "engine"))
    assert "a1b2c3d" in ops_leaves and "e5f6a7b" not in ops_leaves
    assert "e5f6a7b" in engine_leaves and "a1b2c3d" not in engine_leaves


# ================================================================================================================
# end to end with real git in tmp_path
# ================================================================================================================
def test_real_git_commands_pushed_by_the_owner_arrive_run_once_and_leave_the_repo_clean(make_env, tmp_path,
                                                                                         monkeypatch):
    env = make_env()
    ops = World(tmp_path, "ops")
    eng = World(tmp_path, "eng")
    desk = Desk(env, tmp_path, monkeypatch)
    desk.patch_repos(ops.repo, eng.repo)
    git = guarded_git(tmp_path)

    first = ops.push_commands([cmd("real-1", "unmute", SIG)])
    status = desk.tick(git=git)
    assert desk.runner.calls == [("unmute", [SIG])]
    assert ops.head() == first, "the tick must fast-forward the ops repo"
    assert first[:7] in " ".join(str(x) for x in leaves_under(status, "ops"))
    assert eng.head()[:7] in " ".join(str(x) for x in leaves_under(status, "engine"))
    assert ops.porcelain().strip() == "", "the tick must leave the ops working tree clean"

    desk.tick(git=git, now=NOW + timedelta(minutes=5))
    assert desk.runner.calls == [("unmute", [SIG])], "the same id must not run twice"

    second = ops.push_commands([cmd("real-1", "unmute", SIG), cmd("real-2", "clean")])
    status = desk.tick(git=git, now=NOW + timedelta(minutes=10))
    assert desk.runner.calls == [("unmute", [SIG]), ("clean", [])]
    assert ops.head() == second
    assert ops.porcelain().strip() == ""


def test_real_git_a_diverged_ops_repo_cannot_fast_forward_and_is_reported(make_env, tmp_path, monkeypatch):
    env = make_env()
    ops = World(tmp_path, "ops")
    eng = World(tmp_path, "eng")
    desk = Desk(env, tmp_path, monkeypatch)
    desk.patch_repos(ops.repo, eng.repo)
    git = guarded_git(tmp_path)

    ops.push_commands([cmd("up-1", "clean")])
    (ops.repo / "local.txt").write_text("local only\n")
    g(ops.repo, "add", "local.txt")
    g(ops.repo, "commit", "-q", "-m", "local divergence")
    local_head = ops.head()

    status = desk.tick(git=git)
    assert ops.head() == local_head, "a failed fast-forward must not rewrite the local branch"
    assert [v for v in values_of_key(status, "error") if v]
    assert desk.status_file.exists()
    assert desk.runner.calls == [], "the new commands never arrived, so none can run"


# ================================================================================================================
# auto-unmute
# ================================================================================================================
def test_auto_unmute_when_the_ops_head_changes(desk):
    desk.mute(age=timedelta(hours=1))
    desk.tick(now=NOW)
    assert desk.status_of() == "needs_owner", "nothing changed yet, one hour into the mute"
    desk.git.set_head(desk.ops, "9" * 40)
    desk.tick(now=NOW + timedelta(minutes=10))
    assert desk.status_of() == "open"
    assert sig_row(desk.env.conn, SIG)["muted_at"] is None


def test_auto_unmute_when_the_engine_head_changes(desk):
    desk.mute(age=timedelta(hours=1))
    desk.tick(now=NOW)
    assert desk.status_of() == "needs_owner"
    desk.git.set_head(desk.engine, "8" * 40)
    desk.tick(now=NOW + timedelta(minutes=10))
    assert desk.status_of() == "open"


def test_head_change_that_happened_before_the_mute_does_not_unmute(desk):
    desk.git.set_head(desk.ops, "5" * 40)
    desk.mute(age=timedelta(minutes=30))
    desk.tick(now=NOW)
    desk.tick(now=NOW + timedelta(minutes=10))
    desk.tick(now=NOW + timedelta(minutes=20))
    assert desk.status_of() == "needs_owner", "the head recorded at mute time is the baseline"


def test_no_auto_unmute_before_six_hours_without_a_head_change(desk):
    desk.mute(age=timedelta(minutes=10))
    desk.tick(now=NOW)
    desk.tick(now=NOW + timedelta(hours=2))
    desk.tick(now=NOW + timedelta(hours=5))
    assert desk.status_of() == "needs_owner", "5 h 10 min into the mute is too early"


def test_auto_unmute_after_six_hours_without_any_head_change(desk):
    desk.mute(age=timedelta(minutes=10))
    desk.tick(now=NOW)
    desk.tick(now=NOW + timedelta(hours=5))
    assert desk.status_of() == "needs_owner"
    desk.tick(now=NOW + timedelta(hours=6))
    assert desk.status_of() == "open", "6 h 10 min into the mute"


def test_auto_unmute_on_the_first_tick_that_sees_an_old_mute(desk):
    desk.mute(age=timedelta(hours=7))
    desk.tick(now=NOW)
    assert desk.status_of() == "open"


def test_auto_unmute_touches_only_the_lane_with_needs_owner(desk):
    desk.mute(SIG, LANE_A, age=timedelta(hours=7))
    desk.mute(SIG_B, LANE_B, age=timedelta(hours=7), status="open")
    desk.tick(now=NOW)
    assert desk.status_of(SIG) == "open"
    assert desk.status_of(SIG_B) == "open"


@pytest.mark.parametrize("status", ["fixing", "ready", "promoted"])
def test_a_lane_whose_fix_is_in_progress_or_waiting_is_not_auto_unmuted(desk, status):
    desk.mute(age=timedelta(hours=9), status=status)
    desk.git.set_head(desk.ops, "7" * 40)
    desk.tick(now=NOW)
    desk.git.set_head(desk.ops, "6" * 40)
    desk.tick(now=NOW + timedelta(minutes=10))
    assert desk.status_of() == status


def test_a_muted_lane_is_listed_in_status_until_it_is_unmuted(desk):
    desk.mute(age=timedelta(hours=1))
    before = desk.tick(now=NOW)
    listed = " ".join(str(x) for x in leaves_under(before, "muted"))
    assert SIG[:6] in listed or LANE_A in listed
    desk.git.set_head(desk.ops, "4" * 40)
    after = desk.tick(now=NOW + timedelta(minutes=10))
    assert desk.status_of() == "open"
    listed_after = " ".join(str(x) for x in leaves_under(after, "muted"))
    assert SIG not in listed_after and LANE_A not in listed_after


def test_auto_unmute_is_capped_at_three_per_signature_per_24_hours_and_status_says_so(desk):
    statuses = []
    for i in range(4):
        now = NOW + timedelta(minutes=30 * i)
        desk.mute(SIG, LANE_A, age=timedelta(hours=7), now=now)
        statuses.append(desk.tick(now=now))
        if i < 3:
            assert desk.status_of(SIG) == "open", f"auto-unmute number {i + 1} must go through"
    assert desk.status_of(SIG) == "needs_owner", "the fourth auto-unmute inside 24 h must be refused"
    assert SIG[:6] in dump(statuses[3]), "status must name the signature that was left muted"
    stated = [x for x in leaves(statuses[3]) if isinstance(x, str) and re.search(r"\bcap\b|limit|3 per|24 ?h", x, re.I)]
    assert stated, "status must say the auto-unmute cap was reached"


def test_the_auto_unmute_cap_is_per_signature(desk):
    for i in range(3):
        now = NOW + timedelta(minutes=30 * i)
        desk.mute(SIG, LANE_A, age=timedelta(hours=7), now=now)
        desk.tick(now=now)
        assert desk.status_of(SIG) == "open"
    now = NOW + timedelta(hours=2)
    desk.mute(SIG, LANE_A, age=timedelta(hours=7), now=now)
    desk.mute(SIG_B, LANE_B, age=timedelta(hours=7), now=now)
    desk.tick(now=now)
    assert desk.status_of(SIG) == "needs_owner", "SIG used up its three"
    assert desk.status_of(SIG_B) == "open", "SIG_B has not used any"


def test_the_auto_unmute_cap_window_rolls_after_24_hours(desk):
    for i in range(3):
        now = NOW + timedelta(minutes=30 * i)
        desk.mute(SIG, LANE_A, age=timedelta(hours=7), now=now)
        desk.tick(now=now)
    now = NOW + timedelta(hours=3)
    desk.mute(SIG, LANE_A, age=timedelta(hours=7), now=now)
    desk.tick(now=now)
    assert desk.status_of(SIG) == "needs_owner"
    later = NOW + timedelta(hours=26)
    desk.mute(SIG, LANE_A, age=timedelta(hours=7), now=later)
    desk.tick(now=later)
    assert desk.status_of(SIG) == "open", "the unmutes from 26 hours ago no longer count"


def test_the_cap_survives_a_fresh_process(desk):
    from autoclip import db, remote

    for i in range(3):
        now = NOW + timedelta(minutes=30 * i)
        desk.mute(SIG, LANE_A, age=timedelta(hours=7), now=now)
        desk.tick(now=now)
    importlib.reload(remote)
    desk.patch_repos(desk.ops, desk.engine)
    desk.env.conn.close()
    desk.env.conn = db.connect(desk.env.cfg)
    now = NOW + timedelta(hours=2)
    desk.mute(SIG, LANE_A, age=timedelta(hours=7), now=now)
    desk.tick(now=now)
    assert desk.status_of(SIG) == "needs_owner"


# ================================================================================================================
# status content
# ================================================================================================================
def seed_world(desk):
    env = desk.env
    env.seed.campaign(make_campaign(id="cr-1"))
    env.seed.post("ig1", NOW - timedelta(hours=1), key="p1")
    env.seed.post("ig1", NOW - timedelta(minutes=30), key="p2")
    env.seed.post("ig2", NOW - timedelta(minutes=20), key="p3")
    env.seed.post("ig1", NOW - timedelta(days=3), key="old")


def test_status_has_the_time_of_the_tick(desk):
    from datetime import datetime

    status = desk.tick(now=NOW)
    times = [v for v in values_of_key(status, "time") if isinstance(v, str)]
    assert times, "status needs a time"
    parsed = [datetime.fromisoformat(t.replace("Z", "+00:00")) for t in times if t[:4] == "2026"]
    assert any(abs((p - NOW).total_seconds()) < 5 for p in parsed)


def _has_key(status: dict, *alternatives: str) -> bool:
    return any(any(alt in k for alt in alternatives) for path, _ in walk(status) for k in path)


@pytest.mark.parametrize("alternatives", [
    ("time",), ("ops",), ("engine",), ("alive",), ("pid",), ("paused",), ("muted",), ("post",), ("ready",),
    ("blocked",), ("free",), ("event",), ("result", "command"), ("error",),
], ids=lambda a: a[0])
def test_status_has_every_listed_field(desk, alternatives):
    status = desk.tick()
    assert _has_key(status, *alternatives), f"status has nothing named like {alternatives}: {sorted(status)}"


def test_status_is_json_and_the_file_matches_what_tick_returns(desk):
    status = desk.tick()
    from_file = json.loads(desk.status_file.read_text(encoding="utf-8"))
    assert isinstance(status, dict) and isinstance(from_file, dict)
    assert set(from_file) == set(status)
    assert from_file == json.loads(json.dumps(status, default=str))


def test_status_is_published_once_per_tick_and_written_to_the_home(desk):
    desk.tick()
    assert len(desk.publish.calls) == 1
    assert desk.status_file.exists()
    desk.tick(now=NOW + timedelta(minutes=5))
    assert len(desk.publish.calls) == 2


def test_status_counts_posts_today_per_account(desk):
    seed_world(desk)
    status = desk.tick()
    assert posts_for(status, "ig1") == 2, "ig1 posted twice today (and once three days ago)"
    assert posts_for(status, "ig2") == 1


def test_status_counts_ready_clips(desk):
    env = desk.env
    env.seed.campaign(make_campaign(id="cr-1"))
    for i in range(3):
        env.seed.clip("cr-1", f"/tmp/autoclip-remote-ready-{i}.mp4")
    status = desk.tick()
    ready = leaves_under(status, "ready")
    assert 3 in [x for x in ready if isinstance(x, int) and not isinstance(x, bool)]
    assert [n for p, n in walk(status) if any("blocked" in k for k in p)] != [], "blocked clip count is in status"


def test_status_reports_free_gb_per_data_drive(desk):
    status = desk.tick()
    numbers = [x for x in leaves_under(status, "free") if isinstance(x, (int, float)) and not isinstance(x, bool)]
    assert numbers, "free space is missing"
    assert any(900 <= x <= 1100 for x in numbers), f"a 1 TB free disk should read about 1000 GB, got {numbers}"


def _plant_events(desk, count: int) -> None:
    cfg = desk.env.cfg
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    base = NOW - timedelta(hours=5)
    lines = []
    for i in range(1, count + 1):
        lines.append(json.dumps({"ts": (base + timedelta(minutes=i)).isoformat(), "stage": "loop", "level": "info",
                                 "msg": f"logevt-{i:04d}"}))
    (cfg.logs_dir / "loop.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    for i in range(1, count + 1):
        desk.env.seed.event("ig1", base + timedelta(minutes=i), "info", f"accevt-{i:04d}")


def test_status_carries_only_the_last_30_loop_events(desk):
    _plant_events(desk, 45)
    status = desk.tick()
    text = dump(status)
    tokens = set(re.findall(r"(?:log|acc)evt-\d{4}", text))
    assert 25 <= len(tokens) <= 30, f"expected the last 30 events, found {len(tokens)}"
    assert "logevt-0045" in tokens or "accevt-0045" in tokens, "the newest event must be included"
    assert "logevt-0001" not in tokens and "accevt-0001" not in tokens, "the oldest events must be cut"


def test_status_events_pass_through_redaction_and_never_leak_planted_secrets(desk):
    cfg = desk.env.cfg
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    leaky = [
        {"ts": "2026-12-01T11:58:00+00:00", "stage": "post", "level": "info", "msg": "opening composer",
         "sessionid": LEAK_SESSION},
        {"ts": "2026-12-01T11:58:20+00:00", "stage": "post", "level": "warn", "msg": "request",
         "csrftoken": LEAK_CSRF, "authorization": f"Bearer {LEAK_BEARER}"},
        {"ts": "2026-12-01T11:58:40+00:00", "stage": "post", "level": "error", "msg": "login failed",
         "password": LEAK_PASSWORD},
    ]
    (cfg.logs_dir / "post.jsonl").write_text("\n".join(json.dumps(x) for x in leaky) + "\n", encoding="utf-8")
    desk.env.seed.event("ig1", NOW - timedelta(minutes=5), "challenge",
                        f"Cookie: sessionid={LEAK_SESSION}; csrftoken={LEAK_CSRF} accevent-marker")
    status = desk.tick()
    text = dump(status)
    on_disk = desk.status_file.read_text(encoding="utf-8")
    handed_to_publish = repr(desk.publish.calls)
    for secret in LEAKS:
        assert secret not in text, f"{secret} leaked into the returned status"
        assert secret not in on_disk, f"{secret} leaked into remote-status.json"
        assert secret not in handed_to_publish, f"{secret} leaked into what was published"
    assert "opening composer" in text or "accevent-marker" in text, "the events themselves must still be reported"


def test_status_never_contains_accounts_yaml_content(make_env, tmp_path, monkeypatch):
    accounts = [
        {"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": "2026-11-01T00:00:00+00:00",
         "proxy": f"http://user:{ACCOUNTS_YAML_SECRET}@proxy.invalid:8080", "login_email": "private.owner@example.invalid"},
    ]
    env = make_env(accounts=accounts)
    raw = (env.home / "accounts.yaml").read_text(encoding="utf-8")
    assert ACCOUNTS_YAML_SECRET in raw
    desk = Desk(env, tmp_path, monkeypatch)
    env.seed.campaign(make_campaign(id="cr-1"))
    env.seed.post("ig1", NOW - timedelta(minutes=10), key="p1")
    desk.send(cmd("y1", "clean"))
    status = desk.tick()
    for blob in (dump(status), desk.status_file.read_text(encoding="utf-8"), repr(desk.publish.calls)):
        assert ACCOUNTS_YAML_SECRET not in blob
        assert "private.owner@example.invalid" not in blob
        assert "proxy.invalid" not in blob


def test_status_never_contains_raw_console_logs(desk):
    cfg = desk.env.cfg
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    (cfg.logs_dir / "console.log").write_text("RAW-CONSOLE-LINE-ALPHA token=ConsoleTokenOne99\n", encoding="utf-8")
    (cfg.logs_dir / "console.txt").write_text("RAW-CONSOLE-LINE-BETA\n", encoding="utf-8")
    status = desk.tick()
    text = dump(status)
    assert "RAW-CONSOLE-LINE" not in text and "ConsoleTokenOne99" not in text


# ================================================================================================================
# publishing
# ================================================================================================================
def test_a_publish_that_raises_does_not_crash_the_tick_and_the_local_status_is_still_written(desk):
    desk.publish.error = RuntimeError("push to pc-status failed: no network")
    desk.send(cmd("pub-1", "clean"))
    status = desk.tick()
    assert isinstance(status, dict)
    assert desk.status_file.exists()
    assert json.loads(desk.status_file.read_text())
    assert desk.runner.actions == ["clean"]
    desk.tick(now=NOW + timedelta(minutes=5))
    assert desk.runner.actions == ["clean"], "a failed publish must not make the command run again"


def test_a_publish_that_raises_is_not_fatal_for_the_watchdog_either(desk):
    desk.publish.error = OSError("remote hung up")
    desk.alive.pids = []
    desk.tick()
    assert desk.starter.calls == 1


def test_the_status_is_written_before_it_is_published(desk):
    seen = {}

    def publish(*a, **k):
        seen["exists"] = desk.status_file.exists()
        return None

    desk.tick(publish=publish)
    assert seen.get("exists") is True


def test_tick_returns_the_status_dict_with_now_defaulting_to_the_real_clock(desk):
    from autoclip import remote

    status = remote.tick(desk.env.conn, desk.env.cfg, git=desk.git, runner=desk.runner, loop_alive=desk.alive,
                         start_loop=desk.starter, publish=desk.publish)
    assert isinstance(status, dict) and status
