"""Clipster API submitter (`submit_clipster` & `submit_clipster_url`).

Authenticates via a read-only temp clone of `connections.profile_dir_for(cfg, "clipster")` (`.clipster.com`
`session_token` cookie / Bearer token) or an injected `client` in tests. Never touches or locks the live profile.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import sqlite3
from typing import Any

import httpx

from .. import campaignreads, clipsterbrief, compliance, db, exactcaption
from ..types import Campaign, Submission
from ._profile_auth import JsonApiAdapter, extract_marketplace_auth, infer_platform_from_url
from .window import expire_if_stale

CLIPSTER_API_BASE = "https://api.clipster.com"
CLIPSTER_DISCOVER_URL = "https://www.clipster.com/discover"
_UUID_RE = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})")


def resolve_clipster_uuid(campaign: Campaign) -> str:
    cid = str(getattr(campaign, "id", "") or "").strip()
    if cid.startswith("clipster-") and len(cid) > len("clipster-"):
        return cid[len("clipster-"):]
    url = str(getattr(campaign, "url", "") or "")
    m = _UUID_RE.search(url)
    if m:
        return m.group(1)
    return cid


def build_clipster_client(cfg: Any, client: Any = None) -> tuple[JsonApiAdapter | None, httpx.Client | None]:
    if client is not None:
        return JsonApiAdapter(client, CLIPSTER_API_BASE), None
    auth = extract_marketplace_auth(
        cfg,
        "clipster",
        host_suffix="clipster.com",
        cookie_names=("session_token", "__Secure-next-auth.session-token", "access_token"),
        probe_url=CLIPSTER_DISCOVER_URL,
    )
    if not auth:
        return None, None
    headers: dict[str, str] = {"Origin": "https://www.clipster.com", "Referer": "https://www.clipster.com/"}
    cookies: dict[str, str] = {}
    token = auth.get("bearer_token") or auth.get("session_token") or auth.get("access_token") or ""
    if auth.get("session_token"):
        cookies["session_token"] = auth["session_token"]
    if token:
        headers["Authorization"] = f"Bearer {token}"
    raw_client = httpx.Client(headers=headers, cookies=cookies, timeout=25.0, follow_redirects=True)
    return JsonApiAdapter(raw_client, CLIPSTER_API_BASE, headers), raw_client


LINKED_KEY = "clipster:linked_handles"  # handles of our accounts that Clipster knows, as last read (JSON list)
LINKED_ACCOUNTS_KEY = "clipster:linked_accounts"  # structured list: [{platform, handle, state}]
LINKED_AT_KEY = "clipster:linked_at"  # ISO UTC timestamp of the last successful Clipster account list read
UNLINKED_NOTIFIED_PREFIX = "clipster:unlinked_notified:"  # kv marker so each unlinked handle notifies once

_RECONNECT_STATUSES = frozenset({
    "expired",
    "disconnected",
    "reconnect",
    "needs_reconnect",
    "token_expired",
    "reauth_required",
})


def _norm_platform(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s in ("ig", "instagram", "instagram_reels", "reels"):
        return "instagram"
    if s in ("yt", "youtube", "youtube_shorts", "shorts"):
        return "youtube"
    if s in ("tt", "tiktok", "tik_tok", "tik-tok"):
        return "tiktok"
    return s


def _norm_handle(raw: Any) -> str:
    return str(raw or "").strip().lstrip("@").strip().lower()


def _now_iso(now_iso: str | None = None) -> str:
    return now_iso or datetime.now(timezone.utc).isoformat(timespec="seconds")


def _entry_needs_reconnect(item: dict[str, Any]) -> bool:
    if (
        item.get("needs_reconnect") is True
        or item.get("expired") is True
        or item.get("token_expired") is True
        or item.get("reconnect_required") is True
        or item.get("oauth_connected") is False
        or item.get("is_connected") is False
        or item.get("connected") is False
    ):
        return True
    raw_status = item.get("status")
    status = str(raw_status.get("id") if isinstance(raw_status, dict) else (raw_status or "")).strip().lower()
    if status in _RECONNECT_STATUSES:
        return True
    if item.get("eligible") is False:
        reason = str(item.get("reason") or item.get("message") or "").lower()
        if "reconnect" in reason or "expired" in reason:
            return True
    return False


def _note_linked(conn: Any, payload: Any, *, now_iso: str | None = None) -> bool:
    """Remember which of our accounts are linked on Clipster (connected or needing a reconnect).

    Returns True iff `payload` carried a valid `accounts` list and kv was updated.
    Malformed payloads leave the last known states and timestamp untouched.
    """
    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
    accounts = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(accounts, list):
        return False

    by_key: dict[tuple[str, str], dict[str, str]] = {}
    names_set: set[str] = set()
    for a in accounts:
        if not isinstance(a, dict):
            continue
        handle = _norm_handle(a.get("username") or a.get("handle") or a.get("name"))
        if not handle:
            continue
        names_set.add(handle)
        plat = _norm_platform(a.get("platform") or a.get("provider") or a.get("type"))
        state = "reconnect" if _entry_needs_reconnect(a) else "linked"
        key = (plat, handle)
        prev = by_key.get(key)
        # Prefer "linked" if duplicate records exist for the same (platform, handle) and one is connected.
        if prev is None or (prev["state"] == "reconnect" and state == "linked"):
            by_key[key] = {"platform": plat, "handle": handle, "state": state}

    records = sorted(by_key.values(), key=lambda r: (r["platform"], r["handle"]))
    names = sorted(names_set)
    db.kv_set(conn, LINKED_ACCOUNTS_KEY, json.dumps(records, sort_keys=True))
    db.kv_set(conn, LINKED_AT_KEY, _now_iso(now_iso))
    if names:
        db.kv_set(conn, LINKED_KEY, json.dumps(names))
        for name in names:
            conn.execute("DELETE FROM kv WHERE key=?", (f"{UNLINKED_NOTIFIED_PREFIX}{name}",))
    conn.commit()
    return True


def linked(conn: Any, handle: str) -> bool:
    """False when Clipster's account list was read and does not hold `handle`: a clip posted there cannot be submitted."""
    try:
        names = json.loads(db.kv_get(conn, LINKED_KEY) or "[]")
    except ValueError:
        return True
    return not names or not handle or handle.strip().lstrip("@").lower() in names


