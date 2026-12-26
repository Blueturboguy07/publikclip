"""Restart a hung `autoclip-loop` or `autoclip-fixer`, and only those two.

Called from the five-minute remote tick, next to the check that starts a dead loop. A task counts as stuck only when
its heartbeat in the state database is old, is still the same one at a later look, and nothing is being rendered,
downloaded or posted (for the fixer: no fix attempt holds its lock). An owner's PAUSE is respected, and after a few
restarts in one day it stops trying and tells the owner instead.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from . import db
from .config import Config, log_event

STAGE = "stuck"
LOOP_HEARTBEAT = "heartbeat"
FIXER_HEARTBEAT = "fixer:heartbeat"
STALE = {"loop": timedelta(minutes=30), "fixer": timedelta(hours=1)}  # a post keeps the loop's tick busy for up to ~20 min
CONFIRM = timedelta(minutes=9)  # the same old heartbeat must be seen again after this long (sleep, boot, a slow tick)
MAX_PER_DAY = 3
_FIXER_CMD = re.compile(r"\bautoclip(?:\.exe)?[\"']?\s+fixes\s+watch\b", re.I)
_RENDER_CMD = re.compile(r"\bffmpeg(?:\.exe)?\b|\bpublikclip(?:\.exe)?[\"']?\s+--jsonl\b|\byt[-_]dlp\b", re.I)

Procs = Sequence[tuple[int, str]]


def work_in_progress(procs: Procs, home: Path) -> str | None:
    """What the loop is still doing: "post" (a browser on one of the bot's profiles), "render", or None."""
    profiles = str(Path(home) / "profiles").replace("/", "\\").lower()
    for _pid, cmd in procs:
        if profiles in (cmd or "").replace("/", "\\").lower():
            return "post"
    return "render" if any(_RENDER_CMD.search(cmd or "") for _pid, cmd in procs) else None


def fixer_pids(procs: Procs) -> list[int]:
    return sorted(p for p, cmd in procs if _FIXER_CMD.search(cmd or ""))


def fixer_busy(home: Path) -> bool:
    """True while a fix attempt holds fixes/fixer.lock."""
    from . import fixer

    lock = fixer._Lock(Path(home) / "fixes" / "fixer.lock")
    if not lock.acquire():
        return True
    lock.release()
    return False


def confirmed_stale(conn: Any, name: str, heartbeat_key: str, now: datetime) -> datetime | None:
    """The heartbeat when it is old and was already seen just as old CONFIRM ago, else None."""
    beat = db.kv_time(conn, heartbeat_key)
    if beat is None:
        return None
    beat = beat if beat.tzinfo else beat.replace(tzinfo=timezone.utc)
    key = f"stuck:{name}:seen"
    if now - beat < STALE[name]:
        return None
    try:
        seen = json.loads(db.kv_get(conn, key, "") or "{}")
        first = datetime.fromisoformat(seen["at"]) if seen.get("beat") == beat.isoformat() else None
    except (ValueError, TypeError, KeyError, AttributeError):
        first = None
    if first is None or first > now:
        db.kv_set(conn, key, json.dumps({"beat": beat.isoformat(), "at": now.isoformat()}))
        return None
    return beat if now - first >= CONFIRM else None


def check(
    conn: Any, cfg: Config, now: datetime, *, procs: Callable[[], Procs], loop_pids: Callable[[Procs], list[int]],
    stop: Callable[[str, Sequence[int]], Any], start: Callable[[str], tuple[bool, str]],
    busy_fixer: Callable[[Path], bool] = fixer_busy,
) -> list[dict[str, Any]]:
    """One look at both tasks. Returns what was restarted (or given up on)."""
    out: list[dict[str, Any]] = []
    if cfg.paused:
        return out
    for name, key in (("loop", LOOP_HEARTBEAT), ("fixer", FIXER_HEARTBEAT)):
        beat = confirmed_stale(conn, name, key, now)
        if beat is None:
            continue
        table = list(procs())
        if not table:
            continue  # the process list could not be read: never guess
        doing = work_in_progress(table, cfg.home) if name == "loop" else ("fix attempt" if busy_fixer(cfg.home) else None)
        if doing:
            log_event(cfg, STAGE, "info", f"{name} heartbeat is old but a {doing} is in progress, left alone",
                      heartbeat=beat.isoformat())
            continue
        count_key = f"stuck:{name}:{now.date().isoformat()}"
        done = int(db.kv_get(conn, count_key, "0") or 0)
        if done >= MAX_PER_DAY:
            if done == MAX_PER_DAY:
                db.kv_set(conn, count_key, done + 1)
                log_event(cfg, STAGE, "error", f"autoclip-{name} hangs again after {MAX_PER_DAY} restarts today, "
                          "not restarted any more", notify_owner=True)
                out.append({"task": name, "ok": False, "text": "restart limit reached"})
            continue
        db.kv_set(conn, count_key, done + 1)
        stop(name, loop_pids(table) if name == "loop" else fixer_pids(table))
        ok, text = start(name)
        db.kv_set(conn, f"stuck:{name}:seen", "")
        log_event(cfg, STAGE, "warn", f"autoclip-{name} was stuck, restarted it", ok=ok, text=str(text)[:200],
                  heartbeat=beat.isoformat(), notify_owner=True)
        out.append({"task": name, "ok": bool(ok), "text": str(text)[:200]})
    return out
