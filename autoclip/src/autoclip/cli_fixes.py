"""`autoclip fixes ...` and `autoclip learn ...` command handlers (docs/SELF_IMPROVE.md 4.16). Registered from cli.py.

Plain text unless --json. Unknown or ambiguous fix ids exit 1. No em dashes in any output (H7).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from . import db, learn, profit, selfheal
from .config import Config

EM = chr(0x2014)

# `fixes watch` clock and sleep, replaceable by tests so cycles run without waiting.
_sleep = time.sleep


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _say(text: str = "") -> None:
    print(selfheal.strip_controls(str(text)).replace(EM, ", "))


def _err(text: str) -> None:
    print(selfheal.strip_controls(str(text)).replace(EM, ", "), file=sys.stderr)


def _resolve(conn: Any, raw: str) -> str | None:
    try:
        return selfheal.resolve_sig(conn, raw)
    except KeyError:
        _err(f"error: unknown fix id {raw}")
    except ValueError as e:
        msg = str(e)
        if msg.startswith("ambiguous"):
            _err(f"error: {msg}")
        elif conn.execute("SELECT 1 FROM fix_signatures WHERE sig=?", (raw,)).fetchone():
            return raw
        else:
            _err(f"error: unknown fix id {raw}")
    return None


_DISPLAY_TEXT = ("error_norm", "error_type", "note")


def _clean_row(r: Any) -> dict[str, Any]:
    """The signature row for display: text fields written by an older build may still hold raw message text."""
    d = {k: r[k] for k in r.keys()}
    for k, v in list(d.items()):
        if isinstance(v, str):
            d[k] = selfheal.display_text(selfheal.redact(v)) if k in _DISPLAY_TEXT else selfheal.strip_controls(v)
    return d


def _clean_attempt(d: dict[str, Any]) -> dict[str, Any]:
    for k in ("tests_summary", "diff_stat", "violations"):
        if isinstance(d.get(k), str):
            d[k] = selfheal.display_text(selfheal.redact(d[k]))
    return d


def _row_dict(conn: Any, r: Any) -> dict[str, Any]:
    d = _clean_row(r)
    att = conn.execute("SELECT status, branch, head_sha, tests_summary, pushed FROM fix_attempts WHERE sig=? "
                       "ORDER BY id DESC LIMIT 1", (r["sig"],)).fetchone()
    d["latest_attempt"] = _clean_attempt({k: att[k] for k in att.keys()}) if att else None
    b = conn.execute("SELECT path FROM fix_bundles WHERE sig=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                     (r["sig"],)).fetchone()
    d["bundle_path"] = b["path"] if b else None
    return d


# ---- fixes ------------------------------------------------------------------------------------------------------

def cmd_fixes_list(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    q = "SELECT * FROM fix_signatures"
    args: list[Any] = []
    if a.status:
        q += " WHERE status=?"
        args.append(a.status)
    rows = conn.execute(q + " ORDER BY last_seen DESC, sig", args).fetchall()
    if a.json:
        _say(json.dumps([_row_dict(conn, r) for r in rows], default=str))
        return 0
    _say(f"{'SIG':<12} {'STATUS':<14} {'LANE':<22} {'COUNT':>5} {'LAST_SEEN':<25} ERROR")
    for r in rows:
        c = _clean_row(r)
        err = " ".join(f"{c['error_type'] or ''}: {c['error_norm'] or ''}".split())[:60]
        _say(f"{r['sig']:<12} {r['status']:<14} {r['lane']:<22} {r['count']:>5} {r['last_seen']:<25} {err}")
    return 0


def cmd_fixes_show(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    sig = _resolve(conn, a.id)
    if sig is None:
        return 1
    row = conn.execute("SELECT * FROM fix_signatures WHERE sig=?", (sig,)).fetchone()
    attempts = [_clean_attempt(dict(r)) for r in conn.execute("SELECT * FROM fix_attempts WHERE sig=? ORDER BY id", (sig,))]
    promos = [dict(r) for r in conn.execute("SELECT * FROM fix_promotions WHERE sig=? ORDER BY id", (sig,))]
    info = _row_dict(conn, row)
    if a.json:
        _say(json.dumps({"signature": info, "attempts": attempts, "promotions": promos}, default=str))
        return 0
    _say(f"signature {sig}")
    row = _clean_row(row)
    for k in ("status", "stage", "lane", "classification", "error_type", "error_norm", "top_frame", "repo", "count",
              "cycle", "first_seen", "last_seen", "muted_at", "note"):
        _say(f"  {k}: {row[k]}")
    _say(f"  bundle: {info['bundle_path']}")
    _say(f"attempts: {len(attempts)}")
    for at in attempts:
        _say(f"  #{at['id']} {at['status']} branch={at['branch']} head={at['head_sha']} pushed={at['pushed']} "
             f"tests={at['tests_summary']!r}")
    _say(f"promotions: {len(promos)}")
    for p in promos:
        _say(f"  #{p['id']} merged={p['merged_sha']} base={p['base_branch']} pushed={p['pushed']} "
             f"picked_up={p['picked_up_at']} verified={p['verified_at']}")
    return 0


def cmd_fixes_run(cfg: Config, a: argparse.Namespace) -> int:
    from . import fixer

    conn = db.connect(cfg)
    sig = None
    if a.sig:
        sig = _resolve(conn, a.sig)
        if sig is None:
            return 1
    try:
        outs = fixer.run(conn, cfg, sig=sig, limit=a.limit, dry_run=a.dry_run)
    except fixer.FixerRefused as e:
        _err(f"refused: {e}")
        return 2
    except Exception as e:  # noqa: BLE001
        _err(f"error: {type(e).__name__}: {e}")
        return 1
    if a.json:  # always one JSON document (a list, empty when there is nothing to run), like `fixes list --json`
        _say(json.dumps([dataclasses.asdict(o) for o in outs], default=str))
        return 0
    if not outs:
        _say("no candidates")
        return 0
    for o in outs:
        _say(f"{o.sig} {o.status} branch={o.branch} tests=\"{o.tests_summary}\" pushed={int(o.pushed)}")
    return 0

WATCH_MIN_INTERVAL = 30
WATCH_DEFAULT_INTERVAL = 300
WATCH_DEFAULT_MAX_PER_HOUR = 6
WATCH_BATCH = 3  # same default as `fixes run --limit`


def _watch_cycle(cfg: Config, started: list[datetime], max_per_hour: int) -> None:
    """One watch cycle: pick candidates like `fixes run`, run the fixer, notify once per ready attempt."""
    from . import fixer

    now = _now()
    started[:] = [t for t in started if now - t < timedelta(hours=1)]
    conn = db.connect(cfg)
    try:
        from . import autopromote

        note = autopromote.follow_up(conn, cfg, now)
        if note:
            _say(f"watched fix: {note}")
        if not fixer._candidates(conn, cfg, None, WATCH_BATCH, now):
            _say("no candidates")
            return
        remaining = max_per_hour - len(started)
        if remaining <= 0:
            _say("rate limit reached")
            return
        try:
            outs = fixer.run(conn, cfg, limit=min(WATCH_BATCH, remaining))
        except fixer.FixerRefused as e:
            _say(f"refused: {e}")
            selfheal.log_event(cfg, "selfheal", "warn", f"fixes watch: refused: {e}")
            return
        started.extend(now for _ in outs)
        for o in outs:
            _say(f"{o.sig} {o.status} branch={o.branch} tests=\"{o.tests_summary}\" pushed={int(o.pushed)}")
            if o.status != "ready":
                continue
            key = f"fixwatch:ready:{o.sig}:{o.attempt_id}"
            if db.kv_get(conn, key):
                continue
            db.kv_set(conn, key, now.isoformat(timespec="seconds"))
            selfheal.log_event(cfg, "selfheal", "info",
                               f"self-fix ready for {o.sig}: review, then run autoclip fixes promote {o.sig}",
                               notify_owner=True, sig=o.sig)
            _say(f"{o.sig} auto-promote: {autopromote.try_promote(conn, cfg, o.sig, _now())}")
    finally:
        conn.close()


def _beat(cfg: Config) -> None:
    """The fixer's own heartbeat, read by autoclip.stuck."""
    conn = db.connect(cfg)
    try:
        db.kv_set(conn, "fixer:heartbeat", _now().isoformat(timespec="seconds"))
    finally:
        conn.close()


