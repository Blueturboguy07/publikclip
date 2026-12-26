"""Human-paced Vyro submission & balance sync (`autoclip sync-vyro`)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable

from .. import db
from ..config import iso
from ..scout.vyro import MIN_VIEWS as VYRO_DEFAULT_MIN_VIEWS
from .vyro import _human_pause, build_vyro_client

_VYRO_STATUS_MAP: dict[str, str] = {
    "approved": "approved",
    "active": "approved",
    "verified": "approved",
    "earning": "approved",
    "paid": "paid",
    "paid_out": "paid",
    "completed": "paid",
    "rejected": "rejected",
    "declined": "rejected",
    "disqualified": "rejected",
    "pending": "pending",
    "in_review": "pending",
    "submitted": "pending",
    "processing": "pending",
}


def map_vyro_status(raw: Any) -> str:
    return _VYRO_STATUS_MAP.get(str(raw or "").strip().lower(), "pending")


def _norm_url(url: str | None) -> str:
    return str(url or "").strip().rstrip("/")


def sync_vyro(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    client: Any = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Fetch `/clips` and `/payouts/balance` from Vyro and update local `submissions` rows."""
    api, owned_http, pace = build_vyro_client(cfg, client, sleep_fn=sleep_fn)
    if api is None:
        return {
            "ok": False,
            "marketplace": "vyro",
            "reason": "needs_login",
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

    try:
        st_clips, clips_body = api.request_json("GET", "/clips")
        if st_clips >= 400 and st_clips not in (401, 403):
            st_clips, clips_body = api.request_json("GET", "/clips/me")
        if st_clips in (401, 403):
            return {
                "ok": False,
                "marketplace": "vyro",
                "reason": "needs_login",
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

        _human_pause(pace)
        st_bal, bal_body = api.request_json("GET", "/payouts/balance")
        if st_bal >= 400:
            st_bal, bal_body = api.request_json("GET", "/payments/balances")
        wallet_balance_usd = 0.0
        if st_bal < 400:
            bdata: dict[str, Any] = {}
            if isinstance(bal_body, list) and bal_body and isinstance(bal_body[0], dict):
                bdata = bal_body[0]
            elif isinstance(bal_body, dict):
                bdata = bal_body.get("data") if isinstance(bal_body.get("data"), dict) else bal_body
            for bk in ("availableBalance", "available", "balance", "pendingBalance", "totalBalance"):
                if bdata.get(bk) is not None:
                    try:
                        wallet_balance_usd = round(float(bdata[bk]), 2)
                        break
                    except (TypeError, ValueError):
                        pass

        items: list[dict[str, Any]] = []
        if isinstance(clips_body, list):
            items = [x for x in clips_body if isinstance(x, dict)]
        elif isinstance(clips_body, dict):
            for k in ("clips", "items", "data", "results"):
                val = clips_body.get(k)
                if isinstance(val, list):
                    items = [x for x in val if isinstance(x, dict)]
                    break
                if isinstance(val, dict) and isinstance(val.get("clips"), list):
                    items = [x for x in val["clips"] if isinstance(x, dict)]
                    break

        # Map vyro_id -> local campaign_id
        vyro_id_to_cid: dict[str, str] = {}
        for cr in conn.execute("SELECT id, json FROM campaigns WHERE LOWER(source)='vyro'").fetchall():
            try:
                cdict = json.loads(cr["json"] or "{}")
                vid = str((cdict.get("score_factors") or {}).get("vyro_id") or "")
                if vid:
                    vyro_id_to_cid[vid] = str(cr["id"])
            except ValueError:
                pass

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
            clip_id = str(item.get("_id") or item.get("id") or item.get("clipId") or "").strip()
            post_url = str(item.get("videoUrl") or item.get("postUrl") or item.get("url") or "").strip()
            camp_obj = item.get("campaign") if isinstance(item.get("campaign"), dict) else {}
            vyro_cid = str(item.get("campaignId") or camp_obj.get("_id") or camp_obj.get("id") or "").strip()
            slug = str(camp_obj.get("slug") or "").strip()
            local_cid = (
                vyro_id_to_cid.get(vyro_cid)
                or (f"vyro-{slug}" if slug else "")
                or (f"vyro-{vyro_cid}" if vyro_cid else "vyro-unknown")
            )

            mapped = map_vyro_status(item.get("status") or item.get("reviewStatus"))
            counts[mapped] = counts.get(mapped, 0) + 1

            views = int(float(item.get("verifiedViews") or item.get("views") or item.get("viewCount") or 0))
            min_views = int(float(item.get("minViews") or camp_obj.get("minViews") or VYRO_DEFAULT_MIN_VIEWS))
            views_to_min = max(0, min_views - views)

            raw_gross = (
                item.get("earnings")
                if item.get("earnings") is not None
                else (
                    item.get("accruedEarnings")
                    if item.get("accruedEarnings") is not None
                    else item.get("payoutAmount")
                )
            )
            gross = round(float(raw_gross or 0.0), 4)
            net = gross  # Vyro charges 0% fee to the clipper
            paid_amt = net if mapped == "paid" else 0.0
            rejection_note = str(
                item.get("rejectionReason")
                or item.get("rejectionNote")
                or item.get("reviewNote")
                or item.get("reason")
                or ""
            ).strip()

            if mapped in ("approved", "paid"):
                total_gross += gross
                total_net += net
            if mapped == "paid":
                total_paid += paid_amt

            sid = (
                (by_ref.get(clip_id) if clip_id else None)
                or (by_url.get(_norm_url(post_url)) if post_url else None)
                or (by_ref.get(f"vyro:{vyro_cid}:{post_url}") if vyro_cid and post_url else None)
            )
            row_status = "paid" if mapped == "paid" else ("rejected" if mapped == "rejected" else ("approved" if mapped == "approved" else "submitted"))
            cr_st = "approved" if mapped in ("approved", "paid") else mapped

            if sid:
                db.update_submission_sync(
                    conn,
                    sid,
                    status=row_status,
                    cr_status=cr_st,
                    cr_submission_id=clip_id or None,
                    cr_views=views,
                    views_to_min=views_to_min,
                    accrued_gross_usd=gross,
                    accrued_net_usd=net,
                    paid_usd=paid_amt,
                    payout_status="paid" if mapped == "paid" else None,
                    rejection_note=rejection_note or None,
                    commit=False,
                )
            elif clip_id or post_url:
                prow = conn.execute("SELECT id FROM posts WHERE RTRIM(post_url, '/')=?", (_norm_url(post_url),)).fetchone() if post_url else None
                sub = db.insert_submission(
                    conn,
                    post_id=int(prow["id"]) if prow is not None else None,
                    campaign_id=local_cid,
                    status=row_status,
                    marketplace_ref=clip_id or post_url,
                    cr_status=cr_st,
                    cr_submission_id=clip_id or None,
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
                    db.kv_set(conn, f"submission_meta:{sub.id}", json.dumps({"post_url": post_url, "marketplace": "vyro"}))

        now_s = iso()
        db.kv_set(conn, "vyro:wallet_balance_usd", str(wallet_balance_usd))
        db.kv_set(conn, "sync_vyro:last_synced_at", now_s)
        conn.commit()

        return {
            "ok": True,
            "marketplace": "vyro",
            "total": len(items),
            "approved": counts["approved"] + counts["paid"],
            "paid": counts["paid"],
            "pending": counts["pending"],
            "rejected": counts["rejected"],
            "accrued_gross_usd": round(total_gross, 2),
            "accrued_net_usd": round(total_net, 2),
            "paid_usd": round(total_paid, 2),
            "wallet_balance_usd": wallet_balance_usd,
            "last_synced_at": now_s,
        }
    finally:
        if owned_http is not None:
            owned_http.close()