def linked_checked_at(conn: Any) -> str | None:
    """Return the ISO timestamp of the last successful Clipster account list read, or None."""
    raw = db.kv_get(conn, LINKED_AT_KEY)
    return str(raw) if raw else None


def account_link_state(conn: Any, handle: str, platform: str | None = None) -> str:
    """Return Clipster link state for an account: linked, reconnect, not_linked, or unknown.

    Never makes a network call. Returns unknown when Clipster's account list has never been read.
    """
    want_h = _norm_handle(handle)
    want_p = _norm_platform(platform) if platform else ""

    raw_detail = db.kv_get(conn, LINKED_ACCOUNTS_KEY)
    if raw_detail is not None:
        try:
            parsed = json.loads(raw_detail)
        except Exception:
            parsed = None
        if isinstance(parsed, list):
            if not want_h:
                return "not_linked"
            matched_reconnect = False
            for entry in parsed:
                if not isinstance(entry, dict):
                    continue
                eh = _norm_handle(entry.get("handle") or entry.get("username"))
                if eh != want_h:
                    continue
                ep = _norm_platform(entry.get("platform"))
                if want_p and ep and ep != want_p:
                    continue
                st = str(entry.get("state") or "linked").strip().lower()
                if st == "reconnect":
                    matched_reconnect = True
                else:
                    return "linked"
            return "reconnect" if matched_reconnect else "not_linked"

    raw_legacy = db.kv_get(conn, LINKED_KEY)
    if raw_legacy is not None:
        try:
            names = json.loads(raw_legacy)
        except Exception:
            names = None
        if isinstance(names, list):
            if not want_h:
                return "not_linked"
            normed = {_norm_handle(n) for n in names if str(n or "").strip()}
            return "linked" if want_h in normed else "not_linked"

    return "unknown"