def cmd_fixes_watch(cfg: Config, a: argparse.Namespace) -> int:
    """Run the fixer continuously: one cycle every --interval seconds. Promotion stays with the owner."""
    if os.environ.get("AUTOCLIP_IN_LOOP"):
        _err("refused: the fixer never runs inside the loop (AUTOCLIP_IN_LOOP is set)")
        return 2
    interval = max(int(a.interval), WATCH_MIN_INTERVAL)
    started: list[datetime] = []
    try:
        while True:
            try:
                _beat(cfg)
                _watch_cycle(cfg, started, int(a.max_attempts_per_hour))
                _beat(cfg)
            except Exception as e:  # noqa: BLE001
                _err(f"error: {type(e).__name__}: {e}")
                selfheal.log_event(cfg, "selfheal", "error", "fixes watch cycle failed", error=repr(e))
            if a.once:
                return 0
            _sleep(interval)
    except KeyboardInterrupt:
        return 0


def cmd_fixes_promote(cfg: Config, a: argparse.Namespace) -> int:
    from . import fixer

    conn = db.connect(cfg)
    sig = _resolve(conn, a.id)
    if sig is None:
        return 1
    try:
        res = fixer.promote(conn, cfg, sig, push=not a.no_push)
    except fixer.PromoteRefused as e:
        _err(f"refused: {e}")
        return 2
    except Exception as e:  # noqa: BLE001
        _err(f"error: {type(e).__name__}: {e}")
        return 1
    _say(f"promoted {sig}: merged {res.merged_sha[:12]} into {res.base_branch}" + ("" if a.no_push else
         (", pushed" if res.pushed else "")))
    if not a.no_push and not res.pushed:
        _err(f"merged locally, push failed: {res.push_error or 'unknown'}; push by hand or re-run with --no-push")
        _say("restart the loop to pick this up")
        return 3
    _say("restart the loop to pick this up")
    return 0


