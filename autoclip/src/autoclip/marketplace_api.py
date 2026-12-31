"""JSON bridge for ContentRewards, Clipster, and Vyro used by `autoclip marketplace ...` and PublikClip Tauri."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from . import approval_policy, compliance, connections, db, fetch, handcampaign, payout, scout, submit, track
from .config import Config, iso
from .submit import sync_clipster, sync_cr, sync_vyro
from .types import Campaign, canonical_marketplace

VALID_SOURCES = ("contentrewards", "clipster", "vyro")

_BEAST_RE = re.compile(r"\b(beast\s*games|mr\s*beast|mrbeast)\b", re.I)
_GAMING_PUNCH_RE = re.compile(
    r"\b(beast\s*games|mrbeast|gaming|game|gamer|minecraft|fortnite|valorant|gta|rp|cod|warzone|roblox|stream|twitch|kick|challenge)\b",
    re.I,
)


def _norm_source(src: str | None) -> str:
    canon = canonical_marketplace(src)
    return re.sub(r"[^a-z0-9]", "", canon)


def is_beast_games_campaign(c: Campaign) -> bool:
    hay = f"{c.id} {c.title} {c.brief_text}"
    return bool(_BEAST_RE.search(hay))


def recommended_caption_preset(c: Campaign) -> str:
    """Return VYRA 1:1 caption preset (`gaming_punch` or `podcast_clean`) best matched to `c`."""
    if is_beast_games_campaign(c):
        return "gaming_punch"
    hay = f"{c.title} {c.kind} {c.brief_text}"
    if _GAMING_PUNCH_RE.search(hay):
        return "gaming_punch"
    return "podcast_clean"


def _serialize_campaign(conn: sqlite3.Connection, c: Campaign) -> dict[str, Any]:
    src = _norm_source(c.source) or "contentrewards"
    pasted = approval_policy.pasted_campaign(c)
    plats = list(c.platforms or [])
    us_rates: dict[str, float] = {}
    us_zero: list[str] = []
    us_payable: list[str] = []

    for p in plats:
        eff = compliance.effective_platform_rate_in_country(c, p, "US")
        if eff is None:
            eff = (c.cpm_by_platform or {}).get(p)
        if eff is None and pasted:
            continue
        rate_val = round(float(eff), 4) if eff is not None else 0.0
        us_rates[p] = rate_val
        if compliance.platform_earns_in_country(c, p, "US") and rate_val > 0.0:
            us_payable.append(p)
        else:
            us_zero.append(p)

    sf = c.score_factors or {}
    inputs = sf.get("inputs") if isinstance(sf.get("inputs"), dict) else {}
    rem_budget = c.budget_left_usd
    if rem_budget is not None:
        rem_budget = round(rem_budget, 2)
    elif inputs.get("budget_remaining_usd") is not None:
        try:
            rem_budget = round(float(inputs["budget_remaining_usd"]), 2)
        except (TypeError, ValueError):
            rem_budget = None
    elif c.budget_total is not None:
        rem_budget = round(max(0.0, float(c.budget_total) - float(c.budget_spent or 0.0)), 2)

    ready_clips = conn.execute(
        "SELECT COUNT(*) AS n FROM clips WHERE campaign_id=? AND status='ready'", (c.id,)
    ).fetchone()["n"]
    subs_count = conn.execute(
        "SELECT COUNT(*) AS n FROM submissions WHERE campaign_id=?", (c.id,)
    ).fetchone()["n"]

    brief_clean = re.sub(r"\s+", " ", (c.brief_text or "").strip())
    return {
        "id": c.id,
        "source": src,
        "title": c.title or c.id,
        "url": c.url,
        "status": c.status,
        "kind": c.kind,
        "score": round(float(c.score or 0.0), 2),
        "gated": bool(sf.get("gated")),
        "gate_reasons": list(sf.get("gate_reasons") or []),
        "is_beast_games": is_beast_games_campaign(c),
        "recommended_preset": recommended_caption_preset(c),
        "platforms": plats,
        "cpm_by_platform": {k: round(float(v), 4) for k, v in (c.cpm_by_platform or {}).items() if v is not None},
        "us_rates_by_platform": us_rates,
        "us_zero_platforms": us_zero,
        "us_payable_platforms": us_payable,
        "min_views": c.min_views if pasted else int(c.min_views or 0),
        "max_payout_per_clip": round(float(c.max_payout_per_clip), 2) if c.max_payout_per_clip is not None else None,
        "budget_total": round(float(c.budget_total), 2) if c.budget_total is not None else None,
        "budget_spent": round(float(c.budget_spent), 2) if c.budget_spent is not None else None,
        "budget_remaining": rem_budget,
        "ends_at": c.ends_at,
        "payout_delay_days": c.payout_delay_days,
        "requires_application": bool(c.requires_application),
        "required_tags": list(c.required_tags or []),
        "required_mentions": list(c.required_mentions or []),
        "min_length_s": c.min_length_s,
        "max_length_s": c.max_length_s,
        "source_footage_urls": list(c.source_footage_urls or []),
        "ready_clips_count": int(ready_clips or 0),
        "submissions_count": int(subs_count or 0),
        "brief_summary": brief_clean[:280],
    }


def list_campaigns(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    source: str | None = None,
    search: str | None = None,
    include_closed: bool = False,
) -> dict[str, Any]:
    """Return active/open/picked/joined campaigns across ContentRewards, Clipster, and Vyro for the UI & CLI."""
    want_src = _norm_source(source) if source and _norm_source(source) not in ("all", "") else ""
    want_beast = want_src in ("beastgames", "beast")
    if want_beast:
        want_src = ""
    q_text = (search or "").strip().lower()

    rows = conn.execute(
        """SELECT id FROM campaigns
           WHERE status NOT IN ('closed', 'done', 'dropped') OR ? = 1
           ORDER BY CASE status WHEN 'joined' THEN 0 WHEN 'picked' THEN 1 WHEN 'open' THEN 2 WHEN 'new' THEN 2 ELSE 3 END,
                    score DESC""",
        (1 if include_closed else 0,),
    ).fetchall()

    from datetime import datetime, timezone
    from . import loop
    from .types import LIVE_CAMPAIGN_STATUSES

    now = datetime.now(timezone.utc)
    all_active: list[dict[str, Any]] = []
    counts = {"total": 0, "contentrewards": 0, "clipster": 0, "vyro": 0, "beast_games": 0}

    for r in rows:
        camp = db.get_campaign(conn, str(r["id"]))
        if camp is None:
            continue
        if not include_closed and (
            camp.status not in LIVE_CAMPAIGN_STATUSES or not loop._campaign_live(camp, now, conn)
        ):
            continue
        src = _norm_source(camp.source) or "contentrewards"
        if src not in VALID_SOURCES and not approval_policy.hand_campaign(src):
            continue
        item = _serialize_campaign(conn, camp)
        counts["total"] += 1
        counts[src] = counts.get(src, 0) + 1
        if item["is_beast_games"]:
            counts["beast_games"] += 1

        if want_src and src != want_src:
            continue
        if want_beast and not item["is_beast_games"]:
            continue
        if q_text:
            blob = " ".join(
                [
                    item["id"],
                    item["title"],
                    item["source"],
                    item["brief_summary"],
                    " ".join(item["required_tags"]),
                    " ".join(item["required_mentions"]),
                ]
            ).lower()
            if q_text not in blob:
                continue
        all_active.append(item)

    # Sort Beast Games & unlocked positive-score campaigns prominently
    all_active.sort(
        key=lambda d: (
            1 if d["gated"] and not d["is_beast_games"] else 0,
            0 if d["is_beast_games"] else 1,
            -float(d["score"]),
        )
    )

    conns = {c.marketplace: c.to_dict() for c in connections.list_connections(conn, cfg)}
    return {
        "ok": True,
        "connections": conns,
        "counts": counts,
        "campaigns": all_active,
    }


def scout_live(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    source: str | None = None,
    adapters: list[Any] | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """Run live scout for `source` (or all 3 verified marketplaces) and return updated campaign list."""
    want_src = _norm_source(source) if source and _norm_source(source) not in ("all", "") else ""
    if adapters is None:
        from .scout.clipster import ClipsterAdapter
        from .scout.contentrewards import ContentRewardsAdapter
        from .scout.vyro import VyroAdapter

        mapping = {
            "contentrewards": ContentRewardsAdapter,
            "clipster": ClipsterAdapter,
            "vyro": VyroAdapter,
        }
        if want_src in mapping:
            adapters = [mapping[want_src]()]
        else:
            adapters = [ContentRewardsAdapter(), ClipsterAdapter(), VyroAdapter()]

    ranked = scout.run(conn, cfg, adapters=adapters, client=client)
    res = list_campaigns(conn, cfg, source=want_src or None)
    res["scouted"] = len(ranked)
    return res


def resolve_clip_source(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    campaign_id: str,
    downloader: Any = None,
) -> dict[str, Any]:
    """Resolve a local video file or direct video URL + recommended VYRA caption preset for `campaign_id`."""
    camp = db.get_campaign(conn, campaign_id)
    if camp is None:
        return {"ok": False, "error": "not_found", "message": f"Campaign {campaign_id!r} not found."}

    if approval_policy.pasted_campaign(camp):
        from datetime import datetime, timezone

        if why := handcampaign.work_stop(conn, cfg, camp, datetime.now(timezone.utc)):
            return {"ok": False, "error": "campaign_held", "message": why}
    preset = recommended_caption_preset(camp)

    # 1. Existing fetched local file in `sources`
    srows = conn.execute(
        "SELECT path FROM sources WHERE campaign_id=? ORDER BY created_at DESC", (camp.id,)
    ).fetchall()
    for sr in srows:
        p = Path(str(sr["path"] or ""))
        if p.is_file():
            return {
                "ok": True,
                "campaign_id": camp.id,
                "title": camp.title,
                "marketplace": _norm_source(camp.source),
                "source_url": str(p),
                "recommended_preset": preset,
                "required_tags": list(camp.required_tags or []),
                "required_mentions": list(camp.required_mentions or []),
            }

    urls = [str(u).strip() for u in (camp.source_footage_urls or []) if str(u).strip()]
    if not urls:
        return {
            "ok": False,
            "error": "no_footage",
            "message": f"Campaign '{camp.title or camp.id}' has no public footage link yet (join/open campaign first).",
        }

    # 2. If any URL is Drive / Dropbox / Frame.io / Google Doc / Notion, stage via fetch.run so PublikClip receives a clean local MP4
    first_url = urls[0]
    kind = fetch.classify(first_url)
    needs_stage = kind in ("gdoc", "gdrive_file", "gdrive_folder", "dropbox") or fetch.is_frameio(first_url) or fetch.is_notion(first_url)
    if needs_stage:
        try:
            fetched = fetch.run(conn, cfg, camp.id, downloader=downloader) if downloader else fetch.run(conn, cfg, camp.id)
            for src_rec in fetched:
                p = Path(src_rec.path)
                if p.is_file():
                    return {
                        "ok": True,
                        "campaign_id": camp.id,
                        "title": camp.title,
                        "marketplace": _norm_source(camp.source),
                        "source_url": str(p),
                        "recommended_preset": preset,
                        "required_tags": list(camp.required_tags or []),
                        "required_mentions": list(camp.required_mentions or []),
                    }
            # Re-check sources table in case sha256 already existed
            srows2 = conn.execute(
                "SELECT path FROM sources WHERE campaign_id=? ORDER BY created_at DESC", (camp.id,)
            ).fetchall()
            for sr in srows2:
                p = Path(str(sr["path"] or ""))
                if p.is_file():
                    return {
                        "ok": True,
                        "campaign_id": camp.id,
                        "title": camp.title,
                        "marketplace": _norm_source(camp.source),
                        "source_url": str(p),
                        "recommended_preset": preset,
                        "required_tags": list(camp.required_tags or []),
                        "required_mentions": list(camp.required_mentions or []),
                    }
        except Exception as e:
            return {"ok": False, "error": "fetch_failed", "message": f"Failed to stage campaign footage: {e}"}

    if camp.status in ("open", "new"):
        db.set_campaign_status(conn, camp.id, "picked")

    return {
        "ok": True,
        "campaign_id": camp.id,
        "title": camp.title,
        "marketplace": _norm_source(camp.source),
        "source_url": first_url,
        "recommended_preset": preset,
        "required_tags": list(camp.required_tags or []),
        "required_mentions": list(camp.required_mentions or []),
    }


def submit_campaign_url(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    campaign_id: str,
    post_url: str,
    platform: str | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """Submit `post_url` to `campaign_id` across ContentRewards, Clipster, or Vyro."""
    clean_url = str(post_url or "").strip()
    if not clean_url.startswith("https://"):
        return {"ok": False, "status": "bad_url", "message": "Post URL must start with https://"}
    camp = db.get_campaign(conn, campaign_id)
    if camp is None:
        return {"ok": False, "status": "not_found", "message": f"Campaign {campaign_id!r} not found."}

    sub = submit.submit_url(
        conn,
        cfg,
        campaign_id=campaign_id,
        post_url=clean_url,
        platform=platform,
        client=client,
    )
    return {
        "ok": sub.status == "submitted",
        "status": sub.status,
        "submission_id": sub.id,
        "campaign_id": camp.id,
        "campaign_title": camp.title,
        "marketplace": _norm_source(camp.source) or "contentrewards",
        "post_url": clean_url,
        "marketplace_ref": sub.marketplace_ref or "",
    }


def get_earnings(conn: sqlite3.Connection, cfg: Config) -> dict[str, Any]:
    """Unified marketplace approvals, views, rejections & earnings across ContentRewards, Clipster, and Vyro."""
    by_mkt: dict[str, dict[str, Any]] = {}
    hand_sources = conn.execute(
        "SELECT DISTINCT c.source FROM submissions s JOIN campaigns c ON c.id=s.campaign_id "
        "WHERE c.source IN ('promotefun','tryshoot','clipping') ORDER BY c.source"
    )
    for mkt in (*VALID_SOURCES, *(r["source"] for r in hand_sources)):
        bal_raw = db.kv_get(conn, f"{mkt}:wallet_balance_usd")
        last_sync = db.kv_get(conn, sync_cr.SYNC_LAST_KEY if mkt == "contentrewards" else f"sync_{mkt}:last_synced_at")
        wallet_bal = 0.0
        if bal_raw:
            try:
                wallet_bal = round(float(bal_raw), 2)
            except ValueError:
                wallet_bal = 0.0
        elif mkt == "contentrewards":
            wt_raw = db.kv_get(conn, "cr_payment_totals")
            if wt_raw:
                try:
                    wt = json.loads(wt_raw)
                    avail = wt.get("available_usd") if wt.get("available_usd") is not None else wt.get("withdrawable_usd")
                    if avail is not None:
                        wallet_bal = round(float(avail), 2)
                except (ValueError, TypeError):
                    pass
        by_mkt[mkt] = {
            "marketplace": mkt,
            "total": 0,
            "approved": 0,
            "paid": 0,
            "pending": 0,
            "rejected": 0,
            "accrued_gross_usd": 0.0,
            "accrued_net_usd": 0.0,
            "paid_usd": 0.0,
            "wallet_balance_usd": wallet_bal,
            "last_synced_at": last_sync,
        }

    rows = conn.execute(
        """SELECT s.id, s.post_id, s.campaign_id, s.status, s.marketplace_ref, s.submitted_at,
                  s.paid_usd, s.cr_status, s.cr_submission_id, s.cr_views, s.views_to_min,
                  s.accrued_gross_usd, s.accrued_net_usd, s.payout_status, s.rejection_note,
                  p.platform AS post_platform, p.post_url AS post_url,
                  c.source AS camp_source
           FROM submissions s
           LEFT JOIN posts p ON p.id = s.post_id
           LEFT JOIN campaigns c ON c.id = s.campaign_id
           ORDER BY COALESCE(s.submitted_at, '') DESC, s.rowid DESC
           LIMIT 200"""
    ).fetchall()

    totals = {
        "total": 0,
        "approved": 0,
        "paid": 0,
        "pending": 0,
        "rejected": 0,
        "accrued_gross_usd": 0.0,
        "accrued_net_usd": 0.0,
        "paid_usd": 0.0,
    }
    sub_rows: list[dict[str, Any]] = []

    _, said_by_campaign = payout.said_need_maps(conn)
    for r in rows:
        sid = str(r["id"])
        cid = str(r["campaign_id"] or "")
        camp = db.get_campaign(conn, cid) if cid else None
        raw_src = str(r["camp_source"] or (camp.source if camp else "") or "")
        if not raw_src:
            if cid.startswith("clipster-"):
                raw_src = "clipster"
            elif cid.startswith("vyro-"):
                raw_src = "vyro"
            else:
                raw_src = "contentrewards"
        mkt = _norm_source(raw_src)
        if mkt not in by_mkt:
            mkt = "contentrewards"

        meta_url = ""
        meta_plat = ""
        meta_raw = db.kv_get(conn, f"submission_meta:{sid}")
        if meta_raw:
            try:
                m = json.loads(meta_raw)
                meta_url = str(m.get("post_url") or "")
                meta_plat = str(m.get("platform") or "")
            except ValueError:
                pass

        post_url = str(r["post_url"] or meta_url or "")
        plat = str(r["post_platform"] or meta_plat or submit.infer_platform_from_url(post_url) or "")

        raw_st = str(r["cr_status"] or r["status"] or "pending").strip().lower()
        row_st = str(r["status"] or "").strip().lower()
        payout_st = str(r["payout_status"] or "").strip().lower()
        paid_usd = round(float(r["paid_usd"] or 0.0), 2)
        gross_usd = round(float(r["accrued_gross_usd"] or 0.0), 2)
        net_usd = round(float(r["accrued_net_usd"] or 0.0), 2)

        if row_st == "paid" or payout_st in ("paid", "complete", "completed") or paid_usd > 0:
            norm_status = "paid"
        elif raw_st in ("approved", "eligible", "active"):
            norm_status = "approved"
        elif raw_st in ("rejected", "declined", "ineligible", "disqualified") or row_st == "rejected":
            norm_status = "rejected"
        elif row_st == "expired":
            norm_status = "expired"
        else:
            norm_status = "pending"

        bucket = by_mkt[mkt]
        bucket["total"] += 1
        totals["total"] += 1
        if norm_status == "paid":
            bucket["paid"] += 1
            bucket["approved"] += 1
            totals["paid"] += 1
            totals["approved"] += 1
        elif norm_status == "approved":
            bucket["approved"] += 1
            totals["approved"] += 1
        elif norm_status == "rejected":
            bucket["rejected"] += 1
            totals["rejected"] += 1
        elif norm_status == "pending":
            bucket["pending"] += 1
            totals["pending"] += 1

        if norm_status in ("approved", "paid"):
            bucket["accrued_gross_usd"] = round(bucket["accrued_gross_usd"] + gross_usd, 2)
            bucket["accrued_net_usd"] = round(bucket["accrued_net_usd"] + net_usd, 2)
            totals["accrued_gross_usd"] = round(totals["accrued_gross_usd"] + gross_usd, 2)
            totals["accrued_net_usd"] = round(totals["accrued_net_usd"] + net_usd, 2)
        if paid_usd > 0:
            bucket["paid_usd"] = round(bucket["paid_usd"] + paid_usd, 2)
            totals["paid_usd"] = round(totals["paid_usd"] + paid_usd, 2)

        views_val = int(r["cr_views"]) if r["cr_views"] is not None else 0
        said = payout.submission_threshold(r["views_to_min"])
        if said is None:
            said = said_by_campaign.get((cid, plat.strip().lower()))
        vtm_val = payout.effective_need(conn, camp, plat, said=said) if camp else said

        sub_rows.append(
            {
                "id": sid,
                "campaign_id": cid,
                "campaign_title": (camp.title if camp and camp.title else cid),
                "marketplace": mkt,
                "platform": plat,
                "post_url": post_url,
                "cr_status": norm_status,
                "marketplace_views": views_val,
                "views_to_min": vtm_val,
                "accrued_gross_usd": gross_usd,
                "accrued_net_usd": net_usd,
                "paid_usd": paid_usd,
                "rejection_note": str(r["rejection_note"] or ""),
                "submitted_at": str(r["submitted_at"] or ""),
                "last_synced_at": bucket["last_synced_at"] or "",
            }
        )

    from . import payout_pages

    payout_rows = payout_pages.build_payout_rows(conn, cfg, by_mkt)
    claimable_usd = payout_pages.claimable_total_usd(payout_rows)
    return {
        "ok": True,
        **totals,
        "totals": totals,
        "by_marketplace": by_mkt,
        "submissions": sub_rows,
        "payouts": payout_rows,
        "claimable_usd": claimable_usd,
    }


def sync_marketplaces(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    source: str | None = None,
    clients: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run live approval/earnings sync across ContentRewards, Clipster, and Vyro and refresh `earnings.csv`."""
    from . import payout_pages

    want_raw = str(source or "").strip().lower()
    want = _norm_source(want_raw) if want_raw and want_raw != "all" else ""
    if want_raw and want_raw not in ("all", "") and want not in VALID_SOURCES:
        try:
            canon = payout_pages.canonical_site(want_raw)
        except ValueError:
            canon = ""
        if canon in payout_pages.PAYOUT_PAGES and not payout_pages.PAYOUT_PAGES[canon].sync_supported:
            page = payout_pages.PAYOUT_PAGES[canon]
            earnings = get_earnings(conn, cfg)
            return {
                "ok": True,
                "sync_results": {
                    canon: {
                        "ok": True,
                        "marketplace": canon,
                        "synced": False,
                        "reason": "manual_site",
                        "sync_reason": page.sync_reason,
                    }
                },
                "earnings": earnings,
            }
    targets = [want] if want in VALID_SOURCES else list(VALID_SOURCES)
    cmap = clients or {}
    results: dict[str, Any] = {}

    for mkt in targets:
        try:
            if mkt == "contentrewards":
                if "contentrewards" in cmap:
                    res = cmap["contentrewards"]
                elif hasattr(sync_cr, "run"):
                    res = sync_cr.run(cfg, conn=conn)
                else:
                    res = sync_cr.sync_contentrewards(conn, cfg, force=True)
            elif mkt == "clipster":
                res = sync_clipster.sync_clipster(conn, cfg, client=cmap.get("clipster"), force=True)
            elif mkt == "vyro":
                res = sync_vyro.sync_vyro(conn, cfg, client=cmap.get("vyro"))
            else:
                continue
            results[mkt] = res
        except Exception as e:
            results[mkt] = {"ok": False, "marketplace": mkt, "error": str(e)}

    try:
        track.write_earnings_csv(conn, cfg)
    except Exception:
        pass

    earnings = get_earnings(conn, cfg)
    return {
        # PO5: nothing could be read is a failure. One site of several failing is told per site.
        "ok": any(not isinstance(r, dict) or r.get("ok") is not False for r in results.values()),
        "sync_results": results,
        "earnings": earnings,
    }
