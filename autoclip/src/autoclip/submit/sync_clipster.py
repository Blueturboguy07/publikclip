"""Sync Clipster submission approvals, views, rejections, and net earnings (`autoclip sync-clipster`)."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from typing import Any

from .. import campaignreads, db
from ..config import iso
from ..post import browser as B
from . import clipster as submit_clipster, session_keepalive
from .clipster import build_clipster_client

CLIPSTER_FEE_NET_MULTIPLIER = 0.95  # Clipster 5% withdrawal fee -> net = gross * 0.95
SYNC_LAST_KEY = "sync_clipster:last_synced_at"
SYNC_MIN_INTERVAL_S = 30 * 60  # 30 minutes slow pace in the loop
ACCOUNT_KEY = "marketplace:clipster"
LOCK_WAIT_S = 5.0


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _empty_result(*, ok: bool, reason: str | None = None, skipped: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": ok,
        "marketplace": "clipster",
        "total": 0,
        "approved": 0,
        "paid": 0,
        "pending": 0,
        "rejected": 0,
        "accrued_gross_usd": 0.0,
        "accrued_net_usd": 0.0,
        "paid_usd": 0.0,
        "wallet_balance_usd": 0.0,
    }
    if reason is not None:
        out["reason"] = reason
    if skipped is not None:
        out["skipped"] = skipped
    return out

_STATUS_MAP: dict[str, str] = {
    "eligible": "approved",
    "approved": "approved",
    "active": "approved",
    "earning": "approved",
    "paid_out": "paid",
    "paid": "paid",
    "completed": "paid",
    "rejected": "rejected",
    "ineligible": "rejected",
    "declined": "rejected",
    "disqualified": "rejected",
    "processing": "pending",
    "pending": "pending",
    "queued": "pending",
    "submitted": "pending",
    "in_review": "pending",
}


def map_clipster_status(raw_status: Any) -> str:
    s = str(raw_status or "").strip().lower()
    for prefix in ("submission_request_status_", "submission_status_", "status_"):
        if s.startswith(prefix):
            s = s[len(prefix):]
    return _STATUS_MAP.get(s, "pending")


def _norm_url(url: str | None) -> str:
    return str(url or "").strip().rstrip("/")


def sync_clipster(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    client: Any = None,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fetch Clipster submission-requests + user statistics and update `submissions` rows."""
    now_dt = _aware(now or datetime.now(timezone.utc))
    if not force:
        if getattr(cfg, "paused", False):
            return _empty_result(ok=True, reason="paused", skipped="paused")
        block_hours = float(getattr(cfg, "block_hours", 48.0) or 48.0)
        if db.blocked_until(conn, ACCOUNT_KEY, block_hours, now=now_dt) is not None:
            return _empty_result(ok=True, reason="marketplace_stopped", skipped="marketplace_stopped")
        if session_keepalive.needs_login_cooldown_remaining(conn, "clipster", now=now_dt) > 0.0:
            return _empty_result(ok=True, reason="needs_login_cooldown", skipped="needs_login_cooldown")
        last_at = db.kv_time(conn, SYNC_LAST_KEY)
        if last_at is not None and (now_dt - _aware(last_at)).total_seconds() < SYNC_MIN_INTERVAL_S:
            return _empty_result(ok=True, reason="throttled", skipped="throttled")

    lock_cm = (
        B.browser_locks(cfg.home, ACCOUNT_KEY, wait_seconds=LOCK_WAIT_S)
        if client is None and getattr(cfg, "home", None) is not None
        else nullcontext()
    )
    try:
        with lock_cm:
            return _sync_clipster_locked(conn, cfg, client=client, now_dt=now_dt)
    except (TimeoutError, B.ProfileBusy):
        return _empty_result(ok=True, reason="locked", skipped="locked")


ELIGIBILITY_READS = 5
ELIGIBILITY_TTL = timedelta(hours=24)


def _refresh_account_facts(conn: sqlite3.Connection, cfg: Any, api: Any, now_dt: datetime) -> None:
    """After a good read: follow the linked accounts (CR7) and ask about campaigns refused for a follower floor
    the site does not state (CR6). A failed read changes nothing and never fails the sync."""
    now_iso = now_dt.isoformat(timespec="seconds")
    submit_clipster.refresh_linked(conn, cfg, client=api, now_iso=now_iso)
    asked = 0
    try:
        rows = conn.execute("SELECT * FROM campaigns WHERE source='clipster' AND status IN ('open','gated') "
                            "ORDER BY id").fetchall()
        for row in rows:
            camp = db.load_campaign(row)
            if camp is None or asked >= ELIGIBILITY_READS:
                continue
            factors = camp.score_factors or {}
            if ((factors.get("inputs") or {}).get("minimum_followers") != 0
                    or "requirements_unmet:account_minimum" not in (factors.get("gate_reasons") or [])):
                continue
            last = db.kv_get(conn, campaignreads.ELIGIBILITY_PREFIX + camp.id)
            try:
                read_at = datetime.fromisoformat(json.loads(last)["read_at"]) if last else None
            except (ValueError, KeyError, TypeError):
                read_at = None
            if read_at is not None and now_dt - _aware(read_at) < ELIGIBILITY_TTL:
                continue
            uuid = submit_clipster.resolve_clipster_uuid(camp)
            if not uuid:
                continue
            asked += 1
            status, body = api.request_json("GET", f"/campaigns/{uuid}/account-eligibility")
            if status != 200:
                if status in (401, 403, 429):
                    break
                continue
            campaignreads.note_eligibility(conn, camp.id, body, now_iso=now_iso)
    except Exception:  # noqa: BLE001
        return