def cmd_fixes_unmute(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    sig = _resolve(conn, a.id)
    if sig is None:
        return 1
    selfheal.unmute(conn, sig)
    _say(f"unmuted {sig}")
    return 0


def cmd_fixes_import(cfg: Config, a: argparse.Namespace) -> int:
    from pathlib import Path

    from . import fixer

    conn = db.connect(cfg)
    try:
        sigs = fixer.import_bundle(conn, cfg, Path(a.path))
    except (RecursionError, Exception) as e:  # noqa: BLE001
        _err(f"error: cannot import: {type(e).__name__}")
        return 1
    if not sigs:
        _err("error: no valid bundle found")
        return 1
    for s in sigs:
        _say(f"registered {s}")
    return 0


def cmd_fixes_sync(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    for r in selfheal.sync_repos(cfg, conn, respect_disable=False):
        _say(json.dumps(r, default=str))
    return 0


# ---- learn ------------------------------------------------------------------------------------------------------

def cmd_learn_status(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    st = learn.status(conn, cfg)
    if a.json:
        _say(json.dumps(st, default=str))
        return 0
    _say(f"learning: {'active' if st['active'] else ('off' if not st['enabled'] else 'not active')}, "
         f"{st['settled']} settled posts")
    for dim, arms in st["dimensions"].items():
        _say(f"{dim}:")
        for arm, v in arms.items():
            share = "-" if v["share"] is None else f"{v['share']:.2f}"
            _say(f"  {arm}: n={v['n']} p_best={(v['p_best'] or 0.0):.2f} share={share}")
    if st["policy"]:
        _say("policy:")
        for k, v in st["policy"].items():
            _say(f"  {k}: {json.dumps(v)}")
    for ln in st["last_changes"]:
        _say(ln)
    return 0


def cmd_learn_update(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    res = learn.update(conn, cfg)
    if a.json:
        _say(json.dumps(res, default=str))
        return 0
    if res.get("active"):
        _say(f"learning active, {res['settled']} settled posts, {len(res['changes'])} change(s)")
        for ln in res["changes"]:
            _say(ln)
    else:
        _say(f"learning not active: {res.get('reason') or res.get('error')}" +
             (f" ({res['settled']} settled posts)" if "settled" in res else ""))
    return 0


def cmd_learn_explain(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    lines = learn.recent_changes(conn, datetime.now(timezone.utc) - timedelta(days=a.days))
    if not lines:
        _say("no changes")
        return 0
    for ln in lines:
        _say(ln)
    return 0


def cmd_learn_reset(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    dim = a.dimension
    if dim is not None and dim not in learn.DIMENSIONS:
        _err(f"error: unknown dimension {dim}; expected one of {', '.join(learn.DIMENSIONS)}")
        return 1
    if not a.yes:
        n_obs = conn.execute("SELECT COUNT(*) n FROM learn_obs").fetchone()["n"]
        n_arms = conn.execute("SELECT COUNT(*) n FROM learn_arms" + (" WHERE dimension=?" if dim else ""),
                              (dim,) if dim else ()).fetchone()["n"]
        n_pol = conn.execute("SELECT COUNT(*) n FROM learn_policy").fetchone()["n"]
        _say(f"would reset {dim or 'all dimensions'}: {n_obs if not dim else 0} observation rows, {n_arms} arm rows, "
             f"{n_pol if not dim else 'its'} policy rows. Run again with --yes to do it.")
        return 2
    n = learn.reset(conn, dim)
    _say(f"reset {dim or 'all'}: {n} rows deleted; choices are back to defaults")
    return 0


def cmd_learn_off(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    db.kv_set(conn, "learn:off", "1")
    _say("learning is off: every choice uses its default")
    return 0


def cmd_learn_on(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    conn.execute("DELETE FROM kv WHERE key='learn:off'")
    conn.commit()
    _say("learning is on")
    return 0


# ---- profit engine ------------------------------------------------------------------------------------------------

def cmd_profit_list(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    if a.refresh:
        profit.update(conn, cfg)
    rows = profit.scores(conn, cfg)
    if a.json:
        _say(json.dumps({"enabled": profit.enabled(conn, cfg), "profile": profit.profile(conn, cfg), "campaigns": rows}))
        return 0
    if not rows:
        _say("no fresh ranking" if profit.enabled(conn, cfg) else "the profit engine is off")
        return 0
    titles = {r["id"]: json.loads(r["json"]).get("title") or r["id"] for r in conn.execute("SELECT id, json FROM campaigns")}
    _say(f"profile {profit.profile(conn, cfg)}")
    for r in rows[:a.limit]:
        _say(f"{r['rank']:>3}. {titles.get(r['campaign_id'], r['campaign_id'])[:48]} [{r['platform']}]")
        _say(f"     {r['reason']} Pays in {100 * r['p_paid']:.0f} of 100 cases, needs {r['need']:,} views, usual {r['typical_views']:,}.")
    return 0


def cmd_profit_switch(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    if a.profit_cmd == "off":
        db.kv_set(conn, profit.OFF_KEY, "1")
        _say("the profit engine is off: campaigns are picked as before")
    else:
        conn.execute("DELETE FROM kv WHERE key=?", (profit.OFF_KEY,))
        conn.commit()
        _say("the profit engine is on")
    return 0


def cmd_profit_profile(cfg: Config, a: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    if a.name:
        db.kv_set(conn, profit.PROFILE_KEY, a.name)
        profit.update(conn, cfg)
    _say(f"profile {profit.profile(conn, cfg)}")
    return 0


# ---- registration -------------------------------------------------------------------------------------------------

def register(sub: Any) -> None:
    """Add `fixes` and `learn` to the top level subparsers of cli.build_parser."""
    fx = sub.add_parser("fixes", help="self-heal: captured failures, the fixer job, promote and sync")
    fsub = fx.add_subparsers(dest="fixes_cmd", metavar="action")

    def add(name: str, fn: Any, help_: str) -> argparse.ArgumentParser:
        sp = fsub.add_parser(name, help=help_, description=help_)
        sp.set_defaults(fn=fn)
        return sp

    s = add("list", cmd_fixes_list, "one row per captured failure signature")
    s.add_argument("--status")
    s.add_argument("--json", action="store_true")
    s = add("show", cmd_fixes_show, "one signature with its attempts and promotions")
    s.add_argument("id")
    s.add_argument("--json", action="store_true")
    s = add("run", cmd_fixes_run, "run the fixer job (never inside the loop)")
    s.add_argument("--sig")
    s.add_argument("--limit", type=int, default=3)
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--json", action="store_true")
    s = add("watch", cmd_fixes_watch, "run the fixer continuously, one cycle per interval (never in the loop)")
    s.add_argument("--interval", type=int, default=WATCH_DEFAULT_INTERVAL, help="seconds between cycles (minimum 30)")
    s.add_argument("--once", action="store_true", help="one cycle, then exit")
    s.add_argument("--max-attempts-per-hour", type=int, default=WATCH_DEFAULT_MAX_PER_HOUR)
    s = add("promote", cmd_fixes_promote, "fast-forward a ready fix into the deploy branch")
    s.add_argument("id")
    s.add_argument("--no-push", action="store_true")
    s = add("unmute", cmd_fixes_unmute, "reset a signature to open so its lane runs again")
    s.add_argument("id")
    s = add("import", cmd_fixes_import, "register bundles from a file or folder")
    s.add_argument("path")
    add("sync", cmd_fixes_sync, "fetch and fast-forward the repos from the private remote now")
    fx.set_defaults(fn=lambda cfg, a, _p=fx: (_p.print_help(), 0)[1])

    ln = sub.add_parser("learn", help="the learning layer: status, update, explain, reset, on and off")
    lsub = ln.add_subparsers(dest="learn_cmd", metavar="action")

    def ladd(name: str, fn: Any, help_: str) -> argparse.ArgumentParser:
        sp = lsub.add_parser(name, help=help_, description=help_)
        sp.set_defaults(fn=fn)
        return sp

    s = ladd("status", cmd_learn_status, "what is learned and which choices are applied")
    s.add_argument("--json", action="store_true")
    s = ladd("update", cmd_learn_update, "collect results and update the policy now")
    s.add_argument("--json", action="store_true")
    s = ladd("explain", cmd_learn_explain, "the plain-language change log")
    s.add_argument("--days", type=int, default=14)
    s = ladd("reset", cmd_learn_reset, "back to defaults (needs --yes)")
    s.add_argument("--dimension")
    s.add_argument("--yes", action="store_true")
    ladd("off", cmd_learn_off, "switch learning off (identity everywhere)")
    ladd("on", cmd_learn_on, "switch learning on")
    ln.set_defaults(fn=lambda cfg, a, _p=ln: (_p.print_help(), 0)[1])

    pf = sub.add_parser("profit", help="which campaign is worth the next clips: list, on, off, profile")
    psub = pf.add_subparsers(dest="profit_cmd", metavar="action")
    s = psub.add_parser("list", help="the ranking with the reason for each campaign")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--refresh", action="store_true", help="work it out again first")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_profit_list)
    for word, text in (("on", "switch the profit engine on"), ("off", "pick campaigns as before")):
        psub.add_parser(word, help=text).set_defaults(fn=cmd_profit_switch)
    s = psub.add_parser("profile", help="max (most money), steady (pays more often), bold (bigger hits), wins (quick small wins first)")
    s.add_argument("name", nargs="?", choices=profit.PROFILES)
    s.set_defaults(fn=cmd_profit_profile)
    pf.set_defaults(fn=lambda cfg, a, _p=pf: (_p.print_help(), 0)[1])
