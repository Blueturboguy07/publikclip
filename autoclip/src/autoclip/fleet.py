"""Autonomous daily fleet health audit & watchdog across all active YouTube and Instagram accounts.

Audits every active account for:
- posts in the last 24h / 72h / 7d
- matching ready clip count (`scan_clips`)
- `explain_next_slot` schedule & warmup (`NO_POST_DAYS`) status
- active login / challenge / captcha / action_blocked blocks
- `pending_joined` niche deadlocks

Writes atomic JSON to `~/.autoclip/fleet_health.json` from the loop at most every 6 hours, and powers
`autoclip fleet-status` & `autoclip fleet-watchdog`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from . import db, niche as nichemod, warmup
from .config import Account, Config
from .post import pacing

BLOCKING_EVENT_KINDS = frozenset(
    {"login_required", "needs_login", "challenge", "captcha", "action_blocked", "blocked", "suspended"}
)
STALLED_THRESHOLD_H = 24.0
STARVED_HORIZON_H = 12.0


def _aware_utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return _aware_utc(dt).isoformat() if dt is not None else None


def _parse_ts(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return _aware_utc(dt)
    except ValueError:
        return None


def _latest_blocking_event(conn: sqlite3.Connection, account_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT ts, kind, detail FROM account_events WHERE account_id=? ORDER BY ts DESC LIMIT 1",
        (account_id,),
    ).fetchone()
    if row is None:
        return None
    kind = str(row["kind"] or "").strip().lower()
    if kind in BLOCKING_EVENT_KINDS:
        return {"ts": row["ts"], "kind": kind, "detail": row["detail"] or ""}
    return None


def _post_counts(conn: sqlite3.Connection, account_id: str, now_utc: datetime) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT posted_at FROM posts WHERE account_id=? AND status IN ('published', 'posted') ORDER BY posted_at DESC",
        (account_id,),
    ).fetchall()
    c24 = 0
    c72 = 0
    c7d = 0
    last_dt: datetime | None = None
    cut_24 = now_utc - timedelta(hours=24)
    cut_72 = now_utc - timedelta(hours=72)
    cut_7d = now_utc - timedelta(days=7)
    for r in rows:
        dt = _parse_ts(r["posted_at"])
        if dt is None:
            continue
        if last_dt is None or dt > last_dt:
            last_dt = dt
        if dt >= cut_24:
            c24 += 1
        if dt >= cut_72:
            c72 += 1
        if dt >= cut_7d:
            c7d += 1
    hours_since = round((now_utc - last_dt).total_seconds() / 3600.0, 2) if last_dt is not None else None
    return {
        "posts_24h": c24,
        "posts_72h": c72,
        "posts_7d": c7d,
        "last_post_at": _iso(last_dt),
        "hours_since_last_post": hours_since,
    }


def _audit_account(
    conn: sqlite3.Connection,
    cfg: Config,
    acct: Account,
    now_utc: datetime,
    active_platforms: set[str],
    scan_clips_fn: Any,
) -> dict[str, Any]:
    tz = pacing.zone(cfg)
    local_day = now_utc.astimezone(tz).date()
    age_days: int | None = (local_day - acct.created_at).days if acct.created_at is not None else None
    no_post_days = pacing._no_post_days(acct)
    in_warmup = age_days is not None and age_days < no_post_days
    sched = pacing.schedule_state(conn, cfg, acct, now_utc)
    if sched is not None:  # its first day is the schedule's, whatever the account's age
        age_days, no_post_days = (local_day - acct.schedule_start).days, 0
        in_warmup = sched["phase"] == "none"

    block_hours = float(getattr(cfg, "block_hours", 48.0) or 48.0)
    stop_end, _half_end = db.block_windows(conn, acct.id, block_hours)
    window_blocked = stop_end is not None and _aware_utc(stop_end) > now_utc
    block_evt = _latest_blocking_event(conn, acct.id)
    blocked = bool(window_blocked or block_evt is not None)

    cands, _stats = scan_clips_fn(conn, acct, now_utc, active_platforms=active_platforms, mark=False, hold_stopped=False)
    ready_clips = len(cands)
    if sched is not None and "warmup" in sched["open"]:
        ready_clips = len(warmup.ready(conn, cfg, acct, now=now_utc)[0]) or (ready_clips if "paid" in sched["open"] else 0)

    slot, slot_reason = pacing.explain_next_slot(conn, cfg, acct.id, now_utc)
    slot_utc = _aware_utc(slot) if slot is not None else None
    slot_due_within_12h = (
        slot_utc is not None and (slot_utc - now_utc).total_seconds() <= STARVED_HORIZON_H * 3600.0
    )

    counts = _post_counts(conn, acct.id, now_utc)
    past_warmup_hours = (
        ((age_days - no_post_days) * 24.0) if age_days is not None else None
    )

    # Determine status with strict precedence: blocked > warmup > starved > stalled > healthy
    if blocked:
        status = "blocked"
    elif in_warmup:
        status = "warmup"
    elif ready_clips == 0 and (slot_due_within_12h or counts["posts_24h"] == 0):
        status = "starved"
    elif counts["posts_24h"] == 0 and (
        (counts["hours_since_last_post"] is not None and counts["hours_since_last_post"] > STALLED_THRESHOLD_H)
        or (counts["last_post_at"] is None and (past_warmup_hours is None or past_warmup_hours >= STALLED_THRESHOLD_H))
    ):
        status = "stalled"
    else:
        status = "healthy"

    return {
        "account_id": acct.id,
        "platform": acct.platform,
        "handle": acct.handle,
        "niche": acct.niche,
        "lane": nichemod.account_lane(acct.niche),
        "active": bool(acct.active),
        "age_days": age_days,
        "in_warmup": in_warmup,
        "blocked": blocked,
        "blocked_until": _iso(stop_end) if window_blocked else None,
        "blocking_event": block_evt,
        "ready_clips": ready_clips,
        "next_slot": _iso(slot_utc),
        "next_slot_reason": slot_reason,
        "status": status,
        **({"phase": sched["phase"], "next_kind": sched["next_kind"] or "", "schedule_note": pacing.schedule_note(conn, cfg, acct, now_utc),
            "warmups_needed": warmup.needed(conn, cfg, acct, now_utc)} if sched is not None else {}),
        **counts,
    }


def fleet_report(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Audit every active account and pending_joined deadlock state."""
    from . import loop as loopmod

    now_utc = _aware_utc(now or datetime.now(timezone.utc))
    active = cfg.active_accounts()
    active_platforms = {a.platform for a in active}

    account_rows = [
        _audit_account(conn, cfg, acct, now_utc, active_platforms, loopmod.scan_clips)
        for acct in active
    ]

    # Pending-joined deadlock inspection per lane
    pending_ids = loopmod.pending_joined(conn, now_utc)
    pending_by_lane: dict[str, list[str]] = {}
    for cid in pending_ids:
        camp = db.get_campaign(conn, cid)
        lane = nichemod.campaign_lane(camp) if camp is not None else "general"
        pending_by_lane.setdefault(lane, []).append(cid)

    starved_lanes = {r["lane"] for r in account_rows if r["status"] == "starved"}
    deadlocked_lanes = sorted(lane for lane in starved_lanes if pending_by_lane.get(lane))

    alerts: list[str] = []
    for r in account_rows:
        aid = r["account_id"]
        plat = r["platform"]
        st = r["status"]
        if st == "blocked":
            ev = r["blocking_event"]
            why = f"{ev['kind']}: {ev['detail']}".strip(": ") if ev else f"blocked until {r['blocked_until']}"
            alerts.append(f"BLOCKED {aid} ({plat}): {why}")
        elif st == "starved":
            alerts.append(
                f"STARVED {aid} ({plat}, lane={r['lane']}): 0 ready clips "
                f"(posts_24h={r['posts_24h']}, next_slot={r['next_slot'] or r['next_slot_reason']})"
            )
        elif st == "stalled":
            hrs = r["hours_since_last_post"]
            age_txt = f"{hrs:.1f}h since last post" if hrs is not None else "never posted"
            alerts.append(
                f"STALLED {aid} ({plat}, lane={r['lane']}): 0 posts in 24h ({age_txt}, ready_clips={r['ready_clips']})"
            )

    for lane in deadlocked_lanes:
        alerts.append(
            f"DEADLOCK lane={lane}: starved account(s) blocked by pending_joined={pending_by_lane[lane]}"
        )

    counts_by_status = {
        "healthy": sum(1 for r in account_rows if r["status"] == "healthy"),
        "warmup": sum(1 for r in account_rows if r["status"] == "warmup"),
        "starved": sum(1 for r in account_rows if r["status"] == "starved"),
        "stalled": sum(1 for r in account_rows if r["status"] == "stalled"),
        "blocked": sum(1 for r in account_rows if r["status"] == "blocked"),
    }

    return {
        "ts": _iso(now_utc),
        "paused": bool(getattr(cfg, "paused", False)),
        "ok": len(alerts) == 0,
        "active_accounts": len(account_rows),
        "inactive_accounts": max(0, len(cfg.accounts or []) - len(account_rows)),
        "counts": counts_by_status,
        "accounts": account_rows,
        "pending_joined_ids": pending_ids,
        "pending_joined_by_lane": pending_by_lane,
        "deadlocked_lanes": deadlocked_lanes,
        "alerts": alerts,
    }


