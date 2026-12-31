"""ContentRewards cookie-authenticated JSON API sync (approvals, payouts, followers, and campaign rules).

Clones the logged-in Chromium profile read-only to a scratch directory (ignoring Chrome lock files and caches,
always removed in `finally:`) so it never blocks `submit`.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from .. import compliance, connections, db, memberrules
from ..config import Config, iso, log_event
from ..post.browser import own_bundled, own_chrome

STAGE = "sync_cr"
CR_HOME_URL = "https://contentrewards.com/c/home"
CR_SOCIAL_ACCOUNTS_KEY = "cr_social_accounts"
CR_SOCIAL_ACCOUNTS_AT_KEY = "cr_social_accounts_at"
_CR_RECONNECT_STATUSES = frozenset({
    "expired",
    "disconnected",
    "reconnect",
    "needs_reconnect",
    "token_expired",
    "reauth_required",
})
_CR_UNLINKED_STATUSES = frozenset({"unlinked", "removed", "deleted", "inactive"})
SYNC_LAST_KEY = "cr_sync:last_at"
SYNC_MIN_INTERVAL_S = 15 * 60  # 15 minutes
MISSING_ON_CR_GRACE = timedelta(hours=2)

_LOCK_AND_CACHE_NAMES = frozenset({
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
    "Lockfile",
    "lockfile",
    "parent.lock",
    "Cache",
    "Code Cache",
    "GPUCache",
    "GrShaderCache",
    "ShaderCache",
    "DawnCache",
    "DawnWebGPUCache",
    "DawnGraphiteCache",
    "Crashpad",
    "BrowserMetrics",
    "Service Worker",
})

_YT_SHORT_OR_EMBED_RE = re.compile(r"/(?:shorts|embed|v|live)/([A-Za-z0-9_-]{11})(?:[/?#]|$)")
_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_IG_POST_RE = re.compile(r"(?:/[A-Za-z0-9._]+)?/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)(?:[/?#]|$)")
_TT_VIDEO_RE = re.compile(r"/video/(\d+)(?:[/?#]|$)")
_X_STATUS_RE = re.compile(r"/status/(\d+)(?:[/?#]|$)")


def normalize_post_key(
    platform: str | None, post_url: str | None, post_id: str | None = None
) -> tuple[str, str] | None:
    """Return canonical `(platform, canonical_video_id)` joining YouTube `watch?v=` <-> `/shorts/` and IG `/reel/`."""
    aliases = {"yt": "youtube", "ig": "instagram", "twitter": "x"}
    plat = str(platform or "").strip().lower()
    plat = aliases.get(plat, plat)
    url = str(post_url or "").strip()
    pid = str(post_id or "").strip()

    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        path = parsed.path
    except ValueError:
        parsed, host, path = None, "", ""

    domains = {
        "youtube": ("youtube.com", "youtube-nocookie.com", "youtu.be"),
        "instagram": ("instagram.com",),
        "tiktok": ("tiktok.com",),
        "x": ("twitter.com", "x.com"),
    }
    for canonical, names in domains.items():
        if any(host == name or host.endswith("." + name) for name in names):
            plat = canonical
            break

    if plat == "youtube":
        if host == "youtu.be" or host.endswith(".youtu.be"):
            seg = path.strip("/").split("/", 1)[0]
            if _YT_ID_RE.fullmatch(seg):
                return ("youtube", seg)
        m = _YT_SHORT_OR_EMBED_RE.match(path)
        if m:
            return ("youtube", m.group(1))
        if parsed and path.rstrip("/") == "/watch":
            ids = set(parse_qs(parsed.query).get("v", ()))
            if len(ids) == 1 and _YT_ID_RE.fullmatch(video_id := next(iter(ids))):
                return ("youtube", video_id)

    if plat == "instagram" and (m := _IG_POST_RE.match(path)):
        return ("instagram", m.group(1))
    if plat == "tiktok" and (m := _TT_VIDEO_RE.search(path)):
        return ("tiktok", m.group(1))
    if plat == "x" and (m := _X_STATUS_RE.search(path)):
        return ("x", m.group(1))

    if plat and pid:
        return (plat, pid)
    if plat and url:
        # Preserve v= for a legacy/noncanonical watch URL so unrelated videos don't collapse to /watch.
        clean_u = url.split("#", 1)[0] if plat == "youtube" and path.rstrip("/") == "/watch" else url.split("?", 1)[0].split("#", 1)[0]
        return (plat, clean_u.rstrip("/"))
    return None


def _ignore_chrome_locks(_dirpath: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if (
            name in _LOCK_AND_CACHE_NAMES
            or name.startswith("Singleton")
            or name.startswith(".org.chromium.")
            or name.endswith(".lock")
        ):
            ignored.add(name)
    return ignored


def resolve_cr_profile_dir(cfg: Config) -> Path | None:
    """Locate the ContentRewards Chromium profile directory if it exists on disk."""
    raw = (cfg.settings or {}).get("marketplace_profile_dir")
    candidates: list[Path] = []
    if raw:
        p = Path(str(raw)).expanduser()
        if not p.is_absolute():
            candidates.append(cfg.data_dir / p)
            candidates.append(cfg.home / p)
        else:
            candidates.append(p)
    try:
        candidates.append(connections.profile_dir(cfg, "contentrewards"))
    except Exception:
        pass
    for cand in candidates:
        if cand.is_dir():
            return cand
    return None


def clone_profile_readonly(src_dir: Path) -> Path:
    """Copy `src_dir` into a fresh temporary directory while skipping Chrome Singleton/Lockfile locks."""
    tmp_root = Path(tempfile.mkdtemp(prefix="autoclip-cr-sync-"))
    dst = tmp_root / "profile"
    shutil.copytree(
        src_dir,
        dst,
        symlinks=True,
        ignore_dangling_symlinks=True,
        ignore=_ignore_chrome_locks,
    )
    return tmp_root


def _raw_cr_campaign_id(cid: str) -> str:
    return cid[3:] if cid.startswith("cr-") and len(cid) > 3 else cid


def _target_cr_campaigns(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Return `[(local_campaign_id, raw_cr_id)]` for active/buffered/submitted ContentRewards campaigns."""
    rows = conn.execute(
        """SELECT DISTINCT c.id, c.source, c.status
           FROM campaigns c
           WHERE LOWER(REPLACE(c.source, ' ', '')) = 'contentrewards'
             AND (
               c.status IN ('open', 'picked', 'joined')
               OR EXISTS (SELECT 1 FROM clips cl WHERE cl.campaign_id = c.id AND cl.status = 'ready')
               OR EXISTS (SELECT 1 FROM submissions s WHERE s.campaign_id = c.id)
             )
           ORDER BY CASE c.status WHEN 'joined' THEN 0 WHEN 'picked' THEN 1 ELSE 2 END, c.score DESC
           LIMIT 50"""
    ).fetchall()
    return [(str(r["id"]), _raw_cr_campaign_id(str(r["id"]))) for r in rows]


