"""Remote desk: the owner's Mac asks the Windows PC to do a fixed set of things, and reads its status, through the
private ops git repo. No Claude session is involved.

Mac side: `autoclip remote send <action> [args]` appends a command to `autoclip/remote/commands.json` (the owner
commits and pushes it); `autoclip remote status` fetches the `pc-status` branch and prints a summary.

PC side: the scheduled task `autoclip-remote` runs `autoclip remote tick` every 5 minutes. A tick
  1. pulls the ops repo (`git pull --ff-only`),
  2. runs the commands it has not run before, ONLY from the allowlist ALLOWED_ACTIONS, each id at most once ever
     (record: <home>/remote-done.json). Arguments are validated against fixed patterns and are only ever passed as
     list items to a process or to a function, never to a shell,
  3. restarts the loop when no loop process is alive (watchdog, at most once per 5 minutes, never while PAUSE exists),
  4. unmutes lanes stuck at needs_owner when new code arrived or 6 hours passed (at most 3 times per sig per 24 h),
  5. writes <home>/remote-status.json and force-pushes it as the single file status.json of the orphan branch
     `pc-status` (a push failure is only logged).

Every OS call sits behind an injectable function (git runner, process list, kill, start, run command), so the logic
runs on any machine. The status holds no secrets: only counts, ids, times and log events that went through the
fixer's redaction. It never holds accounts.yaml content or raw console logs.
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from . import appdata, approval_policy, campaignlogo, db, payout, postquality, reach, selfupdate, thumbnail_publish, thumbnails
from .config import Config, iso, log_event

STAGE = "remote"
STATUS_BRANCH = "pc-status"
STATUS_FILE = "status.json"
LOOP_TASK = "autoclip-loop"
BOT_STOPPED_FILE = "bot-stopped"
DEFAULT_OVERLAY_EXE = ""

ALLOWED_ACTIONS = frozenset({"restart_loop", "start_loop", "unmute", "reclip", "clean", "start_overlay", "status",
                             "resume_account"})

SIG_RE = re.compile(r"[0-9a-f]{6,40}")
ACCOUNT_KEY_RE = re.compile(r"[A-Za-z0-9_:-]{1,64}")
MARKETPLACE_KEY = "marketplace:contentrewards"
MARKETPLACE_KEYS = ("marketplace:contentrewards", "marketplace:clipster")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_ARG_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "restart_loop": (), "start_loop": (), "clean": (), "start_overlay": (), "status": (),
    "unmute": (SIG_RE,), "reclip": (UUID_RE,), "resume_account": (ACCOUNT_KEY_RE,),
}
_ID_BAD = re.compile(r"[\x00-\x1f\x7f]")
MAX_ID = 200
MAX_NEW_PER_TICK = 50

# The loop process match of scripts/windows/update-restart.ps1, plus the `loop-worker` child the supervisor starts.
LOOP_CMD_RE = re.compile(r'autoclip(\.exe)?"?\s+loop(-worker)?(\s|$)')

WATCHDOG_EVERY_S = 300.0
WATCHDOG_KEY = "remote:watchdog_last"
AUTO_UNMUTE_AFTER_H = 6.0
AUTO_UNMUTE_MAX = 3
AUTO_UNMUTE_WINDOW_H = 24.0
EVENT_COUNT = 30
EVENT_FIELD_MAX = 300
MAX_CAMPAIGNS = 40
MIN_PER_SOURCE = 6
RECENT_POSTS = 15
SETTLE_S = 2.0
CMD_TIMEOUT_S = 300.0

COMMANDS_REL = ("autoclip", "remote", "commands.json")


# ---- small helpers ------------------------------------------------------------------------------------------

def ops_root() -> Path:
    return selfupdate.ops_root()


def commands_path() -> Path:
    return ops_root().joinpath(*COMMANDS_REL)


def done_path(cfg: Config) -> Path:
    return cfg.home / "remote-done.json"


def status_path(cfg: Config) -> Path:
    return cfg.home / "remote-status.json"


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _parse_time(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        return _aware(datetime.fromisoformat(str(v).strip().replace("Z", "+00:00")))
    except ValueError:
        return None


def _clean(text: Any, limit: int = 400) -> str:
    """Free text for the status: redacted like the fixer bundle, no control characters, no dashes the house rules ban."""
    from . import selfheal

    s = str(text if text is not None else "")
    try:
        s = selfheal.display_text(selfheal.redact(s))
    except Exception:  # noqa: BLE001
        s = selfheal.display_text(s)
    return " ".join(s.split())[:limit]



_UUID = r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}"
_ID_SHAPE = re.compile(
    rf"(?:(?:cr|clipster|vyro)-)?{_UUID}|[0-9a-f]{{12}}|(?:promotefun|tryshoot|clipping)-[0-9a-f]{{24}}"
    rf"|(?:clipster|vyro)-[A-Za-z0-9]{{1,30}}(?:-[A-Za-z0-9]{{1,30}}){{1,20}}")
_LONG_ID_PART = re.compile(r"[^\W_]{31,}")
_REF_SHAPE = re.compile(
    rf"cr:{_UUID}|https://(?:www\.)?contentrewards\.com/c/campaigns/{_UUID}#post=https://(?:www\.)?"
    r"(?:youtube\.com/shorts/[\w-]{11}|youtube\.com/watch\?v=[\w-]{11}|youtu\.be/[\w-]{11}"
    r"|instagram\.com/(?:reel|p)/[\w-]{5,15}/?|tiktok\.com/@[\w.]{1,30}/video/\d{1,25}/?)", re.ASCII)


def _id(value: Any) -> str:
    """AD19: a campaign's id as it is when it has the shape of one (the redaction takes it for a token)."""
    s = str(value)
    if _ID_SHAPE.fullmatch(s):
        return s
    s = appdata._HOME_PATH.sub("<home>", _clean(s, max(len(s), 80)))
    return _LONG_ID_PART.sub("<token>", s)[:80]


def _ref(value: Any, limit: int = 200) -> str:
    """AD19: a submission reference as it is when it is a campaign page plus our post's address."""
    s = str(value or "")
    return s if len(s) <= limit and _REF_SHAPE.fullmatch(s) else _clean(value, limit)


def _setting(cfg: Config, name: str, default: Any) -> Any:
    raw = getattr(cfg, "settings", None) or {}
    if isinstance(raw, dict) and name in raw:
        return raw[name]
    return getattr(cfg, name, default)


def _truthy(v: Any, default: bool = True) -> bool:
    if isinstance(v, bool):
        return v
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v).strip().lower()
    if s in ("0", "false", "no", "off", "n"):
        return False
    if s in ("1", "true", "yes", "on", "y"):
        return True
    return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _ok_text(res: Any, default_ok: bool = True) -> tuple[bool, str]:
    """Normalize what an injected function returned: (ok, text), a bool, a string or None."""
    if isinstance(res, tuple) and len(res) >= 2:
        return bool(res[0]), str(res[1])
    if isinstance(res, tuple) and len(res) == 1:
        return bool(res[0]), ""
    if isinstance(res, bool):
        return res, ""
    if isinstance(res, str):
        return default_ok, res
    return default_ok, ""


def _pids(res: Any) -> tuple[bool, list[int]]:
    """Normalize loop_alive(): a list of pids, or a plain bool."""
    if isinstance(res, (list, tuple, set, frozenset)):
        pids = sorted({int(p) for p in res if isinstance(p, int) or (isinstance(p, str) and p.isdigit())})
        return bool(res), pids
    return bool(res), []


# ---- command validation -------------------------------------------------------------------------------------

def validate(cmd: Any) -> str | None:
    """None when `cmd` is an allowed command with valid arguments, else the reason it is refused."""
    if not isinstance(cmd, dict):
        return "a command must be an object"
    cid = cmd.get("id")
    if not isinstance(cid, str) or not cid.strip():
        return "missing id"
    if len(cid) > MAX_ID or _ID_BAD.search(cid):
        return "bad id"
    action = cmd.get("action")
    if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
        return f"action not allowed: {_clean(action, 40)}"
    args = cmd.get("args", [])
    if args is None:
        args = []
    if not isinstance(args, list) or any(not isinstance(a, str) for a in args):
        return "args must be a list of strings"
    pats = _ARG_PATTERNS[action]
    if len(args) != len(pats):
        return f"{action} takes {len(pats)} argument(s), got {len(args)}"
    for a, pat in zip(args, pats):
        if not pat.fullmatch(a):
            return f"bad argument for {action}"
    return None


# ---- OS layer (every function here is replaceable; tests never reach the real ones) --------------------------

def list_processes() -> list[tuple[int, str]]:
    """(pid, command line) of every process that has a command line. Windows: one fixed PowerShell script. Elsewhere:
    `ps`. Never raises."""
    try:
        if sys.platform == "win32":
            script = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
                      "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine } | ForEach-Object "
                      "{ \"$($_.ProcessId)`t$($_.CommandLine -replace '[\\r\\n]+',' ')\" }")
            argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]
        else:
            argv = ["ps", "-eo", "pid=,args="]
        cp = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    out: list[tuple[int, str]] = []
    for line in (cp.stdout or "").splitlines():
        m = re.match(r"\s*(\d+)[\t ]+(.*)$", line)
        if m:
            out.append((int(m.group(1)), m.group(2)))
    return out