def write_fleet_health(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime | None = None,
    *,
    path: Path | None = None,
) -> dict[str, Any]:
    """Compute fleet health report and atomically write it to `~/.autoclip/fleet_health.json`."""
    report = fleet_report(conn, cfg, now)
    out_path = Path(path) if path is not None else (Path(cfg.home) / "fleet_health.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp_path, out_path)
    return report


def format_fleet_status(report: dict[str, Any]) -> str:
    """Format a concise human-readable fleet health summary and alert list."""
    c = report.get("counts") or {}
    header = (
        f"Fleet Health: {'OK' if report.get('ok') else 'ALERT'} | "
        f"active={report.get('active_accounts', 0)} "
        f"(healthy={c.get('healthy', 0)}, warmup={c.get('warmup', 0)}, "
        f"starved={c.get('starved', 0)}, stalled={c.get('stalled', 0)}, blocked={c.get('blocked', 0)})"
    )
    lines = [header]
    for acct in report.get("accounts") or []:
        lines.append(
            f"  - {acct['account_id']:<18} [{acct['status']:<7}] "
            f"{acct['platform']:<9} lane={acct['lane']:<7} "
            f"ready={acct['ready_clips']:<3} 24h={acct['posts_24h']} 72h={acct['posts_72h']} 7d={acct['posts_7d']} "
            f"next={acct['next_slot'] or acct['next_slot_reason']}"
            + (f" phase={acct['phase']} ({acct['schedule_note']})" if acct.get("phase") else "")
        )
    alerts = report.get("alerts") or []
    if alerts:
        lines.append("Alerts:")
        for msg in alerts:
            lines.append(f"  ! {msg}")
    return "\n".join(lines)