_PAGE_FETCH_JS = """
async ({ campaignIds }) => {
  const getJson = async (url) => {
    try {
      const resp = await fetch(url, {
        method: "GET",
        credentials: "include",
        headers: { "Accept": "application/json" }
      });
      if (!resp.ok) {
        return { _ok: false, _status: resp.status, _url: url };
      }
      const data = await resp.json();
      return { _ok: true, _status: resp.status, body: data };
    } catch (err) {
      return { _ok: false, _status: 0, _error: String(err), _url: url };
    }
  };

  const countsResp = await getJson("/api/submission/submissions/counts?creatorView=true");
  const statuses = ["approved", "pending", "rejected", "deleted"];
  const submissionsByStatus = {};
  let allStatusesOk = countsResp._ok;
  let userId = null;

  for (const st of statuses) {
    let cursor = null;
    const items = [];
    for (let pageIdx = 0; pageIdx < 20; pageIdx++) {
      const qs = new URLSearchParams({
        limit: "50",
        creatorView: "true",
        retainer: "false",
        status: st,
      });
      if (cursor) qs.set("cursor", cursor);
      const r = await getJson(`/api/submission/submissions?${qs.toString()}`);
      if (!r._ok) {
        allStatusesOk = false;
        break;
      }
      const payload = r.body && r.body.data !== undefined ? r.body.data : r.body;
      const list = Array.isArray(payload)
        ? payload
        : (payload && Array.isArray(payload.items) ? payload.items
           : (payload && Array.isArray(payload.submissions) ? payload.submissions : []));
      for (const item of list) {
        items.push(item);
        if (!userId && item && item.userId) userId = item.userId;
      }
      const nextCursor = (payload && (payload.nextCursor || payload.cursor)) || (r.body && r.body.nextCursor) || null;
      if (!nextCursor || list.length === 0 || nextCursor === cursor) break;
      cursor = nextCursor;
    }
    submissionsByStatus[st] = items;
  }

  if (!userId) {
    for (const probe of ["/api/auth/get-session", "/api/user/me", "/api/user/profile"]) {
      const pr = await getJson(probe);
      if (pr._ok && pr.body) {
        const b = pr.body.data || pr.body;
        userId = (b.user && b.user.id) || b.userId || b.id || null;
        if (userId) break;
      }
    }
  }

  const payouts = [];
  if (userId) {
    let pCursor = null;
    for (let i = 0; i < 10; i++) {
      const qs = new URLSearchParams({ limit: "100", userIds: String(userId) });
      if (pCursor) qs.set("cursor", pCursor);
      const pr = await getJson(`/api/submission/payouts?${qs.toString()}`);
      if (!pr._ok) break;
      const payload = pr.body && pr.body.data !== undefined ? pr.body.data : pr.body;
      const list = Array.isArray(payload)
        ? payload
        : (payload && Array.isArray(payload.items) ? payload.items
           : (payload && Array.isArray(payload.payouts) ? payload.payouts : []));
      for (const p of list) payouts.push(p);
      const nextCursor = (payload && (payload.nextCursor || payload.cursor)) || (pr.body && pr.body.nextCursor) || null;
      if (!nextCursor || list.length === 0 || nextCursor === pCursor) break;
      pCursor = nextCursor;
    }
  }

  const paymentTotalsResp = await getJson("/api/payments/received-payments/totals");
  const socialAccountsResp = userId
    ? await getJson(`/api/user/social-media-accounts?userId=${encodeURIComponent(String(userId))}`)
    : { _ok: false };

  const campaigns = {};
  for (const cid of campaignIds || []) {
    const [detail, terms] = await Promise.all([
      getJson(`/api/campaign/campaigns/${encodeURIComponent(cid)}`),
      getJson(`/api/submission/campaigns/${encodeURIComponent(cid)}/my-payout-terms`),
    ]);
    campaigns[cid] = {
      detail: detail._ok ? detail.body : null,
      payoutTerms: terms._ok ? terms.body : null,
    };
  }

  const intakeByCampaign = {};
  const ids = Array.isArray(campaignIds) ? campaignIds : [];
  for (let i = 0; i < ids.length; i += 25) {
    const chunk = ids.slice(i, i + 25);
    if (!chunk.length) continue;
    const ir = await getJson(`/api/submission/submissions/intake?campaignIds=${chunk.map(encodeURIComponent).join(",")}`);
    if (ir._ok && ir.body) {
      const d = ir.body.data !== undefined ? ir.body.data : ir.body;
      if (Array.isArray(d)) {
        for (const entry of d) {
          if (entry && entry.campaignId) intakeByCampaign[entry.campaignId] = entry;
        }
      } else if (d && typeof d === "object") {
        for (const [k, v] of Object.entries(d)) {
          intakeByCampaign[k] = v;
        }
      }
    }
  }

  return {
    authenticated: Boolean(countsResp._ok && countsResp._status === 200),
    allStatusesOk,
    userId,
    counts: countsResp._ok ? countsResp.body : null,
    submissionsByStatus,
    payouts,
    paymentTotals: paymentTotalsResp._ok ? paymentTotalsResp.body : null,
    socialAccounts: socialAccountsResp._ok ? socialAccountsResp.body : null,
    campaigns,
    intakeByCampaign,
  };
}
"""


