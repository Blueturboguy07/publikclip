"""Human-paced Vyro submission & balance sync (`autoclip sync-vyro`)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable

from .. import db
from ..config import iso
from ..scout.vyro import MIN_VIEWS as VYRO_DEFAULT_MIN_VIEWS
from .vyro import _human_pause, active_login, build_vyro_client, clear_approval_wait, page_link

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

_UNDECIDED_STORED_STATUSES = frozenset({"submitted", "pending", "unknown"})
_DECIDED_STATUSES = frozenset({"approved", "rejected", "paid"})


def map_vyro_status(raw: Any) -> str:
    return _VYRO_STATUS_MAP.get(str(raw or "").strip().lower(), "pending")


def _norm_url(url: str | None) -> str:
    """Vyro may name a Short by the watch address typed into its form (VH3), our posts by /shorts/: one key for both."""
    return page_link(url).rstrip("/")


def _post_by_url(conn: sqlite3.Connection, url: str) -> sqlite3.Row | None:
    key = _norm_url(url)
    vid = key.partition("watch?v=")[2][:11] if key.startswith("https://www.youtube.com/watch?v=") else ""
    for row in conn.execute("SELECT id, post_url FROM posts WHERE RTRIM(post_url, '/')=? OR (?<>'' AND instr(post_url, ?)>0)",
                            (key, vid, vid)):
        if _norm_url(row["post_url"]) == key:
            return row
    return None


def _as_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    if isinstance(val, dict):
        for k in ("amount", "value", "total", "gross", "net", "usd", "count", "views", "verified"):
            if val.get(k) is not None:
                return _as_float(val[k], default)
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _failed(reason: str) -> dict[str, Any]:
    return {
        "ok": False,
        "marketplace": "vyro",
        "reason": reason,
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


def sync_vyro(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    client: Any = None,
    sleep_fn: Callable[[float], None] | None = None,
    login: str | None = None,
) -> dict[str, Any]:
    """Fetch `/clips` and `/payouts/balance` from Vyro and update local `submissions` rows."""
    api, owned_http, pace = build_vyro_client(cfg, client, sleep_fn=sleep_fn)
    if api is None:
        return _failed("needs_login")

    eff_login = active_login(conn, client=api, login=login, remember=login is None)
    try:
        st_clips, clips_body = api.request_json("GET", "/clips")
        st_first = st_clips
        if st_clips >= 400:
            st_clips, clips_body = api.request_json("GET", "/clips/me")
        if st_clips in (401, 403) and st_first in (401, 403):
            return _failed("needs_login")
        if not 200 <= st_clips < 300:
            return _failed("read_failed")

        _human_pause(pace)
        st_bal, bal_body = api.request_json("GET", "/payouts/balance")
        if st_bal >= 400:
            st_bal, bal_body = api.request_json("GET", "/payments/balances")
        wallet_balance_usd: float | None = None
        payout_meta: dict[str, Any] = {}
        if st_bal < 400:
            bdata: dict[str, Any] = {}
            if isinstance(bal_body, list) and bal_body and isinstance(bal_body[0], dict):
                bdata = bal_body[0]
            elif isinstance(bal_body, dict):
                bdata = bal_body.get("data") if isinstance(bal_body.get("data"), dict) else bal_body
            # PO5: Only confirmed available/withdrawable balance is claimable, never pendingBalance or totalBalance.
            for bk in ("availableBalance", "available", "withdrawableBalance", "balance"):
                if bdata.get(bk) is not None:
                    try:
                        wallet_balance_usd = round(float(bdata[bk]), 2)
                        break
                    except (TypeError, ValueError):
                        pass
            for pk in ("pendingBalance", "pending"):
                if bdata.get(pk) is not None:
                    try:
                        payout_meta["pending_balance_usd"] = round(float(bdata[pk]), 2)
                        break
                    except (TypeError, ValueError):
                        pass
            for mk in ("minPayout", "minimumPayout", "min_payout_usd"):
                if bdata.get(mk) is not None:
                    try:
                        payout_meta["min_payout_usd"] = round(float(bdata[mk]), 2)
                        break
                    except (TypeError, ValueError):
                        pass
            if bdata.get("payoutMethodConfigured") is False or bdata.get("hasPayoutMethod") is False:
                payout_meta["payout_method_missing"] = True
            if bdata.get("kycVerified") is False or bdata.get("identityVerified") is False:
                payout_meta["identity_missing"] = True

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

        # Map vyro_id / slug -> local campaign_id
        vyro_id_to_cid: dict[str, str] = {}
        slug_to_cid: dict[str, str] = {}
        known_cids: set[str] = set()
        for cr in conn.execute("SELECT id, json FROM campaigns WHERE LOWER(source)='vyro'").fetchall():
            cid_s = str(cr["id"])
            known_cids.add(cid_s)
            if cid_s.startswith("vyro-"):
                slug_to_cid[cid_s[5:]] = cid_s
            try:
                cdict = json.loads(cr["json"] or "{}")
                sf = cdict.get("score_factors") or {}
                vid = str(sf.get("vyro_id") or "")
                if vid:
                    vyro_id_to_cid[vid] = cid_s
                cslug = str(sf.get("slug") or "").strip()
                if cslug:
                    slug_to_cid[cslug] = cid_s
            except ValueError:
                pass

        by_url: dict[str, str] = {}
        by_ref: dict[str, str] = {}
        by_sid_cid: dict[str, str] = {}
        by_sid_state: dict[str, tuple[str, str]] = {}
        for r in conn.execute(
            """SELECT s.id, s.campaign_id, s.status, s.cr_status, s.marketplace_ref, s.cr_submission_id, p.post_url
               FROM submissions s
               LEFT JOIN posts p ON p.id = s.post_id"""
        ).fetchall():
            sid = str(r["id"])
            if r["campaign_id"]:
                by_sid_cid[sid] = str(r["campaign_id"])
            by_sid_state[sid] = (
                str(r["status"] or "").strip().lower(),
                str(r["cr_status"] or "").strip().lower(),
            )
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
                or (slug_to_cid.get(slug) if slug else None)
                or (vyro_cid if vyro_cid in known_cids else None)
                or (f"vyro-{slug}" if slug else "")
                or (f"vyro-{vyro_cid}" if vyro_cid else "vyro-unknown")
            )

            mapped = map_vyro_status(item.get("status") or item.get("reviewStatus"))
            counts[mapped] = counts.get(mapped, 0) + 1

            views = int(_as_float(item.get("verifiedViews") or item.get("views") or item.get("viewCount") or 0))
            min_views = int(_as_float(item.get("minViews") or camp_obj.get("minViews") or VYRO_DEFAULT_MIN_VIEWS, VYRO_DEFAULT_MIN_VIEWS))
            views_to_min = min_views if min_views > 0 else None

            raw_gross = (
                item.get("earnings")
                if item.get("earnings") is not None
                else (
                    item.get("accruedEarnings")
                    if item.get("accruedEarnings") is not None
                    else item.get("payoutAmount")
                )
            )
            gross = round(_as_float(raw_gross, 0.0), 4)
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
                prev_status, prev_cr_status = by_sid_state.get(sid, ("", ""))
                was_undecided = (
                    prev_status in _UNDECIDED_STORED_STATUSES
                    and prev_cr_status not in _DECIDED_STATUSES
                )
                if was_undecided and mapped in _DECIDED_STATUSES:
                    for clear_cid in {c for c in (local_cid, by_sid_cid.get(sid, "")) if c and c != "vyro-unknown"}:
                        clear_approval_wait(conn, clear_cid, login=eff_login, commit=False)
                by_sid_state[sid] = (row_status, cr_st)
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
                prow = _post_by_url(conn, post_url) if post_url else None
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
        if wallet_balance_usd is not None:
            db.kv_set(conn, "vyro:wallet_balance_usd", str(wallet_balance_usd))
        if payout_meta:
            payout_meta["read_at"] = now_s
            db.kv_set(conn, "vyro:payout_meta", json.dumps(payout_meta))
        balance_read = 200 <= st_bal < 300
        if balance_read:  # PO5: the age shown belongs to the balance that is shown
            db.kv_set(conn, "sync_vyro:last_synced_at", now_s)
        conn.commit()

        return {
            "ok": balance_read,
            **({} if balance_read else {"reason": "read_failed"}),
            "marketplace": "vyro",
            "total": len(items),
            "approved": counts["approved"] + counts["paid"],
            "paid": counts["paid"],
            "pending": counts["pending"],
            "rejected": counts["rejected"],
            "accrued_gross_usd": round(total_gross, 2),
            "accrued_net_usd": round(total_net, 2),
            "paid_usd": round(total_paid, 2),
            "wallet_balance_usd": wallet_balance_usd if wallet_balance_usd is not None else 0.0,
            "last_synced_at": now_s if balance_read else db.kv_get(conn, "sync_vyro:last_synced_at"),
        }
    finally:
        if owned_http is not None:
            owned_http.close()
