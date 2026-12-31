"""`autoclip research`, `connections`, `connect` and `disconnect` (docs/RESEARCH.md 8.3).

Exit codes: 0 success (also partial and rate limited runs), 1 usage or contract error, 2 research cannot be imported.
`--json` prints exactly ONE JSON line, last on stdout (the app's run_cli_json takes the last line starting with `{`).
Logs go to the jsonl files, never stdout."""

from __future__ import annotations

import dataclasses
import json
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import db
from ..config import Config, iso, log_event
from . import digest_text, store
from .models import (BadState, CampaignNotEligible, ReferenceNotQueueable, Suggestion, UnknownSuggestion, iso_z)

SCHEMA = 1


class CliError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _now() -> datetime:
    return datetime.now(timezone.utc)


def emit(a: Any, payload: dict[str, Any], human: str | None = None) -> None:
    if getattr(a, "json", False):
        print(json.dumps(payload, default=str, ensure_ascii=False))
    elif human is not None:
        print(human)


def fail(a: Any, code: str, message: str) -> int:
    if getattr(a, "json", False):
        print(json.dumps({"ok": False, "error": code, "message": message}))
    else:
        print(f"error ({code}): {message}", file=sys.stderr)
    return 1


# ---- JSON pieces --------------------------------------------------------------------------------------------------

def suggestion_json(conn, s: Suggestion) -> dict[str, Any]:
    d = s.to_dict()
    camp = db.get_campaign(conn, s.campaign_id)
    out = {k: d[k] for k in ("id", "campaign_id")}
    out["campaign_title"] = camp.title if camp else ""
    out["marketplace"] = camp.source if camp else ""
    for k in ("kind", "url", "title", "channel", "thumbnail", "score", "reason", "moments", "metrics",
              "related_source_url", "status", "stale", "created_at", "updated_at"):
        out[k] = d[k]
    return out


def cooldowns_json(conn, now: datetime) -> list[dict[str, str]]:
    return [{"host": h, "until": iso_z(u) or ""} for h, u in digest_text.cooldown_until(conn, now)]


def listing_json(conn, cfg, now: datetime, rows: list[Suggestion], extra: dict[str, Any] | None = None) -> dict[str, Any]:
    last = store.last_run(conn)
    out: dict[str, Any] = {
        "ok": True, "schema": SCHEMA, "generated_at": iso_z(now),
        "last_run": ({"id": last["id"], "status": last["status"], "finished_at": last["finished_at"],
                      "stats": last["stats"]} if last else None),
        "cooldowns": cooldowns_json(conn, now),
        "suggestions": [suggestion_json(conn, s) for s in rows],
    }
    if extra:
        out.update(extra)
    return out


def block(conn, i: int, s: Suggestion) -> str:
    camp = db.get_campaign(conn, s.campaign_id)
    head = f"{i:>2}. {s.kind}  {s.score:.1f}  {camp.title if camp else s.campaign_id} ({camp.source if camp else '?'})"
    label = "Make clips from" if s.kind == "source" else "Proof clip (look only)"
    lines = [head, f"    {label}: {s.title}  {s.source_url}", f"    Why: {s.reason}"]
    if s.moments:
        lines.append(f"    Moments: {digest_text.moments_text(s.moments, annotate=True)}")
    badges = ("  needs the campaign join first" if s.metrics.get("requires_join") else "") + ("  stale data" if s.stale else "")
    lines.append(f"    id={s.id}  status={s.status}{badges}")
    return "\n".join(lines)


# ---- research -----------------------------------------------------------------------------------------------------

def _scout_first(cfg: Config, conn, sources_arg: str | None, now: datetime) -> dict[str, list[str]]:
    from .. import scout

    if sources_arg:
        names = [x.strip().lower() for x in sources_arg.split(",") if x.strip()]
    else:
        try:
            from .. import connections

            names = [c.marketplace for c in connections.list_connections(conn, cfg) if c.status in ("connected", "unverified")]
        except Exception:  # noqa: BLE001
            names = []
        names = names or scout.enabled_sources(cfg)
    ran: list[str] = []
    stored: list[str] = []
    for name in dict.fromkeys(names):
        last = db.kv_time(conn, f"last:scout:{name}")
        if last is not None and now - (last if last.tzinfo else last.replace(tzinfo=timezone.utc)) < timedelta(hours=1):
            stored.append(name)  # at most one scout read per source per hour: use the stored campaigns
            continue
        one = dataclasses.replace(cfg, settings={**(cfg.settings or {}), "sources": [name]})
        try:
            scout.run(conn, one)
            ran.append(name)
        except Exception as e:  # noqa: BLE001
            log_event(cfg, "research", "warn", f"scout of {name} failed: {type(e).__name__}")
        db.kv_set(conn, f"last:scout:{name}", iso(now))
    return {"ran": ran, "stored": stored}