def _fetch_live_cr_payload(profile_dir: Path, campaign_ids: list[str]) -> dict[str, Any]:
    """Clone `profile_dir` read-only and fetch all ContentRewards creator JSON endpoints headlessly."""
    tmp_root = clone_profile_readonly(profile_dir)
    cloned_profile = tmp_root / "profile"
    try:
        try:
            from patchright.sync_api import sync_playwright  # type: ignore[import-not-found]
        except ImportError:
            from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            ctx = None
            launch_kwargs = {
                "headless": True,
                "args": ["--disable-blink-features=AutomationControlled", "--no-first-run", "--no-default-browser-check"],
                "viewport": {"width": 1280, "height": 800},
            }
            try:
                ctx = pw.chromium.launch_persistent_context(str(cloned_profile), channel="chrome", **own_chrome(), **launch_kwargs)
            except Exception:
                ctx = pw.chromium.launch_persistent_context(str(cloned_profile), **own_bundled(pw), **launch_kwargs)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(CR_HOME_URL, wait_until="domcontentloaded", timeout=30_000)
                if "/login" in (page.url or "").lower() or "/sign-in" in (page.url or "").lower():
                    return {"authenticated": False, "error": f"redirected to login: {page.url}"}
                data = page.evaluate(_PAGE_FETCH_JS, {"campaignIds": campaign_ids})
                return data if isinstance(data, dict) else {"authenticated": False, "error": "invalid_payload"}
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def _cents_to_usd(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    try:
        return round(float(val) / 100.0, 2)
    except (TypeError, ValueError):
        return 0.0


def _int_or_none(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _unwrap_list(payload: Any, *keys: str) -> list[dict[str, Any]]:
    if payload is None:
        return []
    cur = payload.get("data") if isinstance(payload, dict) and "data" in payload else payload
    if isinstance(cur, list):
        return [x for x in cur if isinstance(x, dict)]
    if isinstance(cur, dict):
        for k in keys:
            if isinstance(cur.get(k), list):
                return [x for x in cur[k] if isinstance(x, dict)]
    return []


def _aggregate_payouts(payout_items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Aggregate ContentRewards payout rows keyed by `submissionId`."""
    by_sub: dict[str, dict[str, Any]] = {}
    status_rank = {"completed": 5, "paid": 5, "processing": 4, "pending": 3, "failed": 2, "cancelled": 1}
    for p in payout_items:
        sub_id = str(p.get("submissionId") or "").strip()
        if not sub_id:
            continue
        st = str(p.get("status") or "").strip().lower()
        bucket = by_sub.setdefault(
            sub_id,
            {
                "paid_usd": 0.0,
                "accrued_gross_usd": 0.0,
                "accrued_net_usd": 0.0,
                "payout_status": "",
                "payout_complete_at": None,
                "_rank": 0,
            },
        )
        if st in ("cancelled", "canceled", "failed"):
            if status_rank.get(st, 0) > bucket["_rank"]:
                bucket["_rank"] = status_rank.get(st, 0)
                bucket["payout_status"] = st
            continue

        acc_gross = p.get("accruedAmount")
        acc_net = p.get("accruedNetAmount")
        fin_gross = p.get("amount")
        fin_net = p.get("netAmount")

        if st in ("completed", "paid"):
            paid_inc = _cents_to_usd(fin_net if fin_net not in (None, "") else (acc_net if acc_net not in (None, "") else fin_gross))
            bucket["paid_usd"] = round(bucket["paid_usd"] + paid_inc, 2)
            gross_inc = _cents_to_usd(acc_gross if acc_gross not in (None, "") else fin_gross)
            net_inc = _cents_to_usd(acc_net if acc_net not in (None, "") else (fin_net if fin_net not in (None, "") else fin_gross))
            bucket["accrued_gross_usd"] = round(bucket["accrued_gross_usd"] + gross_inc, 2)
            bucket["accrued_net_usd"] = round(bucket["accrued_net_usd"] + net_inc, 2)
            if p.get("completeAt"):
                bucket["payout_complete_at"] = str(p["completeAt"])
        else:
            gross_inc = _cents_to_usd(acc_gross if acc_gross not in (None, "") else fin_gross)
            net_inc = _cents_to_usd(acc_net if acc_net not in (None, "") else fin_net)
            bucket["accrued_gross_usd"] = round(bucket["accrued_gross_usd"] + gross_inc, 2)
            bucket["accrued_net_usd"] = round(bucket["accrued_net_usd"] + net_inc, 2)

        rk = status_rank.get(st, 1)
        if rk >= bucket["_rank"]:
            bucket["_rank"] = rk
            bucket["payout_status"] = st or bucket["payout_status"]

    return by_sub


def apply_cr_payload(
    conn: sqlite3.Connection,
    cfg: Config,
    payload: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Apply fetched ContentRewards JSON payload to `state.db` (submissions, payouts, followers, campaigns, quarantine)."""
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    if not payload.get("authenticated", True):
        return {"ok": False, "error": payload.get("error") or "not_authenticated"}

    payout_items = _unwrap_list(payload.get("payouts"), "items", "payouts")
    payouts_by_sub = _aggregate_payouts(payout_items)

    sub_by_post_id: dict[int, sqlite3.Row] = {}
    sub_by_cr_id: dict[str, sqlite3.Row] = {}
    for srow in conn.execute("SELECT * FROM submissions ORDER BY submitted_at, id"):
        if srow["post_id"] is not None:
            sub_by_post_id[int(srow["post_id"])] = srow
        if srow["cr_submission_id"]:
            sub_by_cr_id[str(srow["cr_submission_id"])] = srow

    post_by_key: dict[tuple[str, str], sqlite3.Row] = {}
    for prow in conn.execute("SELECT id, account_id, platform, post_url, post_id, posted_at FROM posts ORDER BY id"):
        key = normalize_post_key(prow["platform"], prow["post_url"], prow["post_id"])
        if key is None:
            continue
        saved = post_by_key.get(key)
        if saved is None or (prow["id"] in sub_by_post_id and saved["id"] not in sub_by_post_id):
            post_by_key[key] = prow

    subs_by_status = payload.get("submissionsByStatus") or {}
    ordered_cr_items: list[tuple[str, dict[str, Any]]] = []
    for st_name in ("approved", "pending", "rejected", "deleted"):
        raw_list = subs_by_status.get(st_name) or []
        if isinstance(raw_list, list):
            for it in raw_list:
                if isinstance(it, dict):
                    ordered_cr_items.append((st_name, it))

    matched_local_sub_ids: set[str] = set()
    matched_post_ids: set[int] = set()
    updated_subs = 0

    for bucket_status, item in ordered_cr_items:
        cr_sub_id = str(item.get("id") or "").strip()
        is_deleted = bool(item.get("isDeleted")) or bucket_status == "deleted"
        raw_status = str(item.get("status") or bucket_status).strip().lower()
        if item.get("brandRejected") and raw_status != "rejected":
            raw_status = "rejected"

        smp = item.get("socialMediaPost") if isinstance(item.get("socialMediaPost"), dict) else {}
        key = normalize_post_key(
            smp.get("platform") or item.get("platform"),
            smp.get("postUrl") or item.get("postUrl"),
            smp.get("postId") or item.get("postId"),
        )

        local_sub = sub_by_cr_id.get(cr_sub_id) if cr_sub_id else None
        prow = post_by_key.get(key) if key is not None else None
        if local_sub is None and prow is not None:
            local_sub = sub_by_post_id.get(int(prow["id"]))

        if prow is not None and int(prow["id"]) in matched_post_ids and is_deleted:
            continue

        if is_deleted and raw_status != "approved":
            cr_status = "missing_on_cr"
        elif raw_status in ("approved", "pending", "rejected"):
            cr_status = raw_status
        else:
            cr_status = "pending"

        rejection_note = str(item.get("rejectionNote") or "").strip()
        cr_reviewed_at = str(item.get("reviewedAt") or "").strip() or None
        cr_views = _int_or_none(smp.get("views"))
        cr_likes = _int_or_none(smp.get("likes"))
        cr_comments = _int_or_none(smp.get("comments"))
        cpm_terms = item.get("cpmTerms") if isinstance(item.get("cpmTerms"), dict) else {}
        # Content Rewards supplies the total threshold, independent of this clip's views.
        views_to_min = _int_or_none(cpm_terms.get("viewsToMinimum"))

        pinfo = payouts_by_sub.get(cr_sub_id, {})
        paid_usd = float(pinfo.get("paid_usd") or 0.0)
        accrued_gross_usd = float(pinfo.get("accrued_gross_usd") or 0.0)
        accrued_net_usd = float(pinfo.get("accrued_net_usd") or 0.0)
        payout_status = str(pinfo.get("payout_status") or "") or None
        payout_complete_at = pinfo.get("payout_complete_at")

        if cr_status in ("rejected", "missing_on_cr"):
            local_status = "rejected" if cr_status == "rejected" else "submitted"
        elif paid_usd > 0:
            local_status = "paid"
        elif cr_status == "approved":
            local_status = "approved"
        else:
            local_status = "submitted"

        if local_sub is not None:
            sid = str(local_sub["id"])
            matched_local_sub_ids.add(sid)
            if local_sub["post_id"] is not None:
                matched_post_ids.add(int(local_sub["post_id"]))
            keep_paid = paid_usd if paid_usd > 0 else float(local_sub["paid_usd"] or 0.0)
            conn.execute(
                """UPDATE submissions
                   SET status=?, paid_usd=?, cr_status=?, cr_submission_id=?, cr_views=?, views_to_min=?,
                       accrued_gross_usd=?, accrued_net_usd=?, payout_status=?, payout_complete_at=?, rejection_note=?,
                       cr_reviewed_at=COALESCE(?, cr_reviewed_at),
                       cr_likes=COALESCE(?, cr_likes),
                       cr_comments=COALESCE(?, cr_comments)
                   WHERE id=?""",
                (
                    local_status,
                    keep_paid,
                    cr_status,
                    cr_sub_id or local_sub["cr_submission_id"],
                    cr_views,
                    views_to_min,
                    accrued_gross_usd,
                    accrued_net_usd,
                    payout_status,
                    payout_complete_at,
                    rejection_note,
                    cr_reviewed_at,
                    cr_likes,
                    cr_comments,
                    sid,
                ),
            )
            updated_subs += 1
        elif prow is not None and not is_deleted:
            pid = int(prow["id"])
            matched_post_ids.add(pid)
            new_id = cr_sub_id or str(uuid.uuid4())
            camp_id = str(item.get("campaignId") or "")
            submitted_at = str(item.get("createdAt") or prow["posted_at"] or iso(now_dt))
            conn.execute(
                """INSERT OR IGNORE INTO submissions(
                     id, post_id, campaign_id, status, marketplace_ref, submitted_at, paid_usd,
                     cr_status, cr_submission_id, cr_views, views_to_min,
                     accrued_gross_usd, accrued_net_usd, payout_status, payout_complete_at, rejection_note,
                     cr_reviewed_at, cr_likes, cr_comments
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    new_id,
                    pid,
                    camp_id,
                    local_status,
                    f"cr:{cr_sub_id}" if cr_sub_id else "cr:sync",
                    submitted_at,
                    paid_usd,
                    cr_status,
                    cr_sub_id or None,
                    cr_views,
                    views_to_min,
                    accrued_gross_usd,
                    accrued_net_usd,
                    payout_status,
                    payout_complete_at,
                    rejection_note,
                    cr_reviewed_at,
                    cr_likes,
                    cr_comments,
                ),
            )
            matched_local_sub_ids.add(new_id)
            updated_subs += 1

    missing_marked = 0
    if payload.get("allStatusesOk", True) and subs_by_status is not None:
        cutoff = now_dt - MISSING_ON_CR_GRACE
        local_cr_rows = conn.execute(
            """SELECT s.id, s.post_id, s.submitted_at, s.status, s.cr_status, p.posted_at, c.source
               FROM submissions s
               LEFT JOIN posts p ON p.id = s.post_id
               LEFT JOIN campaigns c ON c.id = s.campaign_id"""
        ).fetchall()
        for r in local_cr_rows:
            sid = str(r["id"])
            if sid in matched_local_sub_ids:
                continue
            src = re.sub(r"[^a-z0-9]", "", str(r["source"] or "contentrewards").lower())
            if src and src != "contentrewards":
                continue
            if str(r["status"] or "") not in ("submitted", "unknown"):
                continue
            sub_dt = _parse_iso_dt(r["submitted_at"]) or _parse_iso_dt(r["posted_at"])
            if sub_dt is not None and sub_dt <= cutoff:
                conn.execute("UPDATE submissions SET cr_status='missing_on_cr' WHERE id=?", (sid,))
                missing_marked += 1

    social_list = _unwrap_list(payload.get("socialAccounts"), "accounts", "items", "socialMediaAccounts")
    followers_synced = 0
    if social_list:
        db.kv_set(conn, CR_SOCIAL_ACCOUNTS_KEY, json.dumps(social_list, default=str))
        db.kv_set(conn, CR_SOCIAL_ACCOUNTS_AT_KEY, iso(now_dt))
        accts = list(getattr(cfg, "accounts", None) or [])
        for sa in social_list:
            plat = str(sa.get("platform") or "").strip().lower()
            if plat == "yt":
                plat = "youtube"
            elif plat == "ig":
                plat = "instagram"
            elif plat in ("tt", "tik_tok", "tik-tok"):
                plat = "tiktok"
            raw_handle = (
                sa.get("username")
                or sa.get("handle")
                or sa.get("platformUsername")
                or sa.get("accountName")
                or sa.get("displayName")
                or ""
            )
            handle = str(raw_handle).strip().lstrip("@").lower()
            foll = None
            for fk in ("followers", "followerCount", "subscriberCount", "subscribers"):
                if sa.get(fk) is not None:
                    foll = _int_or_none(sa.get(fk))
                    if foll is not None:
                        break
            if foll is None and isinstance(sa.get("metrics"), dict):
                foll = _int_or_none(sa["metrics"].get("followers") or sa["metrics"].get("subscriberCount"))
            if foll is None:
                continue
            if plat and handle:
                db.kv_set(conn, f"cr_followers:{plat}:{handle}", str(foll))
                followers_synced += 1
                for a in accts:
                    a_handle = str(getattr(a, "handle", "") or "").strip().lstrip("@").lower()
                    if a.platform.lower() == plat and a_handle and a_handle == handle:
                        db.kv_set(conn, f"account_followers:{a.id}", str(foll))

    totals_raw = payload.get("paymentTotals")
    if isinstance(totals_raw, dict):
        totals_data = totals_raw.get("data") if isinstance(totals_raw.get("data"), dict) else totals_raw
        db.kv_set(conn, "cr_payment_totals", json.dumps(totals_data, default=str))

    campaigns_payload = payload.get("campaigns") if isinstance(payload.get("campaigns"), dict) else {}
    intake_map = payload.get("intakeByCampaign") if isinstance(payload.get("intakeByCampaign"), dict) else {}
    watermark_ok = False  # settings.watermark_path does not draw logos on clips
    campaigns_enriched = 0

    for raw_cid, c_bundle in campaigns_payload.items():
        if not isinstance(c_bundle, dict):
            continue
        camp = db.get_campaign(conn, raw_cid) or db.get_campaign(conn, f"cr-{raw_cid}")
        if camp is None:
            continue
        detail = c_bundle.get("detail")
        terms = c_bundle.get("payoutTerms")
        intake = intake_map.get(raw_cid) or intake_map.get(camp.id)
        if not detail and not terms and not intake:
            continue
        enriched = compliance.enrich_campaign_from_cr_api(
            camp,
            detail if isinstance(detail, dict) else None,
            terms,
            intake if isinstance(intake, dict) else None,
            watermark_configured=watermark_ok,
        )
        db.save_campaign(conn, enriched)
        if enriched.brief_text:
            memberrules.store(conn, enriched.id, enriched.brief_text, now_dt)
        campaigns_enriched += 1

    conn.commit()
    quarantine_res = compliance.quarantine_noncompliant_ready_clips(conn, cfg, apply=True)
    db.kv_set(conn, SYNC_LAST_KEY, iso(now_dt))

    return {
        "ok": True,
        "submissions_updated": updated_subs,
        "missing_on_cr_marked": missing_marked,
        "followers_synced": followers_synced,
        "campaigns_enriched": campaigns_enriched,
        "quarantined_ready_clips": quarantine_res["quarantined"],
    }


def sync_contentrewards(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    force: bool = False,
    fetcher: Callable[[Path | None, list[str]], dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Sync live ContentRewards approvals, payouts, account followers, and authenticated campaign rules."""
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    if not force and fetcher is None:
        last_dt = db.kv_time(conn, SYNC_LAST_KEY)
        if last_dt is not None:
            last_aware = last_dt if last_dt.tzinfo else last_dt.replace(tzinfo=timezone.utc)
            if (now_dt - last_aware).total_seconds() < SYNC_MIN_INTERVAL_S:
                return {"ok": True, "skipped": "throttled"}

    targets = _target_cr_campaigns(conn)
    raw_campaign_ids = [raw_id for _, raw_id in targets]

    if fetcher is not None:
        payload = fetcher(resolve_cr_profile_dir(cfg), raw_campaign_ids)
    else:
        profile_dir = resolve_cr_profile_dir(cfg)
        if profile_dir is None:
            return {"ok": False, "skipped": "no_profile"}
        try:
            payload = _fetch_live_cr_payload(profile_dir, raw_campaign_ids)
        except Exception as exc:  # noqa: BLE001
            log_event(cfg, STAGE, "warn", "contentrewards live sync failed", error=repr(exc))
            return {"ok": False, "error": repr(exc)}

    res = apply_cr_payload(conn, cfg, payload, now=now_dt)
    if res.get("ok"):
        log_event(
            cfg,
            STAGE,
            "info",
            "contentrewards sync complete",
            submissions_updated=res.get("submissions_updated", 0),
            missing_on_cr=res.get("missing_on_cr_marked", 0),
            campaigns_enriched=res.get("campaigns_enriched", 0),
            quarantined=res.get("quarantined_ready_clips", 0),
        )
    else:
        log_event(cfg, STAGE, "warn", "contentrewards sync not authenticated", error=res.get("error", ""))
    return res


def _norm_cr_platform(raw: Any) -> str:
    plat = str(raw or "").strip().lower()
    if plat in ("yt", "youtube", "youtube_shorts", "shorts"):
        return "youtube"
    if plat in ("ig", "instagram", "instagram_reels", "reels"):
        return "instagram"
    if plat in ("tt", "tiktok", "tik_tok", "tik-tok"):
        return "tiktok"
    return plat


def _norm_cr_handle(raw: Any) -> str:
    return str(raw or "").strip().lstrip("@").strip().lower()


def linked_checked_at(conn: sqlite3.Connection) -> str | None:
    """Return the ISO timestamp of the last stored Content Rewards social accounts list, or None."""
    raw = db.kv_get(conn, CR_SOCIAL_ACCOUNTS_AT_KEY)
    return str(raw) if raw else None


def account_link_state(
    conn: sqlite3.Connection,
    handle: str,
    platform: str | None = None,
    *,
    account_id: str | None = None,
) -> str:
    """Return Content Rewards link state for an account: linked, reconnect, not_linked, or unknown.

    Content Rewards has no guaranteed linked-account list in the bot: returns unknown honestly
    whenever no social accounts list has been read (unless a live cr_connect_needed refusal flag
    is active for this account_id). Never makes a network call.
    """
    want_h = _norm_cr_handle(handle)
    want_p = _norm_cr_platform(platform) if platform else ""
    raw = db.kv_get(conn, CR_SOCIAL_ACCOUNTS_KEY)
    if raw is not None:
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        if isinstance(parsed, list):
            if not want_h:
                return "not_linked"
            matched_reconnect = False
            for sa in parsed:
                if not isinstance(sa, dict):
                    continue
                plat = _norm_cr_platform(sa.get("platform") or sa.get("provider") or sa.get("type"))
                eh = _norm_cr_handle(
                    sa.get("username")
                    or sa.get("handle")
                    or sa.get("platformUsername")
                    or sa.get("accountName")
                    or sa.get("displayName")
                )
                if not eh or eh != want_h:
                    continue
                if want_p and plat and plat != want_p:
                    continue
                raw_status = sa.get("status")
                st = str(raw_status.get("id") if isinstance(raw_status, dict) else (raw_status or "")).strip().lower()
                if st in _CR_UNLINKED_STATUSES:
                    continue
                if (
                    st in _CR_RECONNECT_STATUSES
                    or sa.get("needsReconnect") is True
                    or sa.get("needs_reconnect") is True
                    or sa.get("expired") is True
                    or sa.get("connected") is False
                    or sa.get("oauth_connected") is False
                ):
                    matched_reconnect = True
                else:
                    return "linked"
            if matched_reconnect:
                return "reconnect"
            return "not_linked"

    if account_id and db.connect_flag(conn, account_id) is not None:
        return "not_linked"
    return "unknown"


def refresh_linked(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    fetcher: Any = None,
    now_iso: str | None = None,
) -> bool:
    """Attempt to read Content Rewards social accounts via read-only profile clone.

    Only updates kv when authenticated and socialAccounts unwraps to a list. On any failure or
    absent list, leaves the last known states and timestamp untouched and returns False.
    """
    profile_dir = resolve_cr_profile_dir(cfg)
    if fetcher is None and profile_dir is None:
        return False
    try:
        payload = fetcher(profile_dir, []) if fetcher is not None else _fetch_live_cr_payload(profile_dir, [])
    except Exception:
        return False
    if not isinstance(payload, dict) or not payload.get("authenticated"):
        return False
    raw_sa = payload.get("socialAccounts")
    if raw_sa is None:
        return False
    social_list: list[dict[str, Any]] | None = None
    if isinstance(raw_sa, list):
        social_list = [x for x in raw_sa if isinstance(x, dict)]
    elif isinstance(raw_sa, dict):
        data = raw_sa.get("data")
        if isinstance(data, list):
            social_list = [x for x in data if isinstance(x, dict)]
        else:
            for k in ("accounts", "items", "socialMediaAccounts"):
                if isinstance(raw_sa.get(k), list):
                    social_list = [x for x in raw_sa[k] if isinstance(x, dict)]
                    break
                if isinstance(data, dict) and isinstance(data.get(k), list):
                    social_list = [x for x in data[k] if isinstance(x, dict)]
                    break
    if social_list is None:
        return False
    ts = now_iso or datetime.now(timezone.utc).isoformat(timespec="seconds")
    db.kv_set(conn, CR_SOCIAL_ACCOUNTS_KEY, json.dumps(social_list, default=str))
    db.kv_set(conn, CR_SOCIAL_ACCOUNTS_AT_KEY, ts)
    conn.commit()
    return True
