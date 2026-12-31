"""Daily digest text (SPEC section 7): posts, views, approvals, earnings vs pace, what needs the owner."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from . import approval_policy, db
from .config import BLOCKING_EVENTS, Config, iso


def pace_usd(cfg: Config, today: date | None = None) -> float:
    """Linear pace toward target_usd between start_date and deadline."""
    today = today or date.today()
    if cfg.deadline is None:
        return 0.0
    total = max((cfg.deadline - cfg.start_date).days, 1)
    elapsed = min(max((today - cfg.start_date).days, 0), total)
    return round(cfg.target_usd * elapsed / total, 2)


def _recent_errors(cfg: Config, since: datetime) -> Counter:
    c: Counter = Counter()
    f = cfg.logs_dir / "loop.jsonl"
    if not f.exists():
        return c
    try:
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines()[-3000:]
    except OSError:
        return c
    for ln in lines:
        try:
            r = json.loads(ln)
            if r.get("level") == "error" and datetime.fromisoformat(r["ts"]) >= since:
                c[r.get("msg", "error")] += 1
        except (ValueError, KeyError):
            continue
    return c


_FIX_ORDER = ("muted", "fixing", "ready", "fix_failed", "needs_owner", "promoted", "pending_verify", "regressed", "open",
              "verified")


def _learning_line(conn: sqlite3.Connection, cfg: Config, now: datetime) -> list[str]:
    """`Learning: ...` digest lines (docs/SELF_IMPROVE.md section 5). Never raises."""
    try:
        from . import learn

        if not learn.enabled(conn, cfg):
            return ["Learning: off"]
        n = conn.execute("SELECT COUNT(*) n FROM learn_obs").fetchone()["n"]
        need = int(learn.setting(cfg, "min_settled_posts"))
        if n < need:
            return [f"Learning: cold start, {n} of {need} settled posts"]
        rows = conn.execute("SELECT line FROM learn_changes WHERE ts >= ? ORDER BY ts ASC, id ASC",
                            (iso(now - timedelta(hours=24)),)).fetchall()
        if not rows:
            return [f"Learning: active, {n} settled posts, no change in 24 h"]
        out = [f"Learning: active, {n} settled posts, {len(rows)} changes in 24 h"]
        out.extend("  - " + str(r["line"]).removeprefix("Learning: ") for r in rows)
        return out
    except Exception:  # noqa: BLE001
        return []


def _owner_text(text: str) -> str:
    from .selfheal import display_text

    return display_text(text)


def _selfix_line(conn: sqlite3.Connection) -> list[str]:
    try:
        rows = conn.execute("SELECT status, COUNT(*) n FROM fix_signatures GROUP BY status").fetchall()
        if not rows:
            return ["Self-fix: nothing captured"]
        by = {r["status"]: r["n"] for r in rows}
        order = [s for s in _FIX_ORDER if s in by] + sorted(s for s in by if s not in _FIX_ORDER)
        text = ", ".join(f"{by[s]} {s}" for s in order)
        stopped = conn.execute("SELECT lane, sig FROM fix_signatures WHERE status='muted' ORDER BY muted_at, sig").fetchall()
        if stopped:
            text += " (" + "; ".join(f"{r['lane']} stopped, sig {r['sig']}" for r in stopped) + ")"
        return [_owner_text("Self-fix: " + text)]
    except Exception:  # noqa: BLE001
        return []


def _selfimprove_needs(conn: sqlite3.Connection, cfg: Config) -> list[str]:
    """Owner items from the self-heal and learning layers. Never raises."""
    out: list[str] = []
    try:
        for r in conn.execute("SELECT sig, lane, status, count FROM fix_signatures WHERE status IN "
                              "('ready','needs_owner','muted') ORDER BY status, last_seen DESC").fetchall():
            if r["status"] == "ready":
                out.append(f"fix ready for {r['lane']} (sig {r['sig']}): review, then autoclip fixes promote {r['sig']}")
            elif r["status"] == "needs_owner":
                out.append(f"{r['lane']} needs you, the fixer gave up (sig {r['sig']}): see autoclip fixes show {r['sig']}")
            else:
                out.append(f"{r['lane']} stopped after {r['count']} identical failures (sig {r['sig']}): "
                           f"run autoclip fixes run")
    except Exception:  # noqa: BLE001
        pass
    out = [_owner_text(x) for x in out]
    try:
        row = conn.execute("SELECT value FROM learn_policy WHERE key='advisory:hour_block'").fetchone()
        if row:
            v = json.loads(row["value"])
            out.append(f"learning advice: {v['arm']} posts earn most (P(best) {float(v['p_best']):.2f}); pacing is "
                       f"unchanged, edit active_hours yourself if you want to shift")
    except Exception:  # noqa: BLE001
        pass
    return out


def needs_owner(conn: sqlite3.Connection, cfg: Config, now: datetime) -> list[str]:
    from .loop import SUBMIT_WINDOW_MIN as window_min, clipster_unlinked_fits, idle_reason, vyro_unlinked_fits  # local import: loop imports this module's stage lazily

    out: list[str] = []
    if not cfg.accounts:
        out.append(f"No accounts configured: add them to {cfg.accounts_file}")
    for a in cfg.accounts:
        if not a.profile_dir.exists():
            out.append(f"{a.id}: profile folder missing, run login-profiles.ps1 and log in by hand")
        until = db.blocked_until(conn, a.id, cfg.block_hours, now=now)
        if until:
            ev = conn.execute("SELECT kind, detail FROM account_events WHERE account_id=? AND kind IN (?,?,?,?) "
                              "ORDER BY ts DESC LIMIT 1", (a.id, *BLOCKING_EVENTS)).fetchone()
            out.append(f"{a.id}: {ev['kind'] if ev else 'blocked'} (paused until {until.astimezone():%m-%d %H:%M}), "
                       f"open its profile and clear it by hand" + (f": {ev['detail'][:80]}" if ev and ev["detail"] else ""))
        old_unknown = conn.execute(
            "SELECT COUNT(*) n FROM posts WHERE account_id=? AND status='unknown' AND posted_at < ?",
            (a.id, iso(now - timedelta(hours=12)))).fetchone()["n"]
        if old_unknown:
            out.append(f"{a.id}: {old_unknown} post(s) with unknown outcome for over 12 h, the account is BLOCKED from "
                       f"posting until it is resolved (autoclip looks again; after 24 h it becomes lost), open the "
                       f"profile and check by hand")
        never_public = conn.execute(
            "SELECT COUNT(*) n FROM posts p WHERE account_id=? AND status='published' AND COALESCE(verified_public,0)=0 "
            f"AND posted_at < ? AND posted_at > ? AND {db.NOT_WARMUP}",
            (a.id, iso(now - timedelta(minutes=window_min)), iso(now - timedelta(days=14)))).fetchone()["n"]
        if never_public:
            out.append(f"{a.id}: {never_public} post(s) never confirmed public (logged-out check kept failing), "
                       f"so they were never submitted: open the profile and check them by hand")
        unseen = conn.execute(
            "SELECT COUNT(*) n FROM posts p WHERE account_id=? AND status='published' AND COALESCE(verified_public,0)=0 "
            f"AND posted_at < ? AND posted_at > ? AND NOT {db.NOT_WARMUP}",
            (a.id, iso(now - timedelta(hours=3)), iso(now - timedelta(days=14)))).fetchone()["n"]
        if unseen:
            out.append(f"{a.id}: {unseen} warm-up post(s) never confirmed public, open the profile and check them for a "
                       f"copyright block")
        lost = conn.execute(
            "SELECT COUNT(*) n FROM posts WHERE account_id=? AND status='lost' AND posted_at > ?",
            (a.id, iso(now - timedelta(days=7)))).fetchone()["n"]
        if lost:
            out.append(f"{a.id}: {lost} post(s) LOST in the last 7 days (share clicked, never found on the profile "
                       f"after 24 h), open the profile and check by hand whether they went live")
        idle = idle_reason(conn, cfg, a, now)
        if idle:
            out.append(f"{a.id}: idle for {int(idle[0])} h, nothing ready to post: {idle[1]}")
        if conn.execute("SELECT 1 FROM account_events WHERE account_id=? AND kind='niche_change' AND ts>?",
                        (a.id, iso(now - timedelta(days=14)))).fetchone():
            out.append(f"{a.id}: under 300 mean views after 15 posts, change its niche")
    known = {a.id for a in cfg.accounts}
    for (aid,) in conn.execute("SELECT DISTINCT account_id FROM account_events").fetchall():
        if aid in known or not aid:
            continue  # e.g. marketplace:contentrewards, the logged-in marketplace session
        until = db.blocked_until(conn, aid, cfg.block_hours, now=now)
        if until:
            ev = conn.execute("SELECT kind, detail FROM account_events WHERE account_id=? AND kind IN (?,?,?,?) "
                              "ORDER BY ts DESC LIMIT 1", (aid, *BLOCKING_EVENTS)).fetchone()
            out.append(f"{aid}: {ev['kind'] if ev else 'blocked'} (stopped until {until.astimezone():%m-%d %H:%M}), "
                       f"open its profile, clear it by hand, then `autoclip resume-account {aid}`")
    for r in conn.execute(
            "SELECT s.status, s.marketplace_ref, p.account_id, p.id pid FROM submissions s JOIN posts p ON p.id=s.post_id "
            "WHERE s.status IN ('expired','unknown') AND p.posted_at > ? ORDER BY p.posted_at",
            (iso(now - timedelta(days=14)),)).fetchall():
        if r["status"] == "expired":
            out.append(f"{r['account_id']}: post {r['pid']} EXPIRED, never submitted in the 30 min window"
                       + (f" ({r['marketplace_ref'][:140]})" if r["marketplace_ref"] else "")
                       + ", submit it by hand if the campaign still takes it")
        else:
            out.append(f"{r['account_id']}: post {r['pid']} has an UNKNOWN submission (the click may have gone through), "
                       f"look for it in the marketplace by hand")
    for acct, camp in clipster_unlinked_fits(conn, cfg, now):
        display_handle = (acct.handle or "").strip()
        out.append(
            f"{acct.id} ({display_handle}): not linked on Clipster, link {display_handle} on Clipster "
            f"to post for {camp.title or camp.id}"
        )
    for acct, camp in vyro_unlinked_fits(conn, cfg, now):
        display_handle = (acct.handle or "").strip()
        out.append(
            f"{acct.id} ({display_handle}): link {display_handle} on Vyro "
            f"to post for {camp.title or camp.id}"
        )
    out.extend(_selfimprove_needs(conn, cfg))
    if cfg.paused:
        out.append("PAUSE file is present: posting and submitting are stopped (autoclip resume to lift)")
    hb = db.kv_time(conn, "heartbeat")
    if hb is None or now - (hb if hb.tzinfo else hb.replace(tzinfo=timezone.utc)) > timedelta(minutes=30):
        out.append("Loop heartbeat is stale or missing: is `autoclip loop` running?")
    return [_owner_text(x) for x in out]


def build(conn: sqlite3.Connection, cfg: Config) -> str:
    now = datetime.now(timezone.utc)
    since = iso(now - timedelta(hours=24))
    L: list[str] = []
    day = (date.today() - cfg.start_date).days + 1
    L.append(f"autoclip digest {datetime.now():%Y-%m-%d %H:%M} (day {day}"
             + (f", deadline {cfg.deadline.isoformat()}" if cfg.deadline else "") + ")")
    L.append("Status: " + ("PAUSED" if cfg.paused else "running") + f", {len(cfg.accounts)} account(s)")

    p24 = Counter(r["status"] for r in conn.execute("SELECT status FROM posts WHERE posted_at > ?", (since,)))
    ptot = conn.execute("SELECT COUNT(*) n FROM posts WHERE status='published'").fetchone()["n"]
    # An unknown post older than 24 h falls out of the 24 h count but still blocks its account: show it on the same line.
    open_unknown = conn.execute("SELECT account_id, COUNT(*) n, SUM(posted_at > ?) fresh FROM posts "
                                "WHERE status='unknown' GROUP BY account_id ORDER BY account_id", (since,)).fetchall()
    older = sum(r["n"] - (r["fresh"] or 0) for r in open_unknown)
    unk = f"{p24.get('unknown', 0)} unknown" + (
        f" (+{older} older still unresolved, blocking {', '.join(r['account_id'] for r in open_unknown if r['n'] - (r['fresh'] or 0))})"
        if older else "")
    L.append(f"Posts last 24 h: {p24.get('published', 0)} published, {p24.get('failed_safe', 0)} failed safe, "
             f"{unk}, {p24.get('lost', 0)} lost. Total published: {ptot}.")

    latest = {r["post_id"]: r["views"] for r in conn.execute("SELECT post_id, views FROM metrics ORDER BY ts")
              if r["views"] is not None}
    pub_ids = [r["id"] for r in conn.execute("SELECT id FROM posts WHERE status='published'")]
    counted = [latest[i] for i in pub_ids if i in latest]
    missing = len(pub_ids) - len(counted)
    L.append(f"Views: {sum(counted):,} total over {len(counted)} post(s)" +
             (f", {missing} without a public count yet" if missing else "") + ".")

    subs = Counter(r["status"] for r in conn.execute("SELECT status FROM submissions"))
    L.append("Submissions: " + (", ".join(f"{n} {s}" for s, n in sorted(subs.items())) or "none yet") + ".")

    paid = conn.execute("SELECT COALESCE(SUM(paid_usd),0) t FROM submissions").fetchone()["t"]
    pace = pace_usd(cfg)
    from . import payout, track  # local import keeps digest cheap to import
    from .types import Campaign

    metrics_map = track.latest_metrics(conn)
    need_of_post, need_of = payout.said_need_maps(conn)
    sub_cols = {str(c["name"]) for c in conn.execute("PRAGMA table_info(submissions)").fetchall()}
    cr_sel = "s.cr_status" if "cr_status" in sub_cols else "NULL AS cr_status"

    est = 0.0
    for r in conn.execute(
        f"SELECT p.id post_id, s.id sid, CASE WHEN s.id IS NULL THEN cl.campaign_id ELSE s.campaign_id END campaign_id, "
        f"s.status, {cr_sel}, p.platform, k.json cj FROM posts p LEFT JOIN submissions s ON p.id=s.post_id "
        "LEFT JOIN clips cl ON cl.id=p.clip_id LEFT JOIN campaigns k ON k.id=CASE WHEN s.id IS NULL THEN cl.campaign_id ELSE s.campaign_id END "
        "WHERE s.id IS NOT NULL OR (p.status='published' AND p.post_url!='' AND k.source IN ('promotefun','tryshoot','clipping'))"
    ):
        pid = int(r["post_id"])
        if (
            r["status"] != "rejected"
            and str(r["cr_status"] or "") not in ("rejected", "missing_on_cr")
            and r["cj"]
            and pid in metrics_map
        ):
            v, lk, cm, _ts = metrics_map[pid]
            plat = str(r["platform"] or "").strip().lower()
            said = need_of_post.get(pid, need_of.get((str(r["campaign_id"] or ""), plat)))
            camp = Campaign.from_json(r["cj"])
            if r["sid"] is None and not approval_policy.pasted_campaign(camp):
                continue
            val = payout.payable_usd(
                camp, plat, v, conn=conn, said=said, require_known_need=False, likes=lk, comments=cm,
            )
            est += float(val or 0.0)
    L.append(f"Earnings: ${paid:.2f} paid, about ${est:.2f} estimated from views"
             + (f", pace ${pace:.2f}, target ${cfg.target_usd:.0f} by {cfg.deadline.isoformat()} "
                f"({'behind' if max(paid, 0) < pace else 'on or ahead of'} pace on paid)." if cfg.deadline else "."))

    ready = conn.execute("SELECT COUNT(*) n FROM clips WHERE status='ready' "
                         "AND id NOT IN (SELECT clip_id FROM warmups)").fetchone()["n"]
    from . import loop, warmup  # local import: loop is heavy and imports this module's siblings

    for w in warmup.status(conn, cfg, now)["accounts"]:
        L.append(f"Schedule {w['account']}: {w['phase']}, {w['warmups_ready']} of {w['warmups_needed']} warm-ups ready for the next 2 days"
                 + (f", STOPPED: {w['stopped']}" if w["stopped"] else "") + (
                     f", skipped {'; '.join(w['damaged'][:3])}" + (f" and {extra} more" if (extra := len(w["damaged"]) - 3) > 0 else "")
                     if w["damaged"] else "") + ".")

    order, note = loop.report_order(conn, cfg, now)
    tl = [f"{c.title[:30] or c.id} [{lane}] ({c.score:.1f})" for lane, _rank, c in order[:3]]
    label = "Top campaigns by picker work order" + (f" {note}" if note else "") + ": "
    L.append(f"Clips ready: {ready}. {label}" + ("; ".join(tl) or "none scouted yet") + ".")

    try:
        from . import research  # the Research section (docs/RESEARCH.md 8.2); never a Needs you item

        L.extend(research.digest_lines(conn, cfg, now))
    except Exception:  # noqa: BLE001
        pass

    L.extend(_learning_line(conn, cfg, now))
    L.extend(_selfix_line(conn))
    errs = _recent_errors(cfg, now - timedelta(hours=24))
    if errs:
        L.append("Errors last 24 h: " + ", ".join(f"{m} x{n}" for m, n in errs.most_common(4)) + ".")

    need = needs_owner(conn, cfg, now)
    L.append("Needs you: " + ("nothing." if not need else ""))
    L.extend(f"  - {x}" for x in need)
    return _owner_text("\n".join(L))


def notify_owner_items(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> list[str]:
    """Send the "Needs you" list to needs-you.md and one toast (autoclip.notify). Returns the items."""
    from . import notify

    items = needs_owner(conn, cfg, now or datetime.now(timezone.utc))
    notify.digest_items(cfg, items)
    return items