def is_loop_cmdline(cmdline: str) -> bool:
    """The same match as update-restart.ps1 (`autoclip loop`, now also the `loop-worker` child), never `fixes ...`."""
    return bool(LOOP_CMD_RE.search(cmdline or "")) and "fixes" not in cmdline


def find_loop_pids(procs: Callable[[], list[tuple[int, str]]] | None = None) -> list[int]:
    me = os.getpid()
    return sorted(p for p, cmd in (procs or list_processes)() if p != me and is_loop_cmdline(cmd))


def kill_tree(pid: int) -> tuple[bool, str]:
    """Stop one process and its children. Windows: taskkill /T /F. Elsewhere: SIGTERM."""
    pid = int(pid)
    try:
        if sys.platform == "win32":
            cp = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, encoding="oem",
                                timeout=60, errors="replace")
            return cp.returncode == 0, (cp.stdout or cp.stderr or "").strip()[:200]
        os.kill(pid, 15)
        return True, "terminated"
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)[:200]


def _schtasks(args: Sequence[str]) -> tuple[bool, str]:
    if sys.platform != "win32":
        return False, "no scheduled tasks on this system"
    try:
        cp = subprocess.run(["schtasks", *args], capture_output=True, encoding="oem", timeout=60, errors="replace")
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)[:200]
    return cp.returncode == 0, (cp.stdout or cp.stderr or "").strip()[:200]


def default_stop_loop(pids: Sequence[int]) -> str:
    """End the scheduled task, then stop each given loop process tree (the update-restart.ps1 way)."""
    notes: list[str] = []
    if sys.platform == "win32":
        ok, text = _schtasks(["/End", "/TN", LOOP_TASK])
        notes.append(f"task end {'ok' if ok else 'skipped'}")
    for pid in pids:
        ok, _ = kill_tree(pid)
        notes.append(f"pid {pid} {'stopped' if ok else 'not stopped'}")
    return ", ".join(notes) or "nothing to stop"


def default_start_loop() -> tuple[bool, str]:
    """Start the scheduled task autoclip-loop."""
    ok, text = _schtasks(["/Run", "/TN", LOOP_TASK])
    return ok, ("started task " + LOOP_TASK) if ok else f"could not start task {LOOP_TASK}: {text}"


_WATCHED_TASKS = {"loop": LOOP_TASK, "fixer": "autoclip-fixer"}  # the only tasks the tick may restart


def _stop_task(name: str, pids: Sequence[int]) -> str:
    if name == "loop":
        return default_stop_loop(pids)
    _schtasks(["/End", "/TN", _WATCHED_TASKS[name]])
    for pid in pids:
        kill_tree(pid)
    return "stopped"


def _start_task(name: str) -> tuple[bool, str]:
    if name == "loop":
        return default_start_loop()
    ok, text = _schtasks(["/Run", "/TN", _WATCHED_TASKS[name]])
    return ok, f"started task {_WATCHED_TASKS[name]}" if ok else text