def refresh_linked(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    client: Any = None,
    now_iso: str | None = None,
) -> bool:
    """Read Clipster's account-eligibility list once using any known Clipster campaign UUID.

    Returns True iff a fresh list was read and stored. On any error or missing campaign UUID,
    leaves the last known states and timestamp untouched and returns False.
    """
    uuid = ""
    try:
        rows = conn.execute(
            "SELECT * FROM campaigns WHERE LOWER(source)='clipster' ORDER BY CASE status WHEN 'joined' THEN 0 WHEN 'new' THEN 1 ELSE 2 END, score DESC, id ASC"
        ).fetchall()
        camps = [c for c in map(db.load_campaign, rows) if c is not None]
        for camp in sorted(camps, key=lambda c: -len(c.platforms or [])):  # CR7: the widest answer (stable order)
            cand = resolve_clipster_uuid(camp)
            if cand:
                uuid = cand
                break
    except Exception:
        return False
    if not uuid:
        return False

    if client is not None and hasattr(client, "request_json"):
        api, owned_http = client, None
    else:
        api, owned_http = build_clipster_client(cfg, client)
    if api is None:
        return False
    try:
        status, body = api.request_json("GET", f"/campaigns/{uuid}/account-eligibility")
        if status != 200:
            return False
        return _note_linked(conn, body, now_iso=now_iso)
    except Exception:
        return False
    finally:
        if owned_http is not None:
            try:
                owned_http.close()
            except Exception:
                pass


def _is_platform_eligible(payload: Any, platform: str) -> bool:
    """Inspect Clipster `/campaigns/{uuid}/account-eligibility` payload for `platform` OAuth eligibility."""
    if not isinstance(payload, dict):
        return True
    plat = (platform or "").strip().lower()
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload

    # Explicit per-platform map
    by_plat = data.get("platforms") or data.get("platform_eligibility") or data.get("eligibility_by_platform")
    if isinstance(by_plat, dict) and plat:
        for k, v in by_plat.items():
            if plat in str(k).strip().lower():
                if isinstance(v, bool):
                    return v
                if isinstance(v, dict):
                    if v.get("eligible") is False or v.get("is_eligible") is False or v.get("connected") is False:
                        return False
                    if v.get("eligible") is True or v.get("is_eligible") is True or v.get("connected") is True:
                        return True

    # Connected accounts list
    accounts = data.get("accounts") or data.get("eligible_accounts") or data.get("connected_accounts")
    if isinstance(accounts, list) and plat:
        matching = [
            a for a in accounts
            if isinstance(a, dict) and plat in str(a.get("platform") or a.get("type") or "").strip().lower()
        ]
        if not matching:
            if data.get("eligible") is False or data.get("is_eligible") is False or len(accounts) == 0:
                return False
        else:
            return any(
                a.get("eligible", True) is not False
                and a.get("is_eligible", True) is not False
                and a.get("oauth_connected", True) is not False
                for a in matching
            )

    if data.get("eligible") is False or data.get("is_eligible") is False or data.get("has_eligible_account") is False:
        return False
    return True


def _post_field(post: Any, key: str, default: Any = None) -> Any:
    if post is None:
        return default
    if isinstance(post, dict):
        return post.get(key, default)
    try:
        return post[key]
    except Exception:
        return getattr(post, key, default)


