"""Real vs estimated earnings report (`autoclip report-earnings`).

Separates ContentRewards Approved Accrued USD (Gross / Net), Paid Out USD, Pending Count (vs `views_to_min`),
Missing-on-CR Count, and Rejected Count (with exact brand rejection reasons) from public view estimates.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from typing import Any

from . import db, payout, track
from .config import Config, load
from .types import Campaign


def summarize_earnings(conn: sqlite3.Connection) -> dict[str, Any]:
    """Compute structured real ContentRewards + estimated earnings breakdown from `state.db`."""
    metrics_map = track.latest_metrics(conn)
    need_of_post, need_of = payout.said_need_maps(conn)
    rows = conn.execute(
        """SELECT p.id pid, p.account_id, p.platform, p.post_url,
                  s.id sub_id, s.campaign_id, s.status sstatus, s.paid_usd,
                  s.cr_status, s.cr_views, s.views_to_min,
                  s.accrued_gross_usd, s.accrued_net_usd,
                  s.payout_status, s.payout_complete_at, s.rejection_note,
                  c.source marketplace, c.json cjson
           FROM submissions s
           LEFT JOIN posts p ON p.id = s.post_id
           LEFT JOIN campaigns c ON c.id = s.campaign_id
           ORDER BY p.id, s.submitted_at"""
    ).fetchall()

    approved_count = 0
    approved_gross = 0.0
    approved_net = 0.0
    paid_out_usd = 0.0
    est_total_usd = 0.0

    pending_items: list[dict[str, Any]] = []
    pending_at_or_above_min = 0
    pending_below_min = 0
    missing_on_cr_count = 0

    rejected_count = 0
    reason_counts: Counter[str] = Counter()
    rejected_items: list[dict[str, Any]] = []

    for r in rows:
        pid = int(r["pid"]) if r["pid"] is not None else -1
        pub_views, lk, cm, _ = metrics_map.get(pid, (0, None, None, "")) if pid >= 0 else (0, None, None, "")
        cr_views = r["cr_views"]
        eff_views = int(cr_views) if (pub_views == 0 and cr_views is not None) else int(pub_views)

        cr_status = str(r["cr_status"] or "").strip().lower()
        sstatus = str(r["sstatus"] or "").strip().lower()
        paid = float(r["paid_usd"] or 0.0)
        gross = float(r["accrued_gross_usd"] or 0.0)
        net = float(r["accrued_net_usd"] or 0.0)
        v_to_min = payout.submission_threshold(r["views_to_min"])
        note = str(r["rejection_note"] or "").strip()
        camp = Campaign.from_json(r["cjson"]) if r["cjson"] else None

        paid_out_usd += paid

        if cr_status == "rejected" or sstatus == "rejected":
            rejected_count += 1
            reason_key = note or "unspecified rejection"
            reason_counts[reason_key] += 1
            rejected_items.append({
                "submission_id": r["sub_id"],
                "campaign": (camp.title if camp and camp.title else "") or r["campaign_id"] or "",
                "account": r["account_id"] or "",
                "post_url": r["post_url"] or "",
                "reason": reason_key,
            })
            est = 0.0
        elif cr_status == "missing_on_cr":
            missing_on_cr_count += 1
            est = 0.0
        else:
            plat = str(r["platform"] or "").strip().lower()
            said = v_to_min or need_of_post.get(pid, need_of.get((str(r["campaign_id"] or ""), plat)))
            eff_need = payout.effective_need(conn, camp, plat, said=said) if camp else said
            val = payout.payable_usd(camp, plat, eff_views, conn=conn, need=eff_need, require_known_need=False, likes=lk, comments=cm)
            est = float(val or 0.0)
            if cr_status == "approved" or sstatus in ("approved", "paid"):
                approved_count += 1
                approved_gross += gross
                approved_net += net
            else:
                checked_views = cr_views if cr_views is not None else (pub_views if pid in metrics_map else None)
                if eff_need is not None and checked_views is not None:
                    if int(checked_views) >= eff_need:
                        pending_at_or_above_min += 1
                    else:
                        pending_below_min += 1
                pending_items.append({
                    "submission_id": r["sub_id"],
                    "campaign": (camp.title if camp and camp.title else "") or r["campaign_id"] or "",
                    "account": r["account_id"] or "",
                    "platform": r["platform"] or "",
                    "views": eff_views,
                    "cr_views": int(cr_views) if cr_views is not None else None,
                    "views_to_min": v_to_min,
                    "need": eff_need,
                    "post_url": r["post_url"] or "",
                })

        est_total_usd += est

    wallet_totals_raw = db.kv_get(conn, "cr_payment_totals")
    wallet_totals: dict[str, Any] | None = None
    if wallet_totals_raw:
        try:
            wallet_totals = json.loads(wallet_totals_raw)
        except ValueError:
            wallet_totals = None

    return {
        "total_submissions": len(rows),
        "approved_count": approved_count,
        "approved_accrued_gross_usd": round(approved_gross, 2),
        "approved_accrued_net_usd": round(approved_net, 2),
        "paid_out_usd": round(paid_out_usd, 2),
        "est_usd": round(est_total_usd, 2),
        "pending_count": len(pending_items),
        "pending_met_min_views_count": pending_at_or_above_min,
        "pending_below_min_views_count": pending_below_min,
        "pending_items": pending_items,
        "missing_on_cr_count": missing_on_cr_count,
        "rejected_count": rejected_count,
        "rejected_reasons": [{"reason": k, "count": v} for k, v in reason_counts.most_common()],
        "rejected_items": rejected_items,
        "cr_wallet_totals": wallet_totals,
    }


def format_report(summary: dict[str, Any]) -> str:
    """Render a clean operator summary distinguishing real approved/paid CR dollars from estimates."""
    lines = [
        "=== Autoclip Earnings Report ===",
        (
            f"Approved Accrued USD (Gross / Net): "
            f"${summary['approved_accrued_gross_usd']:.2f} gross / "
            f"${summary['approved_accrued_net_usd']:.2f} net "
            f"({summary['approved_count']} approved)"
        ),
        f"Paid Out USD: ${summary['paid_out_usd']:.2f}",
        f"Estimated USD: ${summary['est_usd']:.2f}",
        (
            f"Pending Count (vs views_to_min): {summary['pending_count']} pending "
            f"({summary['pending_met_min_views_count']} met min views, "
            f"{summary['pending_below_min_views_count']} below views_to_min)"
        ),
    ]
    for item in summary.get("pending_items", [])[:10]:
        vtm = item.get("views_to_min")
        vtm_str = f"views_to_min={vtm}" if vtm is not None else "views_to_min=unknown"
        lines.append(
            f"  - [pending] {item['campaign']} ({item['account']}): "
            f"views={item['views']}, {vtm_str}"
        )
    if summary.get("missing_on_cr_count", 0):
        lines.append(f"Missing on CR Count: {summary['missing_on_cr_count']}")

    lines.append(f"Rejected Count: {summary['rejected_count']}")
    for r in summary.get("rejected_reasons", []):
        lines.append(f"  - {r['count']}x: {r['reason']}")
    return "\n".join(lines)


def run(cfg: Config, *, as_json: bool = False) -> str:
    conn = db.connect(cfg)
    try:
        summary = summarize_earnings(conn)
    finally:
        conn.close()
    return json.dumps(summary, indent=2) if as_json else format_report(summary)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="autoclip-report-earnings")
    ap.add_argument("--home", help="autoclip home directory")
    ap.add_argument("--json", action="store_true", help="output JSON")
    args = ap.parse_args(argv)
    cfg = load(args.home)
    print(run(cfg, as_json=args.json))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