def _sync_clipster_locked(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    client: Any,
    now_dt: datetime,
) -> dict[str, Any]:
    api, owned_http = build_clipster_client(cfg, client)
    if api is None:
        session_keepalive.record_needs_login_backoff(conn, "clipster", now=now_dt)
        return _empty_result(ok=False, reason="needs_login")

    try:
        st_req, req_body = api.request_json(
            "GET",
            "/submissions/submission-requests?limit=50&page=1&sort=-campaign",
        )
        if st_req in (401, 403):
            session_keepalive.record_needs_login_backoff(conn, "clipster", now=now_dt)
            return _empty_result(ok=False, reason="needs_login")
        if not 200 <= st_req < 300:
            return _empty_result(ok=False, reason="read_failed")

        _refresh_account_facts(conn, cfg, api, now_dt)
        st_stats, stats_body = api.request_json("GET", "/users/statistics")
        wallet_balance_usd: float | None = None
        payout_meta: dict[str, Any] = {}
        if st_stats < 400 and isinstance(stats_body, dict):
            sdata = stats_body.get("data") if isinstance(stats_body.get("data"), dict) else stats_body
            # PO5: Only confirmed withdrawable/wallet balance is claimable, never estimates like potential_earnings.
            for bk in ("wallet_balance", "available_balance", "withdrawable_balance", "balance"):
                if sdata.get(bk) is not None:
                    try:
                        wallet_balance_usd = round(float(sdata[bk]), 2)
                        break
                    except (TypeError, ValueError):
                        pass
            for pk in ("pending_balance", "pending_payout", "pending_earnings"):
                if sdata.get(pk) is not None:
                    try:
                        payout_meta["pending_balance_usd"] = round(float(sdata[pk]), 2)
                        break
                    except (TypeError, ValueError):
                        pass
            for mk in ("min_payout", "min_payout_usd", "minimum_payout"):
                if sdata.get(mk) is not None:
                    try:
                        payout_meta["min_payout_usd"] = round(float(sdata[mk]), 2)
                        break
                    except (TypeError, ValueError):
                        pass
            if sdata.get("payout_method_configured") is False or sdata.get("has_payout_method") is False:
                payout_meta["payout_method_missing"] = True
            if sdata.get("kyc_verified") is False or sdata.get("identity_verified") is False:
                payout_meta["identity_missing"] = True

        items: list[dict[str, Any]] = []
        if isinstance(req_body, list):
            items = [x for x in req_body if isinstance(x, dict)]
        elif isinstance(req_body, dict):
            for k in ("submission_requests", "items", "data", "submissions", "results"):
                val = req_body.get(k)
                if isinstance(val, list):
                    items = [x for x in val if isinstance(x, dict)]
                    break
                if isinstance(val, dict):
                    for sk in ("submission_requests", "items", "submissions"):
                        if isinstance(val.get(sk), list):
                            items = [x for x in val[sk] if isinstance(x, dict)]
                            break
                    if items:
                        break

        # Index existing submissions by post_url and marketplace_ref
        by_url: dict[str, str] = {}
        by_ref: dict[str, str] = {}
        for r in conn.execute(
            """SELECT s.id, s.marketplace_ref, s.cr_submission_id, p.post_url
               FROM submissions s
               LEFT JOIN posts p ON p.id = s.post_id"""
        ).fetchall():
            sid = str(r["id"])
            if r["post_url"]:
                by_url[_norm_url(r["post_url"])] = sid
            if r["marketplace_ref"]:
                by_ref[str(r["marketplace_ref"])] = sid
            if r["cr_submission_id"]:
                by_ref[str(r["cr_submission_id"])] = sid
            meta_raw = db.kv_get(conn, f"submission_meta:{sid}")
            if meta_raw:
                try:
                    m = json.loads(meta_raw)
                    if m.get("post_url"):
                        by_url[_norm_url(m["post_url"])] = sid
                except ValueError:
                    pass

        counts = {"approved": 0, "paid": 0, "pending": 0, "rejected": 0}
        total_gross = 0.0
        total_net = 0.0
        total_paid = 0.0

        for item in items:
            req_id = str(item.get("id") or item.get("request_id") or item.get("submission_id") or "").strip()
            post_url = str(
                item.get("content_url")
                or item.get("post_url")
                or item.get("video_url")
                or item.get("url")
                or ""
            ).strip()
            camp_uuid = str(
                item.get("campaign_id")
                or ((item.get("campaign") or {}).get("id") if isinstance(item.get("campaign"), dict) else "")
                or ""
            ).strip()
            local_cid = f"clipster-{camp_uuid}" if camp_uuid and not camp_uuid.startswith("clipster-") else camp_uuid

            mapped = map_clipster_status(item.get("status") or item.get("state"))
            counts[mapped] = counts.get(mapped, 0) + 1

            views = int(float(item.get("views") or item.get("view_count") or item.get("verified_views") or 0))
            min_views = int(
                float(
                    item.get("minimum_views_for_earnings")
                    or ((item.get("campaign") or {}).get("minimum_views_for_earnings") if isinstance(item.get("campaign"), dict) else 0)
                    or 0
                )
            )
            if min_views == 0 and local_cid:
                camp_obj = db.get_campaign(conn, local_cid)
                if camp_obj is not None:
                    min_views = int(camp_obj.min_views or 0)
            views_to_min = min_views if min_views > 0 else None

            raw_gross = (
                item.get("earnings")
                if item.get("earnings") is not None
                else (
                    item.get("potential_earnings")
                    if item.get("potential_earnings") is not None
                    else item.get("gross_earnings")
                )
            )
            gross = round(float(raw_gross or 0.0), 4)
            net = round(gross * CLIPSTER_FEE_NET_MULTIPLIER, 4)
            paid_amt = net if mapped == "paid" else 0.0
            rejection_note = str(
                item.get("rejection_reason")
                or item.get("ineligible_reason")
                or item.get("reason")
                or item.get("note")
                or ""
            ).strip()

            if mapped in ("approved", "paid"):
                total_gross += gross
                total_net += net
            if mapped == "paid":
                total_paid += paid_amt

            sid = (
                (by_ref.get(req_id) if req_id else None)
                or (by_url.get(_norm_url(post_url)) if post_url else None)
                or (by_ref.get(f"clipster:{camp_uuid}:{post_url}") if camp_uuid and post_url else None)
            )

            row_status = "paid" if mapped == "paid" else ("rejected" if mapped == "rejected" else ("approved" if mapped == "approved" else "submitted"))
            cr_st = "approved" if mapped in ("approved", "paid") else mapped

            if sid:
                db.update_submission_sync(
                    conn,
                    sid,
                    status=row_status,
                    cr_status=cr_st,
                    cr_submission_id=req_id or None,
                    cr_views=views,
                    views_to_min=views_to_min,
                    accrued_gross_usd=gross,
                    accrued_net_usd=net,
                    paid_usd=paid_amt,
                    payout_status="paid" if mapped == "paid" else None,
                    rejection_note=rejection_note or None,
                    commit=False,
                )
            elif req_id or post_url:
                prow = conn.execute("SELECT id FROM posts WHERE RTRIM(post_url, '/')=?", (_norm_url(post_url),)).fetchone() if post_url else None
                sub = db.insert_submission(
                    conn,
                    post_id=int(prow["id"]) if prow is not None else None,
                    campaign_id=local_cid or "clipster-unknown",
                    status=row_status,
                    marketplace_ref=req_id or post_url,
                    cr_status=cr_st,
                    cr_submission_id=req_id or None,
                )
                db.update_submission_sync(
                    conn,
                    sub.id,
                    cr_views=views,
                    views_to_min=views_to_min,
                    accrued_gross_usd=gross,
                    accrued_net_usd=net,
                    paid_usd=paid_amt,
                    payout_status="paid" if mapped == "paid" else None,
                    rejection_note=rejection_note or None,
                    commit=False,
                )
                if not prow and post_url:
                    db.kv_set(conn, f"submission_meta:{sub.id}", json.dumps({"post_url": post_url, "marketplace": "clipster"}))

        now_s = iso(now_dt)
        session_keepalive.clear_needs_login_backoff(conn, "clipster")
        if wallet_balance_usd is not None:
            db.kv_set(conn, "clipster:wallet_balance_usd", str(wallet_balance_usd))
        if payout_meta:
            payout_meta["read_at"] = now_s
            db.kv_set(conn, "clipster:payout_meta", json.dumps(payout_meta))
        balance_read = 200 <= st_stats < 300
        if balance_read:  # PO5: the age shown belongs to the balance that is shown
            db.kv_set(conn, SYNC_LAST_KEY, now_s)
        conn.commit()

        return {
            "ok": balance_read,
            **({} if balance_read else {"reason": "read_failed"}),
            "marketplace": "clipster",
            "total": len(items),
            "approved": counts["approved"] + counts["paid"],
            "paid": counts["paid"],
            "pending": counts["pending"],
            "rejected": counts["rejected"],
            "accrued_gross_usd": round(total_gross, 2),
            "accrued_net_usd": round(total_net, 2),
            "paid_usd": round(total_paid, 2),
            "wallet_balance_usd": wallet_balance_usd if wallet_balance_usd is not None else 0.0,
            "last_synced_at": now_s if balance_read else db.kv_get(conn, SYNC_LAST_KEY),
        }
    finally:
        if owned_http is not None:
            owned_http.close()