def cmd_run(cfg: Config, a: Any) -> int:
    from . import run
    from .models import ResearchResult  # noqa: F401

    with closing(db.connect(cfg)) as conn:
        now = _now()
        scout_info: dict[str, list[str]] | None = None
        if getattr(a, "scout", False) and not getattr(a, "offline", False):
            scout_info = _scout_first(cfg, conn, getattr(a, "sources", None), now)
        ids = list(getattr(a, "campaign", None) or []) or None
        res = run(conn, cfg, campaign_ids=ids, limit=getattr(a, "limit", None), offline=getattr(a, "offline", False),
                  refresh=getattr(a, "refresh", False))
        if res.status == "busy":
            return fail(a, "busy", "another research run holds the lock")
        if ids and res.campaigns_considered == 0 and (res.skipped.get("campaign_gated") or res.skipped.get("not_eligible")):
            return fail(a, "campaign_not_eligible", "the campaign is gated, done, ended or not live")
        rows = digest_text.ordered(conn, cfg, now, store.query(conn, statuses=("new", "queued")))[:10]
        run_d = res.to_dict()
        run_d.pop("suggestions", None)
        payload = listing_json(conn, cfg, now, rows, {"run": run_d, "scout": scout_info})
        human = [f"research run {res.run_id}: {res.status}, {res.new} new, {res.updated} updated, {res.expired} expired, "
                 f"{res.requests} requests, {res.cache_hits} cache hits"]
        if res.skipped:
            human.append("skipped: " + ", ".join(f"{k} {v}" for k, v in sorted(res.skipped.items())))
        if res.rate_limited_hosts:
            human.append("slowed down by: " + ", ".join(res.rate_limited_hosts) + " (cooldown, saved results shown)")
        if scout_info and scout_info["stored"]:
            human.append("scout read in the last hour, used stored campaigns: " + ", ".join(scout_info["stored"]))
        for i, s in enumerate(rows, 1):
            human.append(block(conn, i, s))
        if not rows:
            human.append("nothing is gaining speed right now")
        emit(a, payload, "\n".join(human))
        return 0


def _statuses(arg: str | None) -> tuple[str, ...]:
    if not arg:
        return ("new", "queued")
    out = tuple(x.strip() for x in arg.split(",") if x.strip())
    bad = [x for x in out if x not in store.STATUSES]
    if bad:
        raise CliError("bad_args", f"unknown status {','.join(bad)}")
    return out


def cmd_list(cfg: Config, a: Any) -> int:
    with closing(db.connect(cfg)) as conn:
        now = _now()
        kind = getattr(a, "kind", "all")
        if kind not in ("source", "reference", "all"):
            raise CliError("bad_args", "--kind is source, reference or all")
        rows = store.query(conn, campaign_id=getattr(a, "campaign", None), kind=kind, statuses=_statuses(getattr(a, "status", None)))
        rows = digest_text.ordered(conn, cfg, now, rows)[: max(int(getattr(a, "limit", 20) or 20), 0)]
        human = "\n".join(block(conn, i, s) for i, s in enumerate(rows, 1)) or "nothing is gaining speed right now"
        emit(a, listing_json(conn, cfg, now, rows), human)
        return 0


def cmd_show(cfg: Config, a: Any) -> int:
    with closing(db.connect(cfg)) as conn:
        s = store.require(conn, a.id)
        d = suggestion_json(conn, s)
        human = block(conn, 1, s) + "\n    metrics: " + json.dumps(s.metrics, sort_keys=True)
        emit(a, {"ok": True, "schema": SCHEMA, "suggestion": d}, human)
        return 0


def cmd_queue(cfg: Config, a: Any) -> int:
    from . import queue

    with closing(db.connect(cfg)) as conn:
        q = queue(conn, cfg, a.id, mode=getattr(a, "mode", "auto") or "auto")
    d = {"ok": True, **q.to_dict()}
    emit(a, d, f"queued {q.id} ({q.mode}){' (already queued)' if q.already_queued else ''}: {q.source_url}\nhints: {q.hints_file}")
    return 0


def _simple(cfg: Config, a: Any, fn_name: str, verb: str) -> int:
    from . import dismiss, mark_used, restore

    fn = {"dismiss": dismiss, "restore": restore, "mark_used": mark_used}[fn_name]
    with closing(db.connect(cfg)) as conn:
        s = fn(conn, a.id)
        emit(a, {"ok": True, "id": s.id, "status": s.status, "suggestion": suggestion_json(conn, s)}, f"{verb} {s.id}: {s.status}")
        return 0


# ---- connections --------------------------------------------------------------------------------------------------

def _conn_dict(c: Any) -> dict[str, Any]:
    d = c.to_dict() if hasattr(c, "to_dict") else dataclasses.asdict(c)
    return {k: (str(v) if k == "profile_dir" else v) for k, v in d.items()}