def default_run_cmd(argv: Sequence[str], cwd: Path, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    return selfupdate._run(list(argv), Path(cwd), CMD_TIMEOUT_S, env)


def default_start_overlay(exe: str) -> tuple[bool, str]:
    p = Path(exe)
    if not p.is_file():
        return False, f"overlay not found at {exe}"
    try:
        flags = 0
        if sys.platform == "win32":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen([str(p)], cwd=str(p.parent), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=flags)
    except OSError as e:
        return False, f"could not start overlay: {e}"
    return True, "overlay started"


# ---- the default runner ---------------------------------------------------------------------------------------

def make_runner(conn: Any, cfg: Config, *, loop_alive: Callable[[], Any] | None = None,
                start_loop: Callable[[], Any] | None = None, stop_loop: Callable[[Sequence[int]], Any] | None = None,
                sleep: Callable[[float], None] = time.sleep, run_cmd: Callable | None = None,
                processes: Callable[[], list[tuple[int, str]]] | None = None,
                start_overlay: Callable[[str], Any] | None = None,
                now: datetime | None = None) -> Callable[[str, list[str]], tuple[bool, str]]:
    """The real `runner(action, args) -> (ok, text)`. Only the allowlisted actions exist here; anything else is
    refused. Unmute and clean run in this process; reclip runs the CLI as a child with an argument list."""
    alive_fn = loop_alive or (lambda: find_loop_pids(processes))
    start_fn = start_loop or default_start_loop
    stop_fn = stop_loop or default_stop_loop
    run = run_cmd or default_run_cmd
    ovl = start_overlay or default_start_overlay

    def start() -> tuple[bool, str]:
        try:
            return _ok_text(start_fn())
        except Exception as e:  # noqa: BLE001
            return False, f"start failed: {e!r}"

    def a_restart(args: list[str]) -> tuple[bool, str]:
        _, pids = _pids(alive_fn())
        stopped = stop_fn(pids)
        sleep(SETTLE_S)
        ok, text = start()
        return ok, f"stopped {len(pids)} process(es) ({stopped}); {text}"

    def a_start(args: list[str]) -> tuple[bool, str]:
        alive, pids = _pids(alive_fn())
        if alive:
            return True, "loop already running" + (f" (pids {', '.join(map(str, pids))})" if pids else "")
        return start()

    def a_unmute(args: list[str]) -> tuple[bool, str]:
        from . import selfheal

        try:
            sig = selfheal.resolve_sig(conn, args[0])
        except (KeyError, ValueError) as e:
            return False, _clean(e.args[0] if e.args else e)
        selfheal.unmute(conn, sig)
        return True, f"unmuted {sig}"

    def a_resume_account(args: list[str]) -> tuple[bool, str]:
        key = args[0]
        if key not in MARKETPLACE_KEYS and cfg.account(key) is None:
            return False, f"unknown account {_clean(key, 80)}"
        hours = float(getattr(cfg, "block_hours", 48.0) or 48.0)
        at = _aware(now or datetime.now(timezone.utc))
        if db.blocked_until(conn, key, hours, now=at) is None:
            return True, "not stopped"
        db.record_event(conn, key, "resumed", "owner cleared it by hand (remote command resume_account)", ts=at)
        log_event(cfg, STAGE, "info", "account resumed by remote command", account_id=key)
        return True, f"resumed {key}: it may post again, at half volume for a week"

    def a_reclip(args: list[str]) -> tuple[bool, str]:
        alive, pids = _pids(alive_fn())
        was_running = alive
        if alive:
            stop_fn(pids)
            sleep(SETTLE_S)
        env = dict(os.environ)
        env["AUTOCLIP_HOME"] = str(cfg.home)
        rc, out, err = run([sys.executable, "-m", "autoclip", "reclip", args[0]], selfupdate.ops_autoclip_dir(), env)
        text = _clean(selfupdate._first_line(err, out) if rc != 0 else (out.strip().splitlines() or ["done"])[-1])
        if was_running and not cfg.paused:
            start()
        return rc == 0, text or f"exit {rc}"

    def a_clean(args: list[str]) -> tuple[bool, str]:
        from . import janitor

        res = janitor.sweep(conn, cfg)
        errs = res.get("errors") or []
        text = f"deleted {len(res.get('deleted') or [])} files, freed {res.get('freed_bytes', 0) / 1e9:.1f} GB"
        if errs:
            text += f"; {len(errs)} error(s)"
        return True, text

    def a_overlay(args: list[str]) -> tuple[bool, str]:
        raw = _setting(cfg, "overlay_exe", DEFAULT_OVERLAY_EXE)
        exe = ("" if raw is None else str(raw)).strip()
        name = Path(exe.replace("\\", "/")).name.lower() if exe else ""
        if not name:
            return False, "not set"
        if any(name in (cmd or "").lower() for _p, cmd in (processes or list_processes)()):
            return True, "overlay already running"
        return _ok_text(ovl(exe))

    handlers: dict[str, Callable[[list[str]], tuple[bool, str]]] = {
        "restart_loop": a_restart, "start_loop": a_start, "unmute": a_unmute, "resume_account": a_resume_account, "reclip": a_reclip, "clean": a_clean,
        "start_overlay": a_overlay, "status": lambda args: (True, "status written"),
    }

    def runner(action: str, args: list[str]) -> tuple[bool, str]:
        h = handlers.get(action) if action in ALLOWED_ACTIONS else None
        if h is None:
            return False, "refused: action not allowed"
        try:
            return h(list(args))
        except Exception as e:  # noqa: BLE001  (one bad command never stops the tick)
            return False, f"{type(e).__name__}: {_clean(e)}"

    return runner


# ---- state files ----------------------------------------------------------------------------------------------

def read_done(cfg: Config) -> dict[str, dict[str, Any]]:
    """The command ids already handled: {id: {ok, text, time, action}}. Tolerates a list or a wrapped layout."""
    try:
        data = json.loads(done_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if isinstance(data, dict) and isinstance(data.get("done"), (dict, list)):
        data = data["done"]
    out: dict[str, dict[str, Any]] = {}
    if isinstance(data, dict):
        for k, v in data.items():
            out[str(k)] = v if isinstance(v, dict) else {"result": v}
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, str):
                out[item] = {}
            elif isinstance(item, dict) and isinstance(item.get("id"), str):
                out[item["id"]] = item
    return out


def read_commands(path: Path | None = None) -> tuple[list[Any], str | None]:
    """The commands list of commands.json (an empty list when the file is missing) and an error text or None."""
    p = path or commands_path()
    if not p.exists():
        return [], None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [], f"commands.json unreadable: {type(e).__name__}"
    if not isinstance(data, dict):
        return [], "commands.json: expected an object with a commands list"
    if "commands" not in data:
        return [], "commands.json: no commands key"
    data = data["commands"]
    if not isinstance(data, list):
        return [], "commands.json: commands must be a list"
    return data, None


# ---- git calls with a timeout ---------------------------------------------------------------------------------

TICK_BUDGET_S = 240.0  # hard budget of one remote tick (the publish steps are skipped once it is used up)
FETCH_TIMEOUT_S = 60.0  # fetch and other network reads
PULL_TIMEOUT_S = 120.0  # a pull also writes files: killed at 60 s on a busy disk it left a lock (2026-12-30)
PUSH_TIMEOUT_S = 90.0  # 45 s and 15 s were too short on a loaded disk (2026-12-30: no status for 35 minutes)
LOCAL_TIMEOUT_S = 45.0  # rev-parse, init, add, commit, ...
_STEP_TIMEOUTS = {"pull": PULL_TIMEOUT_S, "fetch": FETCH_TIMEOUT_S, "clone": FETCH_TIMEOUT_S,
                  "ls-remote": FETCH_TIMEOUT_S, "push": PUSH_TIMEOUT_S}
BUDGET_TEXT = "tick budget exhausted before"


def _label(args: Sequence[str]) -> str:
    """The git subcommand of an argument list (skips `-c key=value` pairs and other options)."""
    it = iter(args)
    for a in it:
        if a == "-c":
            next(it, None)
        elif not str(a).startswith("-"):
            return str(a)
    return "git"


def step_timeout(args: Sequence[str]) -> float:
    return _STEP_TIMEOUTS.get(_label(args), LOCAL_TIMEOUT_S)


def _secs(n: float) -> str:
    return str(int(n)) if float(n) == int(n) else f"{n:.1f}"


def is_timeout_text(text: str) -> bool:
    return " timed out after " in f" {text}"


def _takes_timeout(fn: Callable) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "timeout_s" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def call_git(run: Callable, args: Sequence[str], cwd: Path, timeout_s: float | None = None,
             ) -> tuple[int, str, str]:
    """`run(args, cwd)` with a per-call timeout (120 s pull, 60 s fetch-like, 90 s push, 45 s local unless `timeout_s`). The
    timeout is handed to runners that take `timeout_s` (selfupdate.default_git does). A timed out call comes back as
    (124, "", "<step> timed out after <n> s"); this never raises for a timeout."""
    limit = step_timeout(args) if timeout_s is None else timeout_s
    label = _label(args)
    try:
        if _takes_timeout(run):
            rc, out, err = run(list(args), cwd, timeout_s=limit)
        else:
            rc, out, err = run(list(args), cwd)
    except subprocess.TimeoutExpired:
        return 124, "", f"{label} timed out after {_secs(limit)} s"
    if rc == 124 and "timed out" in (err or ""):
        if (err or "").startswith(f"{label} timed out after"):
            return rc, out or "", err
        return 124, out or "", f"{label} timed out after {_secs(limit)} s"
    return rc, out, err


# ---- status pieces --------------------------------------------------------------------------------------------

def _head(git: Callable, repo: Path, errors: list[str] | None = None) -> str:
    try:
        rc, out, err = call_git(git, ["rev-parse", "HEAD"], repo)
    except Exception:  # noqa: BLE001
        return ""
    if rc == 124 and errors is not None and is_timeout_text(err):
        errors.append(err)
    return out.strip() if rc == 0 else ""


def _heads(cfg: Config, git: Callable, errors: list[str] | None = None) -> tuple[str, str]:
    """(ops head, engine head); the engine head is empty when the engine repo is not a git checkout."""
    ops, eng = selfupdate.split_repos(cfg)
    return _head(git, ops, errors) if ops else "", _head(git, eng, errors) if eng else ""


def _day_start(cfg: Config, now: datetime) -> datetime:
    from .post import pacing

    local = _aware(now).astimezone(pacing.zone(cfg))
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def _posts_today(conn: Any, cfg: Config, now: datetime) -> dict[str, int]:
    start = iso(_day_start(cfg, now))
    rows = conn.execute("SELECT account_id, COUNT(*) n FROM posts WHERE status IN ('published','unknown') "
                        "AND posted_at >= ? GROUP BY account_id ORDER BY account_id", (start,)).fetchall()
    return {_clean(r["account_id"], 80): int(r["n"]) for r in rows}


def _clip_counts(conn: Any, now: datetime | None = None) -> dict[str, Any]:
    from . import loop

    by = {str(r["status"]): int(r["n"]) for r in conn.execute("SELECT status, COUNT(*) n FROM clips GROUP BY status")}
    held = int(conn.execute(
        "SELECT COUNT(*) n FROM clips c JOIN kv k ON k.key = ? || c.id WHERE c.status='excluded'",
        (db.CLIP_HOLD_PREFIX,),
    ).fetchone()["n"])
    unpostable = loop.unpostable_ready_count(conn, now)
    return {"ready": max(0, by.get("ready", 0) - unpostable), "unpostable": unpostable,
            "blocked": by.get("excluded", 0) + by.get("failed", 0),
            "held": held, "by_status": by}


_PUBLIC_HANDLE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _public_handle(raw: Any) -> str | None:
    s = str(raw or "").strip().lstrip("@")
    return s if _PUBLIC_HANDLE_RE.fullmatch(s) else None


def _ensure_public_accounts(status: dict[str, Any], cfg: Config, conn: sqlite3.Connection | None = None) -> None:
    """Fill missing public account fields (AC7) and reach (SB1 to SB4)."""
    existing = status.get("accounts")
    by_id: dict[str, dict[str, Any]] = {}
    out: list[dict[str, Any]] = []
    missing: list[tuple[str, dict[str, Any]]] = []
    if isinstance(existing, list):
        for row in existing:
            if isinstance(row, dict) and row.get("account"):
                aid = str(row["account"])
                by_id[aid] = row
                out.append(row)
                if "reach" not in row:
                    missing.append((aid, row))
    for a in cfg.accounts:
        h = _public_handle(a.handle)
        plat = _clean(a.platform, 40) or None
        if a.id in by_id:
            row = by_id[a.id]
            if not row.get("platform") and plat:
                row["platform"] = plat
            if not row.get("handle") and h:
                row["handle"] = h
            if "active" not in row:
                row["active"] = bool(a.active)
            if "posting" not in row:
                row["posting"] = bool(getattr(a, "posting", True))
        else:
            row = {
                "account": _clean(a.id, 80),
                "platform": plat,
                "handle": h,
                "active": bool(a.active),
                "posting": bool(getattr(a, "posting", True)),
            }
            by_id[a.id] = row
            out.append(row)
            missing.append((a.id, row))
    if missing:
        reach_posts = reach.read_posts(conn) if conn is not None else {}
        for aid, row in missing:
            row["reach"] = reach.calculate(row.get("platform") or "", reach_posts.get(aid, ()))
    status["accounts"] = out


def _post_plan(conn: Any, cfg: Config, now: datetime) -> list[dict[str, Any]]:
    """Per account, what the post stage would do right now (loop.plan_posts: read only, same decision code)."""
    from . import loop

    handles = {a.id: _public_handle(a.handle) for a in cfg.accounts}
    rows: list[dict[str, Any]] = []
    for r in loop.plan_posts(conn, cfg, now):
        aid = _clean(r["account"], 80)
        item = {
            **{k: _clean(r[k], 20) for k in ("phase", "next_kind") if k in r},
            "account": aid,
            "platform": _clean(r["platform"], 40),
            "active": bool(r["active"]),
            "action": r["action"],
            "reason": _clean(r["reason"], 200),
            "clip": _clean(r["clip"], 80),
            "campaign": _clean(r["campaign"], 120),
        }
        h = handles.get(aid)
        if h:
            item["handle"] = h
        rows.append(item)
    return rows


def _appeals_status(conn: Any, cfg: Config, now: datetime) -> dict[str, Any]:
    from . import appeal

    return appeal.status_summary(conn, cfg, now)


def _blocks(conn: Any, cfg: Config, now: datetime) -> list[dict[str, Any]]:
    """Every account key with a stop still in the future at `now`: the marketplace keys first, then the configured
    accounts in order. kind, detail and at come from the newest blocking event before `now` that no `resumed`
    followed. Read only."""
    hours = float(getattr(cfg, "block_hours", 48.0) or 48.0)
    out: list[dict[str, Any]] = []
    for key in [*MARKETPLACE_KEYS, *[a.id for a in cfg.accounts if a.id not in MARKETPLACE_KEYS]]:
        until = db.blocked_until(conn, key, hours, now=now)
        if until is None:
            continue
        ev = None
        for r in conn.execute("SELECT ts, kind, detail FROM account_events WHERE account_id=? ORDER BY ts ASC, rowid ASC",
                              (key,)).fetchall():
            ts = db._event_time(r["ts"])
            if ts is None or ts > now:
                continue
            if r["kind"] in db.BLOCKING_EVENTS:
                ev = (r, ts)
            elif r["kind"] == "resumed":
                ev = None
        if ev is None:
            continue
        r, ts = ev
        out.append({"account": _clean(key, 80), "kind": _clean(r["kind"], 40), "detail": _clean(r["detail"], 200),
                    "at": iso(ts), "until": until.astimezone(timezone.utc).isoformat()})
    for kr in conn.execute("SELECT key FROM kv WHERE key LIKE ? ORDER BY key", (db.CONNECT_FLAG_PREFIX + "%",)).fetchall():
        acct_id = str(kr["key"])[len(db.CONNECT_FLAG_PREFIX):]  # Content Rewards refused it as not connected (12 h)
        flag = db.connect_flag(conn, acct_id, now)
        if flag is None:
            continue
        seen = datetime.fromisoformat(flag["ts"])
        seen = seen if seen.tzinfo else seen.replace(tzinfo=timezone.utc)
        out.append({"account": _clean(acct_id, 80), "kind": "not_connected",
                    "detail": _clean(f"not connected on Content Rewards ({flag['platform']}): {flag['text']}", 200),
                    "at": iso(seen), "until": (seen + timedelta(hours=db.CONNECT_FLAG_HOURS)).astimezone(timezone.utc).isoformat()})
    return out


def _rule_links(conn: Any, c: Any) -> list[dict[str, str]]:
    """The rule pages the campaign brief links to, each ok, unreadable or unread (read only: nothing is fetched)."""
    from . import rulelinks

    st = rulelinks.stored(conn, c.id)
    return [{"url": u[:300], "status": (st.get(u) or {}).get("status", "unread")} for u in rulelinks.links(c)]


def _member_rules(conn: Any, c: Any) -> str:
    """"read" (member page text stored), "unread" (needed, not stored yet) or "n/a" (the campaign has no member page)."""
    from . import memberrules

    if memberrules.stored(conn, c.id) is not None:
        return "read"
    return "unread" if memberrules.needed(conn, c) else "n/a"


VYRO_SYNC_OFF_REASON = "off: Vyro terms ban automated logged-in reading"


def _sync_status(conn: Any) -> dict[str, dict[str, Any]]:
    """Per-source marketplace sync state (enabled flag, last_synced_at, and reason when off)."""
    return {
        "contentrewards": {"enabled": True, "last_synced_at": db.kv_get(conn, "cr_sync:last_at")},
        "clipster": {"enabled": True, "last_synced_at": db.kv_get(conn, "sync_clipster:last_synced_at")},
        "vyro": {
            "enabled": False,
            "last_synced_at": db.kv_get(conn, "sync_vyro:last_synced_at"),
            "reason": VYRO_SYNC_OFF_REASON,
        },
    }


def _sources(conn: Any, now: datetime | None = None) -> dict[str, dict[str, int]]:
    """Per-source counts for every source with at least one campaign row."""
    from . import loop
    from .types import LIVE_CAMPAIGN_STATUSES

    now = _aware(now or datetime.now(timezone.utc))
    live_statuses = set(LIVE_CAMPAIGN_STATUSES)
    camp_src: dict[str, str] = {}
    out: dict[str, dict[str, int]] = {}
    for r in conn.execute("SELECT * FROM campaigns").fetchall():
        c = db.load_campaign(r)
        src = _clean(((c.source if c else r["source"]) or "").lower(), 40)
        st = (r["status"] or (c.status if c else "") or "").strip()
        camp_src[r["id"]] = src
        entry = out.setdefault(src, {"live": 0, "joined": 0, "ready_clips": 0, "posted": 0})
        is_live = (st in live_statuses) and (c is not None and loop._campaign_live(c, now, conn))
        if is_live:
            entry["live"] += 1
        if st == "joined" and is_live:
            entry["joined"] += 1
    for r in conn.execute("SELECT campaign_id, COUNT(*) n FROM clips WHERE status='ready' GROUP BY campaign_id"):
        src = camp_src.get(r["campaign_id"])
        if src is not None:
            out[src]["ready_clips"] += int(r["n"])
    for r in conn.execute("SELECT c.campaign_id, COUNT(*) n FROM posts p JOIN clips c ON c.id=p.clip_id "
                          "WHERE p.status='published' GROUP BY c.campaign_id"):
        src = camp_src.get(r["campaign_id"])
        if src is not None:
            out[src]["posted"] += int(r["n"])
    return {k: out[k] for k in sorted(out)}


def _campaign_rejects(conn: Any, campaign_id: str) -> str:
    totals: dict[str, int] = {}
    for r in conn.execute("SELECT sha256 FROM sources WHERE campaign_id=?", (campaign_id,)).fetchall():
        sha = r["sha256"] or ""
        if not sha or db.kv_get(conn, f"noclip:{sha}") is None:
            continue
        raw = db.kv_get(conn, f"noclip_meta:{sha}")
        if not raw:
            continue
        try:
            meta = json.loads(raw)
        except ValueError:
            continue
        counts = meta.get("counts") if isinstance(meta, dict) else None
        if not isinstance(counts, dict):
            continue
        for code, n in counts.items():
            if not isinstance(code, str) or not code:
                continue
            try:
                val = int(n)
            except (TypeError, ValueError):
                continue
            if val > 0:
                totals[code] = totals.get(code, 0) + val
    if not totals:
        return ""
    ordered = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    return ", ".join(f"{_clean(code, 80)} {n}" for code, n in ordered)


def _user_sources(cfg: Config, campaign_id: str) -> list[str]:
    """The footage links the owner added for this campaign, exactly as saved, so the app can list and remove them.
    Given to the app on this computer only: the published status leaves them out (a link can carry a private key)."""
    from .research.params import params
    saved = (params(cfg).get("allowed_sources") or {}).get(campaign_id) or []
    return [u for u in ([saved] if isinstance(saved, str) else saved)
            if isinstance(u, str) and u.lower().startswith(("http://", "https://"))]


def _campaigns(conn: Any, now: datetime, seen: list[Any] | None = None, cfg: Config | None = None) -> list[dict[str, Any]]:
    """Campaigns the bot has worked on (any status, with a clip or a post), most posts first, then at least
    MIN_PER_SOURCE live campaigns per source (best score first), then remaining live ones by title, up to MAX_CAMPAIGNS."""
    from . import compliance, loop, requirements
    from . import niche as nichemod
    from .types import LIVE_CAMPAIGN_STATUSES

    ready = {r["campaign_id"]: int(r["n"]) for r in conn.execute(
        "SELECT campaign_id, COUNT(*) n FROM clips WHERE status='ready' GROUP BY campaign_id")}
    clipped = {r["campaign_id"] for r in conn.execute("SELECT DISTINCT campaign_id FROM clips")}
    posts: dict[str, int] = {}
    posted: dict[str, int] = {}
    for r in conn.execute("SELECT c.campaign_id, p.status FROM posts p JOIN clips c ON c.id=p.clip_id"):
        posts[r["campaign_id"]] = posts.get(r["campaign_id"], 0) + 1
        if r["status"] == "published":
            posted[r["campaign_id"]] = posted.get(r["campaign_id"], 0) + 1
    all_camps = [c for c in (db.load_campaign(r) for r in conn.execute("SELECT * FROM campaigns").fetchall())
                 if c is not None]
    live = {c.id: c for c in all_camps
            if c.status in LIVE_CAMPAIGN_STATUSES and loop._campaign_live(c, now, conn)}
    worked_ids = clipped | set(posts)
    worked = [c for c in all_camps if c.id in worked_ids]
    worked.sort(key=lambda c: (-posts.get(c.id, 0), -ready.get(c.id, 0), c.title or "", c.id))
    chosen = list(worked[:MAX_CAMPAIGNS])
    chosen_ids = {c.id for c in chosen}
    if len(chosen) < MAX_CAMPAIGNS:
        live_in_chosen: dict[str, int] = {}
        for c in chosen:
            if c.id in live:
                s = (c.source or "").lower()
                live_in_chosen[s] = live_in_chosen.get(s, 0) + 1
        by_src: dict[str, list[Any]] = {}
        for c in live.values():
            if c.id not in chosen_ids:
                by_src.setdefault((c.source or "").lower(), []).append(c)
        queues = {
            s: sorted(cs, key=lambda c: (-float(c.score or 0.0), c.title or "", c.id))[
                :max(0, MIN_PER_SOURCE - live_in_chosen.get(s, 0))]
            for s, cs in sorted(by_src.items())
        }
        reserved: list[Any] = []
        idx = 0
        while len(chosen) + len(reserved) < MAX_CAMPAIGNS:
            added = False
            for s in sorted(queues):
                if idx < len(queues[s]) and len(chosen) + len(reserved) < MAX_CAMPAIGNS:
                    reserved.append(queues[s][idx])
                    added = True
            if not added:
                break
            idx += 1
        reserved.sort(key=lambda c: (-float(c.score or 0.0), c.title or "", c.id))
        chosen.extend(reserved)
        chosen_ids.update(c.id for c in reserved)
        rest = sorted((c for c in live.values() if c.id not in chosen_ids), key=lambda c: (c.title or "", c.id))
        chosen.extend(rest[:MAX_CAMPAIGNS - len(chosen)])
    listed = {c.id for c in chosen}  # Keep every joined and owner-pasted campaign visible.
    chosen.extend(sorted((c for c in all_camps if (c.status == "joined" or approval_policy.pasted_campaign(c)) and c.id not in listed),
                         key=lambda c: (c.title or "", c.id)))
    if seen is not None:
        seen.extend(chosen)  # the objects behind the entries below, in order (appdata)

    def _shown_status(c: Any) -> str:
        if c.status in LIVE_CAMPAIGN_STATUSES and loop.campaign_over(c, now, conn):
            return "done"
        return _clean(c.status, 20)

    return [{"id": _id(c.id), "title": _clean(c.title, 120), "source": _clean((c.source or "").lower(), 40),
             "niche": _clean(nichemod.campaign_lane(c), 40),
             "status": _shown_status(c), "platforms": [_clean(p, 20) for p in c.platforms],
             "requires_sound": bool(db.sound_flag_live(conn, c.id, now)), "blocked": _clean(loop.campaign_block(conn, c, now) or "", 200),
             "warnings": ", ".join(requirements.warnings(c, loop._extra_rules(conn, c), has_logo=campaignlogo.has_logo(conn, c.id))),
             "rejects": _campaign_rejects(conn, c.id),
             **({"user_sources": _user_sources(cfg, c.id)} if cfg is not None else {}),
             "rule_links": _rule_links(conn, c), "member_rules": _member_rules(conn, c),
             "min_views": c.min_views if approval_policy.pasted_campaign(c) else int(c.min_views or 0),
             **({"requirement_checklist": loop.campaign_checklist(conn, c)} if c.source == "clipster" else {}),
             "min_engagement_pct": payout.effective_min_engagement(conn, c)[0],
             "cpm": {_clean(k, 20): float(v) for k, v in (payout.campaign_with_terms(conn, c, now).cpm_by_platform or {}).items()},
             "max_payout": float(c.max_payout_per_clip) if c.max_payout_per_clip is not None else None,
             "ready": ready.get(c.id, 0),
             "posted": posted.get(c.id, 0), "posts": posts.get(c.id, 0), "requirements": _clean(c.brief_text, 600)}
            for c in chosen]


def _submissions(conn: Any) -> tuple[str, bool]:
    """What to join as submissions, and whether the table can be read. Without it, posts are still listed (AD30)."""
    if conn.execute("PRAGMA table_info(submissions)").fetchall():
        return "submissions", True
    return ("(SELECT NULL id, NULL post_id, NULL campaign_id, NULL status, NULL marketplace_ref, NULL cr_status, "
            "NULL paid_usd LIMIT 0)"), False


def _money(conn: Any) -> dict[int, dict[str, Any]]:
    """Per post id (every post): its latest stored views and snapshot time, estimated and paid money (same numbers as
    track.write_earnings_csv: a rejected submission earns nothing, no views earn nothing)."""
    from . import track

    metrics_map = track.latest_metrics(conn)
    need_of_post, need_of = payout.said_need_maps(conn)
    camps: dict[str, Any] = {}
    out: dict[int, dict[str, Any]] = {}
    sub_cols = {str(c["name"]) for c in conn.execute("PRAGMA table_info(submissions)").fetchall()}
    cr_sel = "s.cr_status" if "cr_status" in sub_cols else "NULL AS cr_status"
    subs, _ = _submissions(conn)
    for r in conn.execute(
        "SELECT p.id pid, p.platform, p.status post_status, s.id sid, "
        f"CASE WHEN s.id IS NULL THEN cl.campaign_id ELSE s.campaign_id END campaign_id, s.status sstatus, {cr_sel}, s.paid_usd "
        f"FROM posts p LEFT JOIN {subs} s ON s.post_id=p.id LEFT JOIN clips cl ON cl.id=p.clip_id "
        "ORDER BY p.id, s.id"
    ):
        pid = int(r["pid"])
        if pid in out:
            continue
        v, lk, cm, ts = metrics_map.get(pid, (None, None, None, ""))
        est = 0.0
        cid = r["campaign_id"]
        if cid not in camps:
            camps[cid] = db.get_campaign(conn, cid) if cid else None
        awaiting_hand_in = r["sid"] is None and r["post_status"] == "published" and approval_policy.pasted_campaign(camps[cid])
        if (
            (awaiting_hand_in or r["sstatus"] is not None)
            and r["sstatus"] != "rejected"
            and str(r["cr_status"] or "") not in ("rejected", "missing_on_cr")
            and v is not None
        ):
            plat = str(r["platform"] or "").strip().lower()
            said = need_of_post.get(pid, need_of.get((str(cid or ""), plat)))
            eff_need = payout.effective_need(conn, camps[cid], plat, said=said) if camps[cid] else None
            val = payout.payable_usd(
                camps[cid], plat, v, conn=conn, need=eff_need, require_known_need=False, likes=lk, comments=cm,
            )
            est = round(float(val or 0.0), 2)
        out[pid] = {"views": v, "views_at": ts or "", "est_usd": est, "paid_usd": round(float(r["paid_usd"] or 0), 2)}
    return out


def _earnings(conn: Any) -> dict[str, Any]:
    """Totals over every post with a post url, warm-ups left out: posts, tracked (with a stored view count), views, est_usd, paid_usd,
    rejected submissions and the newest metrics time."""
    money = _money(conn)
    rows = [money[int(r["id"])] for r in conn.execute(
        f"SELECT p.id FROM posts p WHERE p.post_url IS NOT NULL AND p.post_url!='' AND {db.NOT_WARMUP}")]
    last = conn.execute("SELECT MAX(m.ts) t FROM metrics m JOIN posts p ON p.id=m.post_id "
                        f"WHERE p.post_url IS NOT NULL AND p.post_url!='' AND {db.NOT_WARMUP}").fetchone()["t"]
    rejected = conn.execute("SELECT COUNT(*) n FROM submissions s JOIN posts p ON p.id=s.post_id "
                            "WHERE s.status='rejected' AND p.post_url IS NOT NULL AND p.post_url!=''").fetchone()["n"]
    return {"posts": len(rows), "tracked": sum(1 for m in rows if m["views"] is not None),
            "views": sum(m["views"] or 0 for m in rows), "est_usd": round(sum(m["est_usd"] for m in rows), 2),
            "paid_usd": round(sum(m["paid_usd"] for m in rows), 2), "rejected": int(rejected), "last_tracked": last or ""}


def _recent_posts(conn: Any) -> list[dict[str, Any]]:
    """The 15 most recent posts (by posted_at, id breaks ties, rows without a time last), each with the campaign of
    its clip and the state of its submission."""
    subs, readable = _submissions(conn)
    rows = conn.execute(
        "SELECT p.id, p.account_id, p.platform, p.status, p.post_url, p.posted_at, p.error, c.campaign_id, w.person, "
        "s.status AS sstatus, s.marketplace_ref AS sref FROM posts p LEFT JOIN clips c ON c.id=p.clip_id "
        "LEFT JOIN warmups w ON w.clip_id=p.clip_id "
        f"LEFT JOIN {subs} s ON s.post_id=p.id "
        "ORDER BY (p.posted_at IS NULL OR p.posted_at=''), p.posted_at DESC, p.id DESC LIMIT ?", (RECENT_POSTS,)).fetchall()
    titles: dict[str, str] = {}
    min_views: dict[str, int] = {}
    for r in rows:
        cid = r["campaign_id"]
        if cid and cid not in titles:
            camp = db.get_campaign(conn, cid)
            titles[cid] = camp.title if camp else ""
            min_views[cid] = int(camp.min_views or 0) if camp else 0
    money = _money(conn)
    return [{"id": int(r["id"]), "account": _clean(r["account_id"], 80), "platform": _clean(r["platform"], 40),
             "campaign": _clean(f"warm-up: {r['person']}" if r["person"] else titles.get(r["campaign_id"], ""), 120),
             "status": _clean(r["status"], 40),
             "url": _clean(r["post_url"], 300), "posted_at": _clean(r["posted_at"], 40),
             "error": _clean(r["error"], 200), "submission": _clean(r["sstatus"], 40) if r["sstatus"] else "not needed" if r["person"] else "none" if readable else "unknown",
             "submission_ref": _ref(r["sref"]),
             "min_views": min_views.get(r["campaign_id"], 0), **money[int(r["id"])]} for r in rows]


def _free_gb(cfg: Config) -> dict[str, float]:
    from . import janitor

    out: dict[str, float] = {}
    for p in (cfg.data_dir, cfg.home):
        if p is None:
            continue
        try:
            q = janitor._existing_parent(Path(p))
            key = q.drive or str(q.anchor or q)
            if key not in out:
                out[key] = round(shutil.disk_usage(str(q)).free / 1e9, 1)
        except OSError:
            continue
    return out


def _event_time(v: Any) -> datetime:
    return _parse_time(v) or datetime.min.replace(tzinfo=timezone.utc)


def _event_record(rec: dict[str, Any]) -> dict[str, Any]:
    return {str(k): (_clean(v, EVENT_FIELD_MAX) if isinstance(v, str) else v if isinstance(v, (int, float, bool))
                     or v is None else _clean(json.dumps(v, default=str), EVENT_FIELD_MAX))
            for k, v in rec.items()}


def _events(conn: Any, cfg: Config) -> list[dict[str, Any]]:
    """The last 30 events, newest last: the structured logs/*.jsonl lines (every stage the loop writes, not this
    module's own remote.jsonl) and the account_events rows. Every text goes through the fixer's redaction."""
    found: list[tuple[datetime, dict[str, Any]]] = []
    try:
        files = sorted(Path(cfg.logs_dir).glob("*.jsonl"))
    except OSError:
        files = []
    for p in files:
        if p.name == f"{STAGE}.jsonl":
            continue
        try:
            with open(p, "rb") as fh:
                data = fh.read()[-300_000:]
        except OSError:
            continue
        for ln in data.decode("utf-8", errors="replace").splitlines()[-EVENT_COUNT:]:
            if not ln.strip():
                continue
            text = _clean(ln[:4000], 4000)
            try:
                rec = json.loads(text)
            except ValueError:
                rec = None
            if isinstance(rec, dict):
                found.append((_event_time(rec.get("ts")), _event_record(rec)))
            else:
                found.append((datetime.min.replace(tzinfo=timezone.utc), {"msg": text[:EVENT_FIELD_MAX]}))
    try:
        rows = conn.execute("SELECT account_id, ts, kind, detail FROM account_events ORDER BY ts DESC LIMIT ?",
                            (EVENT_COUNT,)).fetchall()
    except Exception:  # noqa: BLE001
        rows = []
    for r in rows:
        found.append((_event_time(r["ts"]), _event_record({"ts": r["ts"], "stage": "account", "account_id": r["account_id"],
                                                           "kind": r["kind"], "msg": r["detail"] or ""})))
    found.sort(key=lambda t: t[0])
    return [rec for _t, rec in found[-EVENT_COUNT:]]


def _muted(conn: Any, exhausted: set[str]) -> list[dict[str, Any]]:
    from . import selfheal

    marks = ",".join("?" * len(selfheal.MUTING_STATUSES))
    rows = conn.execute(f"SELECT sig, lane, status, count, muted_at, error_type, error_norm FROM fix_signatures "
                        f"WHERE status IN ({marks}) ORDER BY COALESCE(muted_at,''), sig", selfheal.MUTING_STATUSES).fetchall()
    out = []
    for r in rows:
        d = {"sig": r["sig"], "lane": _clean(r["lane"], 80), "status": r["status"], "count": r["count"],
             "muted_at": r["muted_at"], "error": _clean(f"{r['error_type'] or ''}: {r['error_norm'] or ''}", 200)}
        if r["sig"] in exhausted:
            d["auto_unmute"] = f"gave up: {AUTO_UNMUTE_MAX} auto-unmutes in {AUTO_UNMUTE_WINDOW_H:.0f} h"
        out.append(d)
    return out


# ---- auto-unmute ------------------------------------------------------------------------------------------------

def _kv_json(conn: Any, key: str) -> Any:
    try:
        return json.loads(db.kv_get(conn, key) or "null")
    except ValueError:
        return None


def auto_unmute(conn: Any, cfg: Config, now: datetime, heads: tuple[str, str]) -> tuple[list[str], set[str]]:
    """Unmute needs_owner signatures when the ops or engine HEAD changed since the first tick that saw the mute, or the
    mute is 6 h old. At most 3 per signature per 24 h. Returns (unmuted sigs, sigs left muted because of the limit).
    A stop set by hand (selfheal.hand_stop) is left alone by both rules and lifted when its own end time has come."""
    from . import selfheal

    unmuted: list[str] = []
    exhausted: set[str] = set()
    marks = ",".join("?" * len(selfheal.MUTING_STATUSES))
    rows = conn.execute(f"SELECT sig, lane, status, muted_at FROM fix_signatures WHERE status IN ({marks}) "
                        "ORDER BY sig", selfheal.MUTING_STATUSES).fetchall()
    for r in rows:
        sig = r["sig"]
        if selfheal.hand_stop(conn, sig, r["muted_at"], _aware(now)):
            end = _parse_time(r["muted_at"])
            if end is not None and _aware(now) >= end:
                selfheal.unmute(conn, sig)
                unmuted.append(sig)
                log_event(cfg, STAGE, "info", f"auto-unmuted {sig} (lane {r['lane']}): "
                          "the stop set by hand has reached its end time", sig=sig)
            continue
        if r["status"] != "needs_owner":
            continue
        rec = _kv_json(conn, f"remote:mute:{sig}")
        if not isinstance(rec, dict) or rec.get("muted_at") != r["muted_at"]:
            rec = {"muted_at": r["muted_at"], "ops": heads[0], "engine": heads[1], "seen": iso(now)}
            db.kv_set(conn, f"remote:mute:{sig}", json.dumps(rec))
        since = _parse_time(r["muted_at"]) or _parse_time(rec.get("seen")) or now
        changed = any(old and new and old != new for old, new in ((rec.get("ops"), heads[0]), (rec.get("engine"), heads[1])))
        aged = _aware(now) - since >= timedelta(hours=AUTO_UNMUTE_AFTER_H)
        if not (changed or aged):
            continue
        hist = [t for t in (_parse_time(x) for x in (_kv_json(conn, f"remote:unmutes:{sig}") or [])) if t
                and timedelta(0) <= _aware(now) - t < timedelta(hours=AUTO_UNMUTE_WINDOW_H)]
        if len(hist) >= AUTO_UNMUTE_MAX:
            exhausted.add(sig)
            continue
        selfheal.unmute(conn, sig)
        hist.append(_aware(now))
        db.kv_set(conn, f"remote:unmutes:{sig}", json.dumps([iso(t) for t in hist]))
        unmuted.append(sig)
        log_event(cfg, STAGE, "info", f"auto-unmuted {sig} (lane {r['lane']}): "
                  f"{'new code' if changed else 'mute is old'}", sig=sig)
    return unmuted, exhausted


# ---- publishing -------------------------------------------------------------------------------------------------

def publish_status(status: dict[str, Any], repo: Path, git: Callable | None = None) -> tuple[bool, str]:
    """Force-push `status` as the only file (status.json) of the orphan branch pc-status of the ops repo's origin.
    Works in a fresh temporary repository, so the ops working tree is never touched."""
    run = git or selfupdate.default_git
    rc, out, err = call_git(run, ["remote", "get-url", "origin"], repo)
    url = out.strip()
    if rc == 124 and is_timeout_text(err):
        return False, _clean(err, 200)
    if rc != 0 or not url:
        return False, "no origin remote"
    with tempfile.TemporaryDirectory(prefix="autoclip-status-") as td:
        tmp = Path(td)
        (tmp / STATUS_FILE).write_text(appdata.encode(status), encoding="utf-8")  # compact: the size limit of AD14
        ident = ["-c", "user.name=autoclip-remote", "-c", "user.email=autoclip-remote@localhost",
                 "-c", "commit.gpgsign=false"]
        steps = [["init", "--quiet"], ["checkout", "--quiet", "--orphan", STATUS_BRANCH], ["add", STATUS_FILE],
                 [*ident, "commit", "--quiet", "-m", "pc status"],
                 ["push", "--force", "--quiet", url, f"HEAD:refs/heads/{STATUS_BRANCH}"]]
        for step in steps:
            rc, out, err = call_git(run, step, tmp)
            if rc != 0:
                if is_timeout_text(err) or err.startswith(BUDGET_TEXT):
                    return False, _clean(err, 200)
                return False, _clean(selfupdate._git_error_line(err, out) or f"git {_label(step)} exited {rc}", 200)
    return True, "pushed"


def read_status(repo: Path | None = None, git: Callable | None = None) -> tuple[dict[str, Any] | None, str]:
    """Mac side: fetch origin's pc-status branch and read status.json. (status, error text)."""
    run = git or selfupdate.default_git
    repo = repo or ops_root()
    ref = f"refs/remotes/origin/{STATUS_BRANCH}"
    rc, out, err = call_git(run, ["fetch", "--quiet", "origin", f"+refs/heads/{STATUS_BRANCH}:{ref}"], repo)
    if rc != 0:
        return None, _clean(selfupdate._git_error_line(err, out) or f"git fetch exited {rc}", 200)
    rc, out, err = call_git(run, ["show", f"{ref}:{STATUS_FILE}"], repo)
    if rc != 0:
        return None, _clean(selfupdate._git_error_line(err, out) or f"git show exited {rc}", 200)
    try:
        data = json.loads(out)
    except ValueError:
        return None, "status.json is not valid JSON"
    return (data, "") if isinstance(data, dict) else (None, "status.json is not an object")


# ---- the tick -----------------------------------------------------------------------------------------------------

def tick(conn: Any, cfg: Config, now: datetime | None = None, git: Callable | None = None,
         runner: Callable[[str, list[str]], Any] | None = None, loop_alive: Callable[[], Any] | None = None,
         start_loop: Callable[[], Any] | None = None, publish: Callable[..., Any] | None = None,
         stop_loop: Callable[[Sequence[int]], Any] | None = None, sleep: Callable[[float], None] = time.sleep,
         budget_s: float = TICK_BUDGET_S, clock: Callable[[], float] = time.monotonic,
         ) -> dict[str, Any]:
    """One remote desk pass. Returns the status dict (also written to <home>/remote-status.json and published).
    Never raises: every failure becomes an entry of status["errors"]. Every git call has a timeout (a timeout is a
    failed step, the tick goes on) and the whole tick has a budget of `budget_s` seconds on `clock`: once it is used
    up the publish is skipped ("tick budget exhausted before publish")."""
    started = clock()
    now = _aware(now or datetime.now(timezone.utc))
    run_git = git or selfupdate.default_git
    alive_fn = loop_alive or find_loop_pids
    start_fn = start_loop or default_start_loop
    errors: list[str] = []
    results: list[dict[str, Any]] = []
    status: dict[str, Any] = {"schema": 1, "time": iso(now)}
    repo = ops_root()
    # W4: while sync-restart.ps1 is replacing the environment the tick touches nothing (no pull, no command, no
    # watchdog start of the loop, no publish).
    try:
        restarting = selfupdate.restart_guard_active(cfg, now)
    except Exception:  # noqa: BLE001
        restarting = False
    if restarting:
        log_event(cfg, STAGE, "info", "remote tick skipped, dependency restart in progress")
        status.update({"skipped": "dependency restart in progress", "errors": [], "commands": []})
        return status

    def guard(label: str, fn: Callable[[], Any], default: Any = None) -> Any:
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{label}: {type(e).__name__}: {_clean(e, 200)}")
            return default

    # 1. pull
    def pull() -> dict[str, Any]:
        rc, out, err = selfupdate.pull_ff(lambda: call_git(run_git, ["pull", "--ff-only"], repo), repo)
        if rc == 124 and is_timeout_text(err):
            errors.append(_clean(err, 200))
            return {"ok": False, "text": _clean(err, 200)}
        if rc != 0:
            msg = _clean(selfupdate._git_error_line(err, out) or f"git pull exited {rc}", 200)
            errors.append(f"pull failed: {msg}")
            return {"ok": False, "text": msg}
        return {"ok": True, "text": _clean(selfupdate._first_line(out, err), 200)}

    status["pull"] = guard("pull", pull, {"ok": False, "text": "pull crashed"})

    paused = cfg.paused
    run_fn = runner or make_runner(conn, cfg, loop_alive=loop_alive, start_loop=start_loop, stop_loop=stop_loop,
                                   sleep=sleep, now=now)

    def mark_started() -> None:
        db.kv_set(conn, WATCHDOG_KEY, iso(now))

    # 2. commands
    cmds, cerr = guard("read commands", read_commands, ([], None))
    if cerr:
        errors.append(cerr)
    done = read_done(cfg)
    handled = 0
    for cmd in cmds:
        cid = cmd.get("id") if isinstance(cmd, dict) else None
        if not isinstance(cid, str) or not cid.strip() or len(cid) > MAX_ID or _ID_BAD.search(cid):
            errors.append("a command without a usable id was skipped")
            continue
        if cid in done:
            continue
        if handled >= MAX_NEW_PER_TICK:
            errors.append(f"more than {MAX_NEW_PER_TICK} new commands; the rest wait for the next tick")
            break
        handled += 1
        action = cmd.get("action")
        bad = validate(cmd)
        args = list(cmd.get("args") or []) if bad is None else []
        if bad is not None:
            ok, text = False, f"refused: {bad}"
            errors.append(f"command {_clean(cid, 80)} refused: {_clean(bad, 120)}")
        elif paused and action in ("restart_loop", "start_loop"):
            ok, text = False, "refused: paused by owner"
        else:
            done[cid] = {"ok": None, "text": "started", "time": iso(now), "action": action}
            guard("write done", lambda: _write_json(done_path(cfg), done))  # at most once, even if we die mid-run
            try:
                ok, text = _ok_text(run_fn(action, args))
            except Exception as e:  # noqa: BLE001
                ok, text = False, f"{type(e).__name__}: {e}"
            if action in ("restart_loop", "start_loop", "reclip"):
                guard("watchdog mark", mark_started)
        text = _clean(text)
        done[cid] = {"ok": bool(ok), "text": text, "time": iso(now), "action": _clean(action, 40)}
        guard("write done", lambda: _write_json(done_path(cfg), done))
        results.append({"id": _clean(cid, 80), "action": _clean(action, 40), "args": [_clean(a, 60) for a in args],
                        "ok": bool(ok), "text": text})
        log_event(cfg, STAGE, "info" if ok else "warn", f"remote command {action}: {'ok' if ok else 'failed'}",
                  id=_clean(cid, 80), text=text)

    # 3. watchdog
    def watchdog() -> None:
        if (not _truthy(_setting(cfg, "watchdog", True), True) or cfg.paused
                or (cfg.home / BOT_STOPPED_FILE).exists()):
            return
        alive, _pids_now = _pids(alive_fn())
        if alive:
            return
        last = db.kv_time(conn, WATCHDOG_KEY)
        if last is not None and timedelta(0) <= now - _aware(last) < timedelta(seconds=WATCHDOG_EVERY_S):
            return
        mark_started()
        ok, text = _ok_text(start_fn())
        status["watchdog"] = {"started": True, "ok": ok, "text": _clean(text, 200)}
        log_event(cfg, STAGE, "warn", "watchdog: loop was not running, started it", ok=ok, text=_clean(text, 200))

    guard("watchdog", watchdog)

    # 3b. a task that runs but hangs (only when this tick has not touched the loop itself)
    def stuck_tasks() -> None:
        if "watchdog" in status or not _truthy(_setting(cfg, "watchdog", True), True):
            return
        from . import stuck

        done_now = stuck.check(conn, cfg, now, procs=list_processes, stop=_stop_task, start=_start_task,
                               loop_pids=lambda table: find_loop_pids(lambda: list(table)))
        if done_now:
            status["stuck"] = done_now
            if any(d["task"] == "loop" for d in done_now):
                mark_started()

    guard("stuck tasks", stuck_tasks)

    # 4. auto-unmute
    heads = guard("heads", lambda: _heads(cfg, run_git, errors), ("", ""))
    unmuted, exhausted = guard("auto-unmute", lambda: auto_unmute(conn, cfg, now, heads), ([], set()))

    # 5. status
    alive, pids = guard("loop check", lambda: _pids(alive_fn()), (False, []))
    chosen: list[Any] = []
    view = guard("status copy", lambda: appdata.readable(conn, errors), conn)  # AD26, AD27
    try:
        status.update({
            "ops_head": heads[0], "engine_head": heads[1],
            "loop": {"alive": alive, "pids": pids},
            "paused": cfg.paused,
            "muted": guard("muted lanes", lambda: _muted(view, exhausted), None),
            "auto_unmute": unmuted,
            "posts_today": guard("posts today", lambda: _posts_today(view, cfg, now), None),
            "clips": guard("clip counts", lambda: _clip_counts(view, now), {}),
            "free_gb": guard("free space", lambda: _free_gb(cfg), {}),
            "events": guard("events", lambda: _events(conn, cfg), []),
            "commands": results,
            "post_plan": guard("post plan", lambda: _post_plan(view, cfg, now), []),
            "campaigns": guard("campaigns", lambda: _campaigns(view, now, chosen), []),
            "sources": guard("sources", lambda: _sources(view, now), {}),
            "sync": guard("sync", lambda: _sync_status(view), {}),
            "recent_posts": guard("recent posts", lambda: _recent_posts(view), []),
            "earnings": guard("earnings", lambda: _earnings(view), {}),
            "blocks": guard("blocks", lambda: _blocks(view, cfg, now), None),
            "appeals": guard("appeals", lambda: _appeals_status(view, cfg, now), {}),
            "quality": guard("quality", lambda: postquality.summary(view, cfg, now), {}),
        })
        guard("app data", lambda: appdata.add(status, view, cfg, now, chosen))  # fields for the desktop app (AD1)
        guard("public accounts", lambda: _ensure_public_accounts(status, cfg, view))  # AC7
    finally:
        if view is not conn:
            view.close()
    status["errors"] = errors
    guard("thumbnail names", lambda: thumbnails.attach_published(
        status, cfg.home, appdata.MAX_BYTES - len(appdata.encode(status).encode("utf-8")),
    ))
    guard("write status", lambda: _write_json(status_path(cfg), status))

    def remaining() -> float:
        return budget_s - (clock() - started)

    def budget_git(args: Sequence[str], cwd: Path, timeout_s: float | None = None) -> tuple[int, str, str]:
        """run_git for the publish steps: refuses once the budget is used up, caps a call at what is left."""
        left = remaining()
        if left <= 0:
            return 125, "", f"{BUDGET_TEXT} {_label(args)}"
        limit = step_timeout(args) if timeout_s is None else timeout_s
        return call_git(run_git, args, cwd, min(limit, max(left, 1.0)))

    def do_publish() -> None:
        if remaining() <= 0:
            errors.append(f"{BUDGET_TEXT} publish")
            return
        res = publish(status) if publish is not None else publish_status(status, repo, budget_git)
        ok, text = _ok_text(res)
        if not ok:
            log_event(cfg, STAGE, "warn", "status publish failed", error=_clean(text, 200))
            if is_timeout_text(text) or text.startswith(BUDGET_TEXT):
                errors.append(_clean(text, 200))

    n_errors = len(errors)
    try:
        do_publish()
    except subprocess.TimeoutExpired as e:
        limit = float(e.timeout) if isinstance(e.timeout, (int, float)) else PUSH_TIMEOUT_S
        text = f"publish timed out after {_secs(limit)} s"
        log_event(cfg, STAGE, "warn", "status publish failed", error=text)
        errors.append(text)
    except Exception as e:  # noqa: BLE001  (a push failure is logged only)
        log_event(cfg, STAGE, "warn", "status publish failed", error=_clean(repr(e), 200))
    if len(errors) > n_errors:  # a timeout or the budget stopped the publish: keep the local copy honest
        guard("write status", lambda: _write_json(status_path(cfg), status))
    return status


# ---- Mac side: send and status ---------------------------------------------------------------------------------

def append_command(action: str, args: Sequence[str] = (), path: Path | None = None,
                   now: datetime | None = None) -> dict[str, Any]:
    """Append a command with a fresh id to commands.json (not committed). Raises ValueError for a refused command."""
    cmd = {"id": f"{_aware(now or datetime.now(timezone.utc)):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}",
           "action": action, "args": list(args)}
    bad = validate(cmd)
    if bad:
        raise ValueError(bad)
    p = path or commands_path()
    cmds, err = read_commands(p)
    if err:
        raise ValueError(err)
    cmds.append(cmd)
    _write_json(p, {"commands": cmds})
    return cmd


def _age(then: datetime, now: datetime) -> str:
    s = max(0, int((_aware(now) - then).total_seconds()))
    if s < 90:
        return f"{s} s"
    if s < 5400:
        return f"{s // 60} min"
    if s < 172800:
        return f"{s / 3600:.1f} h"
    return f"{s // 86400} days"


def format_status(st: dict[str, Any], now: datetime | None = None) -> str:
    """A short readable summary of a status dict, with its age."""
    now = _aware(now or datetime.now(timezone.utc))
    t = _parse_time(st.get("time"))
    lines = [f"PC status from {st.get('time', '?')}" + (f" ({_age(t, now)} ago)" if t else "")]
    if t and now - t > timedelta(minutes=15):
        lines.append("WARNING: the status is older than 15 minutes; the PC may be off or the remote task is not running")
    loop = st.get("loop") or {}
    pids = loop.get("pids") or []
    lines.append(f"loop: {'running' if loop.get('alive') else 'NOT running'}" + (f" (pids {', '.join(map(str, pids))})" if pids else "")
                 + (", paused by owner" if st.get("paused") else ""))
    lines.append(f"heads: ops {str(st.get('ops_head') or '?')[:10]}, engine {str(st.get('engine_head') or '?')[:10]}")
    if "posts_today" in st and st["posts_today"] is None:
        lines.append("posts today: unknown")
    else:
        posts = st.get("posts_today") or {}
        lines.append("posts today: " + (", ".join(f"{k} {v}" for k, v in posts.items()) if posts else "none"))
    clips = st.get("clips") or {}
    held = clips.get("held")
    unpostable = clips.get("unpostable")
    lines.append(f"clips: {clips.get('ready', 0)} ready, {clips.get('blocked', 0)} blocked"
                 + (f", {held} held" if held else "")
                 + (f", {unpostable} unpostable" if unpostable else ""))
    srcs = st.get("sources")
    if srcs and isinstance(srcs, dict):
        parts = [
            f"{name} {sc.get('live', 0)} live, {sc.get('joined', 0)} joined, "
            f"{sc.get('ready_clips', 0)} ready_clips, {sc.get('posted', 0)} posted"
            for name, sc in srcs.items() if isinstance(sc, dict)
        ]
        if parts:
            lines.append("sources: " + "; ".join(parts))
    sync_st = st.get("sync")
    if sync_st and isinstance(sync_st, dict):
        sparts = []
        for name, info in sync_st.items():
            if not isinstance(info, dict):
                continue
            if info.get("enabled") is False:
                reason = info.get("reason") or "off"
                sparts.append(f"{name} {reason}")
            else:
                last = info.get("last_synced_at") or "never"
                sparts.append(f"{name} {last}")
        if sparts:
            lines.append("sync: " + "; ".join(sparts))
    plan = st.get("post_plan")
    if plan is not None:
        lines.append("post plan:")
        for p in plan:
            who = f"{p.get('account')}" + (f" [{p['phase']}]" if p.get("phase") else "")
            lines.append(f"  {who}: would post {p.get('clip')} ({p.get('campaign')})"
                         + (f", {p['reason']}" if p.get("reason") else "")
                         if p.get("action") == "would_post" else f"  {who}: skip, {p.get('reason', '')}")
    camps = st.get("campaigns")
    if camps is not None:
        lines.append("campaigns:")
        for c in camps:
            lines.append(f"  {c.get('title')} [{c.get('status')}]"
                         + (f" ({c['source']})" if c.get("source") else "")
                         + f" ready {c.get('ready', 0)}, posted {c.get('posted', 0)}"
                         + (f", min_eng {c['min_engagement_pct']}%" if c.get("min_engagement_pct") is not None else "")
                         + (", requires sound" if c.get("requires_sound") else "")
                         + (f", blocked: {c['blocked']}" if c.get("blocked") else "")
                         + (f", warning: {c['warnings']}" if c.get("warnings") else "")
                         + (f", rejects: {c['rejects']}" if c.get("rejects") else ""))
    blocks = st.get("blocks")
    if "blocks" in st and blocks is None:
        lines.append("blocks: unknown")
    elif blocks:
        lines.append("blocks:")
        for b in blocks:
            lines.append(f"  {b.get('account')}: {b.get('kind')} until {b.get('until')}"
                         + (f", {b['detail']}" if b.get("detail") else ""))
    ap = st.get("appeals")
    if isinstance(ap, dict) and (ap.get("total") or ap.get("changes")):
        bc = ap.get("counts") or {}
        lines.append(
            f"appeals ({ap.get('mode', 'ask')}): {ap.get('total', 0)} total"
            + (", " + ", ".join(f"{k} {v}" for k, v in sorted(bc.items())) if bc else "")
        )
        for ch in (ap.get("changes") or [])[:5]:
            lines.append(f"  change [{ch.get('category', '')}] {ch.get('action', '')}: {ch.get('detail', '')}")
    earn = st.get("earnings")
    if earn:
        lines.append(f"earnings: {earn.get('posts', 0)} posts, {earn.get('tracked', 0)} tracked, {earn.get('views', 0)} views, "
                     f"est ${float(earn.get('est_usd') or 0):.2f}, paid ${float(earn.get('paid_usd') or 0):.2f}, "
                     f"{earn.get('rejected', 0)} rejected")
    recent = st.get("recent_posts")
    if recent is not None:
        lines.append("recent posts:")
        for r in recent:
            lines.append(f"  {r.get('posted_at')} {r.get('account')} {r.get('status')}, submission {r.get('submission')}"
                         + (f" ({r['submission_ref']})" if r.get("submission_ref") else "")
                         + (f", {r['views']} views" if r.get("views") is not None else "")
                         + (f" {r['url']}" if r.get("url") else ""))
    free = st.get("free_gb") or {}
    lines.append("free space: " + (", ".join(f"{k} {v} GB" for k, v in free.items()) if free else "unknown"))
    if "muted" in st and st["muted"] is None:
        lines.append("muted lanes: unknown")
    else:
        muted = st.get("muted") or []
        lines.append(f"muted lanes: {len(muted)}")
        for m in muted:
            lines.append(f"  {m.get('sig')} {m.get('lane')} [{m.get('status')}] {m.get('error', '')}"
                         + (f" ({m['auto_unmute']})" if m.get("auto_unmute") else ""))
    if st.get("auto_unmute"):
        lines.append("auto-unmuted this tick: " + ", ".join(st["auto_unmute"]))
    if st.get("watchdog"):
        lines.append(f"watchdog started the loop: {st['watchdog'].get('text', '')}")
    for c in st.get("commands") or []:
        lines.append(f"command {c.get('id')} {c.get('action')}: {'ok' if c.get('ok') else 'FAILED'} {c.get('text', '')}")
    for e in st.get("errors") or []:
        lines.append(f"error: {e}")
    return "\n".join(lines)


# ---- CLI ---------------------------------------------------------------------------------------------------------

def cmd_remote_tick(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    try:
        st = tick(conn, cfg)
    finally:
        conn.close()
    n = len(st.get("commands") or [])
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if st.get("skipped"):
        print(f"{stamp} remote tick skipped, dependency restart in progress")
        return 0
    thumbnail_publish.launch(cfg.home, cfg.db_path, ops_root(), status_path(cfg))
    print(f"{stamp} remote tick: loop {'running' if (st.get('loop') or {}).get('alive') else 'not running'}, "
          f"{n} command(s) run, {len(st.get('errors') or [])} error(s)")
    return 0


def cmd_remote_send(cfg: Config, a: argparse.Namespace) -> int:
    try:
        cmd = append_command(a.action, a.args)
    except ValueError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    print(f"queued {cmd['id']}: {cmd['action']} {' '.join(cmd['args'])}".rstrip())
    print(f"not committed: commit and push {commands_path()} for the PC to pick it up")
    return 0


def cmd_remote_status(cfg: Config, a: argparse.Namespace) -> int:
    st, err = read_status()
    if st is None:
        print(f"error: {err}", file=sys.stderr)
        return 1
    print(json.dumps(st, indent=2, sort_keys=True) if getattr(a, "json", False) else format_status(st))
    return 0


def register(sub: Any) -> None:
    """Add `remote` (tick, send, status) to the top level subparsers of cli.build_parser."""
    rp = sub.add_parser("remote", help="remote desk: allowlisted commands and a status through the ops repo")
    rsub = rp.add_subparsers(dest="remote_cmd", metavar="action")
    s = rsub.add_parser("tick", help="PC: pull, run new commands, watchdog, write and publish the status")
    s.set_defaults(fn=cmd_remote_tick)
    s = rsub.add_parser("send", help="Mac: append a command to commands.json (not committed)")
    s.add_argument("action", choices=sorted(ALLOWED_ACTIONS))
    s.add_argument("args", nargs="*")
    s.set_defaults(fn=cmd_remote_send)
    s = rsub.add_parser("status", help="Mac: fetch the PC status from the pc-status branch and print it")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_remote_status)
    rp.set_defaults(fn=lambda cfg, a, _p=rp: (_p.print_help(), 0)[1])