def submit_clipster_url(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    post_url: str,
    campaign: Campaign,
    platform: str | None = None,
    post_id: int | str | None = None,
    caption: str | None = None,
    duration_s: float | None = None,
    client: Any = None,
) -> Submission:
    """Submit a published `post_url` to Clipster for `campaign` via eligibility -> pre-check -> async submit."""
    pid_str = str(post_id) if post_id not in (None, "", 0, "0") else ""
    clean_url = str(post_url or "").strip()
    eff_plat = (platform or infer_platform_from_url(clean_url)).strip().lower()

    post = None
    if clipsterbrief.applies(campaign):
        from .. import briefjudge, loop
        from ..post import read_handed_text
        from . import _matching_posts, normalize_post_key

        matched = _matching_posts(conn, clean_url, normalize_post_key(eff_plat, clean_url))
        post = next((r for r in matched if r["clip_id"] and r["platform"] == eff_plat
                     and (not pid_str or str(r["id"]) == pid_str)), None)
        clip = db.get_clip(conn, post["clip_id"]) if post is not None else None
        if why := clipsterbrief.fresh_clip_problem(conn, cfg, campaign, clip, eff_plat, hand_in=True):
            return Submission(id="", post_id=pid_str, campaign_id=campaign.id, status="compliance_failed",
                              marketplace_ref=f"clipster: {why}"[:500])
        rows = briefjudge.guidance(loop.campaign_checklist(conn, campaign), eff_plat)
        rules = loop._extra_rules(conn, campaign)
        campaign = loop.with_rules(conn, campaign, eff_plat)
        handed = read_handed_text(conn, post["idempotency_key"])
        clip_ev = loop._stored_evidence(clip)
        post_proof = db.kv_get(conn, f"clipster_post_review:{post['idempotency_key']}")
        if post_proof:
            clip_ev["clipster_review"] = {eff_plat: post_proof}
        if rows and (not handed or briefjudge.proof_problem(rows, clip_ev, *handed, eff_plat)):
            return Submission(id="", post_id=pid_str, campaign_id=campaign.id, status="compliance_failed",
                              marketplace_ref="clipster: finished-clip proof is missing for the posted caption")
        if handed:
            caption = handed[0]
        else:
            posted_clip = exactcaption.as_posted(conn, clip)
            caption = f"{posted_clip.caption_text} {' '.join(posted_clip.hashtags or [])}".strip()
        duration_s = clip.duration_s
        post_id = post["id"]
        pid_str = str(post_id)
        if why := clipsterbrief.caption_problem(campaign, rules, caption or ""):
            return Submission(id="", post_id=pid_str, campaign_id=campaign.id, status="compliance_failed",
                              marketplace_ref=f"clipster: {why}"[:500])

    violations = compliance.check_post_compliance(
        campaign,
        caption=caption,
        duration_s=duration_s,
        platform=eff_plat or None,
    )
    if violations:
        return Submission(
            id="",
            post_id=pid_str,
            campaign_id=campaign.id,
            status="compliance_failed",
            marketplace_ref=f"clipster: {'; '.join(violations)}"[:500],
        )

    uuid = resolve_clipster_uuid(campaign)
    if not uuid:
        return Submission(
            id="",
            post_id=pid_str,
            campaign_id=campaign.id,
            status="error",
            marketplace_ref="clipster: missing campaign uuid",
        )

    api, owned_http = build_clipster_client(cfg, client)
    if api is None:
        return Submission(
            id="",
            post_id=pid_str,
            campaign_id=campaign.id,
            status="needs_login",
            marketplace_ref="clipster: sign in via autoclip connect clipster",
        )

    try:
        st_elig, elig_body = api.request_json("GET", f"/campaigns/{uuid}/account-eligibility")
        if st_elig in (401, 403):
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="needs_login",
                marketplace_ref="clipster: session expired, sign in via autoclip connect clipster",
            )
        if st_elig == 404:
            db.set_campaign_status(conn, campaign.id, "closed")
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="campaign_closed",
                marketplace_ref="clipster: campaign 404/closed",
            )
        _note_linked(conn, elig_body)
        campaignreads.note_eligibility(conn, campaign.id, elig_body)
        if not _is_platform_eligible(elig_body, eff_plat):
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="needs_oauth_link",
                marketplace_ref="clipster: connect OAuth social account for platform first",
            )

        st_chk, chk_body = api.request_json(
            "POST",
            f"/campaigns/{uuid}/submissions/check",
            json_body={"content_url": clean_url, "submission_method": "link"},
        )
        if st_chk >= 400 or (
            isinstance(chk_body, dict)
            and (chk_body.get("valid") is False or chk_body.get("eligible") is False or chk_body.get("ok") is False)
        ):
            msg = (
                (chk_body.get("message") or chk_body.get("error") or chk_body.get("reason"))
                if isinstance(chk_body, dict)
                else str(chk_body)
            ) or f"HTTP {st_chk}"
            # The first answer only says that SOME account of the platform is connected; this one is about the post's own.
            reconnect = "reconnect" in str(msg).lower()
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="needs_oauth_link" if reconnect else "rejected_precheck",
                marketplace_ref=f"clipster: {msg}"[:500],
            )

        reservation = f"clipster_hand_in:{post_id}" if post is not None else ""
        if reservation:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if db.kv_get(conn, reservation) is not None:
                    return Submission(id="", post_id=pid_str, campaign_id=campaign.id, status="unknown",
                                      marketplace_ref="clipster: a prior hand-in attempt needs reconciliation")
                if why := clipsterbrief.account_limit_problem(
                    conn, campaign, rules, post["account_id"], post_id=post_id, hand_in=True, platform=eff_plat,
                ):
                    return Submission(id="", post_id=pid_str, campaign_id=campaign.id, status="not_ready",
                                      marketplace_ref=f"clipster: {why}")
                db.kv_set(conn, reservation, datetime.now(timezone.utc).isoformat(), commit=False)

        st_sub, sub_body = api.request_json(
            "POST",
            f"/campaigns/{uuid}/submissions-async",
            json_body={
                "campaign_id": uuid,
                "content_list": [{"content_url": clean_url, "submission_method": "link"}],
            },
        )
        if st_sub >= 400:
            if reservation and st_sub < 500:
                with conn:
                    conn.execute("DELETE FROM kv WHERE key=?", (reservation,))
            msg = (
                (sub_body.get("message") or sub_body.get("error"))
                if isinstance(sub_body, dict)
                else str(sub_body)
            ) or f"HTTP {st_sub}"
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="error",
                marketplace_ref=f"clipster: {msg}"[:500],
            )

        ref_id = ""
        if isinstance(sub_body, dict):
            data = sub_body.get("data") if isinstance(sub_body.get("data"), dict) else sub_body
            for k in ("id", "request_id", "submission_request_id", "submission_id", "batch_id"):
                if data.get(k):
                    ref_id = str(data[k])
                    break
            if not ref_id and isinstance(data.get("requests"), list) and data["requests"]:
                first = data["requests"][0]
                if isinstance(first, dict) and first.get("id"):
                    ref_id = str(first["id"])
        marketplace_ref = ref_id or f"clipster:{uuid}:{clean_url}"
        sub = db.insert_submission(
            conn,
            post_id=post_id,
            campaign_id=campaign.id,
            status="submitted",
            marketplace_ref=marketplace_ref,
            cr_status="pending",
            cr_submission_id=ref_id or None,
        )
        if sub.id and not pid_str:
            db.kv_set(
                conn,
                f"submission_meta:{sub.id}",
                json.dumps({"post_url": clean_url, "platform": eff_plat, "marketplace": "clipster"}),
            )
        return sub
    finally:
        if owned_http is not None:
            owned_http.close()


def submit_clipster(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    post: Any,
    campaign: Campaign,
    client: Any = None,
) -> Submission:
    """Submit a `posts` row to Clipster after freshness and post-compliance verification."""
    stale = expire_if_stale(conn, post, campaign.id, source="clipster")
    if stale is not None:
        return stale

    post_id = _post_field(post, "id")
    post_url = str(_post_field(post, "post_url", "") or "").strip()
    platform = str(_post_field(post, "platform", "") or "").strip().lower()
    clip_id = _post_field(post, "clip_id")
    caption: str | None = None
    duration_s: float | None = None
    if clip_id:
        clip = exactcaption.as_posted(conn, db.get_clip(conn, str(clip_id)))
        if clip is not None:
            duration_s = float(clip.duration_s or 0.0) or None
            if clip.caption_text:
                tags_part = " ".join(clip.hashtags or [])
                caption = f"{clip.caption_text}\n{tags_part}".strip() if tags_part else clip.caption_text

    return submit_clipster_url(
        conn,
        cfg,
        post_url=post_url,
        campaign=campaign,
        platform=platform or None,
        post_id=post_id,
        caption=caption,
        duration_s=duration_s,
        client=client,
    )