def cmd_connections(cfg: Config, a: Any) -> int:
    from .. import connections

    with closing(db.connect(cfg)) as conn:
        chk = getattr(a, "check", None)
        if chk is not None:
            raw_names = list(connections.MARKETPLACES) if chk in ("", "all", True) else [chk]
            names = []
            for n in raw_names:
                canon = connections.canonical_marketplace(n)
                if canon not in connections.MARKETPLACES:
                    raise CliError("unknown_marketplace", f"unknown marketplace {n}")
                names.append(canon)
            refresh_accounts = bool(getattr(a, "accounts", False))
            for n in names:
                connections.check(conn, cfg, n, refresh_accounts=refresh_accounts)
        rows = connections.list_connections(conn, cfg)
    human = "\n".join(f"{c.marketplace:<15} {c.status:<13} {c.detail}" for c in rows)
    emit(a, {"ok": True, "schema": SCHEMA, "connections": [_conn_dict(c) for c in rows]}, human)
    return 0


def cmd_connect(cfg: Config, a: Any) -> int:
    from .. import connections, payout_pages

    if bool(getattr(a, "payouts", False)):
        try:
            site = payout_pages.canonical_site(a.marketplace)
        except ValueError:
            raise CliError("unknown_marketplace", f"unknown marketplace {a.marketplace}")
        with closing(db.connect(cfg)) as conn:
            res = connections.open_payouts(
                conn,
                cfg,
                site,
                timeout_s=float(getattr(a, "timeout_s", 600.0)),
            )
        payload = {
            "ok": bool(res.get("ok")),
            "schema": SCHEMA,
            "marketplace": res.get("marketplace", site),
            "url": res.get("url"),
            "status": res.get("status", "error"),
            "detail": res.get("detail", "error"),
            "synced": bool(res.get("synced")),
        }
        if res.get("earnings") is not None:
            payload["earnings"] = res["earnings"]
        emit(a, payload, f"{payload['marketplace']}: {payload['status']} ({payload['detail']})")
        return 0 if payload["ok"] else 1

    canon = connections.canonical_marketplace(a.marketplace)
    if canon not in connections.MARKETPLACES:
        raise CliError("unknown_marketplace", f"unknown marketplace {a.marketplace}")
    if canon in connections.BOT_BROWSER_FORBIDDEN:
        raise CliError(
            "bot_browser_forbidden",
            "CLIPPING terms (section 4) forbid automated browsers. Open https://clipping.net/c/discover in your normal browser and confirm connection yourself.",
        )
    with closing(db.connect(cfg)) as conn:
        c = connections.connect(
            conn,
            cfg,
            canon,
            timeout_s=float(getattr(a, "timeout_s", 600.0)),
            accounts_page=bool(getattr(a, "accounts", False)),
        )
    emit(a, {"ok": True, "schema": SCHEMA, "marketplace": c.marketplace, "status": c.status, "detail": c.detail,
             "connection": _conn_dict(c)}, f"{c.marketplace}: {c.status} ({c.detail})")
    return 0


def cmd_disconnect(cfg: Config, a: Any) -> int:
    from .. import connections

    canon = connections.canonical_marketplace(a.marketplace)
    if canon not in connections.MARKETPLACES:
        raise CliError("unknown_marketplace", f"unknown marketplace {a.marketplace}")
    with closing(db.connect(cfg)) as conn:
        c = connections.disconnect(conn, cfg, canon, purge=bool(getattr(a, "purge", False)))
    emit(a, {"ok": True, "schema": SCHEMA, "marketplace": c.marketplace, "status": c.status,
             "connection": _conn_dict(c)}, f"{c.marketplace}: {c.status}")
    return 0


# ---- dispatch -----------------------------------------------------------------------------------------------------

ERRORS = {
    UnknownSuggestion: "unknown_suggestion",
    ReferenceNotQueueable: "reference_not_queueable",
    CampaignNotEligible: "campaign_not_eligible",
    BadState: "bad_state",
}


def dispatch(cfg: Config, a: Any) -> int:
    """Run the handler of the parsed command, mapping contract errors to {"ok": false, "error": code} and exit 1."""
    try:
        return int(a.rfn(cfg, a) or 0)
    except CliError as e:
        return fail(a, e.code, e.message)
    except tuple(ERRORS) as e:
        return fail(a, ERRORS[type(e)], str(e) or ERRORS[type(e)])


def cmd_bare(cfg: Config, a: Any) -> int:
    """`autoclip research` with no subcommand: run, then print the top 10."""
    a.campaign, a.limit, a.offline, a.refresh, a.scout, a.sources = None, None, False, False, False, None
    return cmd_run(cfg, a)


HANDLERS = {
    "run": cmd_run, "list": cmd_list, "show": cmd_show, "queue": cmd_queue,
    "dismiss": lambda cfg, a: _simple(cfg, a, "dismiss", "dismissed"),
    "restore": lambda cfg, a: _simple(cfg, a, "restore", "restored"),
    "mark-used": lambda cfg, a: _simple(cfg, a, "mark_used", "marked used"),
}
