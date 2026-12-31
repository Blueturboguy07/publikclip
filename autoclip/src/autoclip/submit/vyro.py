"""Human-paced Vyro submitter (`submit_vyro` & `submit_vyro_url`) and signed-in helpers.

Respects Vyro's anti-scraping rules:
  * 1.2s-2.5s jittered human-pace delay between sequential live calls (skipped when `client` is injected in tests).
  * GET reads (`GET /catalog/campaigns/<slug>`, `GET /social-accounts/me`, `GET /enrollments`,
    `GET /clips/throttle-status/<id>`) run through the in-browser RFC 9449 DPoP client in the persistent
    signed-in Chrome profile (`connections.profile_dir_for(cfg, "vyro")`) or cookie refresh fallback.
  * `ap-workspace` header is taken from any `api.vyro.com` request carrying a non-empty one, else `JSON.parse` of
    `localStorage["vyro-active-workspace"]` using its `id` field, or a plain id string as is; never sends raw JSON.
  * Linked social accounts are read from `GET /social-accounts/me` with `status == "active"` only (`"unlinked"` does not count).
  * Campaign join and clip hand-in use the page's own controls on `app.vyro.com` inside that same signed-in
    browser profile instead of bot-signed POST requests.

Injectable page-driver contract (`page_driver` parameter on `submit_vyro` and `submit_vyro_url`):
  Tests and callers may inject any object implementing the `VyroPageDriver` interface, returning `VyroPageResult`:

    VyroPageResult(outcome: str, message: str = "", clip_ref: str = "")
      Valid `outcome` values:
        - "ok": action confirmed on the page (`clip_ref` holds any clip/submission id shown or returned)
        - "already": campaign already joined or clip already submitted
        - "campaign_locked": campaign is locked, closed, or out of budget
        - "throttled": rate-limited or throttled by Vyro
        - "needs_login": browser profile is signed out or session expired
        - "needs_oauth_link": exact (platform, handle) account is not selectable on the page
        - "rejected_precheck": page refused the URL or account before/at submission
        - "refused": definite page refusal (payout setup required, validation error, HTTP 4xx)
        - "unknown": final press happened, confirmation uncertain (timeout, 5xx, ambiguous page state)

    VyroPageDriver methods:
      1. `join_campaign(*, slug: str, vyro_id: str, campaign_url: str = "") -> VyroPageResult`
         Opens the campaign page (`https://app.vyro.com/campaigns?c=<slug>`), clicks the page's own
         "Join campaign" button, and returns the page outcome. Never sends bot-signed POST requests.
      2. `prepare_clip(*, slug: str, vyro_id: str, post_url: str, platform: str, handle: str,
                       social_account_id: str) -> VyroPageResult`
         Opens the submission form on `app.vyro.com`, selects only the exact matching `(platform, handle)`
         account, enters `post_url`, and confirms the final submit button is ready WITHOUT pressing it.
         Returns `VyroPageResult("ok")` only when ready to submit; any refusal stops before the
         `submissions` `"unknown"` row is written.
      3. `confirm_clip() -> VyroPageResult`
         Presses the final submit control prepared by `prepare_clip` at most once and waits for page
         confirmation or refusal. Called strictly AFTER `submit_vyro_url` commits `status="unknown"`.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import random
import re
import sqlite3
import time
from typing import Any, Callable

import httpx

from .. import compliance, db, exactcaption
from ..config import iso
from ..types import Campaign, Submission
from ._profile_auth import JsonApiAdapter, extract_marketplace_auth, infer_platform_from_url
from .window import expire_if_stale

VYRO_API_BASE = "https://api.vyro.com"
VYRO_APP_URL = "https://app.vyro.com/"
SOCIAL_ACCOUNTS_PATH = "/social-accounts/me"
LINKED_KEY = "vyro:linked_accounts"
RECONNECT_KEY = "vyro:reconnect_accounts"
LINKED_AT_KEY = "vyro:linked_accounts_at"
UNLINKED_NOTIFIED_PREFIX = "vyro:unlinked_notified:"
APPROVAL_WAIT_PREFIX = "vyro:approval_wait:"
ACTIVE_LOGIN_KEY = "vyro:active_login"
APPROVAL_WAIT_HOURS = 48

_RECONNECT_STATUSES = frozenset({
    "expired",
    "disconnected",
    "reconnect",
    "needs_reconnect",
    "token_expired",
    "reauth_required",
})

_HEX24_RE = re.compile(r"^[0-9a-fA-F]{24}$")
_WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_PLAT_ALIAS = {
    "ig": "instagram",
    "reels": "instagram",
    "instagram": "instagram",
    "yt": "youtube",
    "shorts": "youtube",
    "youtube": "youtube",
    "tt": "tiktok",
    "tiktok": "tiktok",
    "twitter": "x",
    "x": "x",
}


def norm_platform(platform: str | None) -> str:
    s = str(platform or "").strip().lower()
    return _PLAT_ALIAS.get(s, s)


def parse_workspace_id(raw: Any) -> str:
    """Extract a plain Vyro workspace ID from a header value or `localStorage['vyro-active-workspace']`.

    Accepts a plain id string as is, or JSON object text / dict containing string `id`.
    Returns "" for anything else so raw JSON or invalid values are never sent in `ap-workspace`.
    """
    if raw is None:
        return ""
    if isinstance(raw, dict):
        val = raw.get("id")
        cand = val.strip() if isinstance(val, str) else ""
        return cand if _WORKSPACE_ID_RE.match(cand) else ""
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if not s:
        return ""
    if s[0] in ("{", "[", '"'):
        try:
            parsed = json.loads(s)
        except Exception:
            return ""
        if isinstance(parsed, dict):
            val = parsed.get("id")
            cand = val.strip() if isinstance(val, str) else ""
            return cand if _WORKSPACE_ID_RE.match(cand) else ""
        if isinstance(parsed, str):
            cand = parsed.strip()
            return cand if _WORKSPACE_ID_RE.match(cand) else ""
        return ""
    return s if _WORKSPACE_ID_RE.match(s) else ""


def _account_status(item: dict[str, Any]) -> str:
    st = item.get("status")
    if isinstance(st, dict):
        return str(st.get("id") or st.get("status") or "").strip().lower()
    return str(st or "").strip().lower()


def _account_handle(item: dict[str, Any]) -> str:
    raw = item.get("handle") or item.get("platformUsername") or item.get("username") or item.get("accountHandle") or ""
    return str(raw).strip().lstrip("@").lower()


def _account_id(item: dict[str, Any]) -> str:
    raw = item.get("id") or item.get("_id") or item.get("socialAccountId") or ""
    return str(raw).strip()


def _raw_social_items(payload: Any) -> list[Any] | None:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            return payload["data"]
        # An empty list under another name may be a changed page, so it proves nothing (LK3).
        for k in ("socialAccounts", "accounts", "items"):
            if isinstance(payload.get(k), list) and payload[k]:
                return payload[k]
    return None


def active_social_accounts(payload: Any) -> list[dict[str, Any]]:
    """Return only social accounts from `/social-accounts/me` whose status is strictly `'active'`."""
    items = _raw_social_items(payload) or []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if _account_status(item) == "active":
            out.append(item)
    return out


def reconnect_social_accounts(payload: Any) -> list[dict[str, Any]]:
    """Return social accounts from `/social-accounts/me` that need a reconnect (expired/disconnected)."""
    items = _raw_social_items(payload) or []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if (
            _account_status(item) in _RECONNECT_STATUSES
            or item.get("needsReconnect") is True
            or item.get("needs_reconnect") is True
            or item.get("expired") is True
        ):
            out.append(item)
    return out


def _norm_records(items: list[dict[str, Any]]) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        plat = norm_platform(item.get("platform") or item.get("provider") or item.get("type"))
        handle = _account_handle(item)
        if not plat or not handle:
            continue
        key = (plat, handle)
        if key in seen:
            continue
        seen.add(key)
        rec = {"platform": plat, "handle": handle}
        aid = _account_id(item)
        if aid:
            rec["id"] = aid
        records.append(rec)
    return records


def note_linked(conn: sqlite3.Connection, payload: Any, *, now_iso: str | None = None) -> list[dict[str, str]]:
    """Record active Vyro-linked accounts from `/social-accounts/me` into kv and clear stale unlinked notices."""
    records = _norm_records(active_social_accounts(payload))
    active_keys = {(r["platform"], r["handle"]) for r in records}
    rec_reconnect = [
        r for r in _norm_records(reconnect_social_accounts(payload))
        if (r["platform"], r["handle"]) not in active_keys
    ]
    db.kv_set(conn, LINKED_KEY, json.dumps(records, sort_keys=True))
    db.kv_set(conn, RECONNECT_KEY, json.dumps(rec_reconnect, sort_keys=True))
    db.kv_set(conn, LINKED_AT_KEY, now_iso or datetime.now(timezone.utc).isoformat(timespec="seconds"))
    for rec in records:
        conn.execute(
            "DELETE FROM kv WHERE key IN (?, ?)",
            (f"{UNLINKED_NOTIFIED_PREFIX}{rec['platform']}:{rec['handle']}", f"{UNLINKED_NOTIFIED_PREFIX}{rec['handle']}"),
        )
    conn.commit()
    return records


def _read_account_records(conn: sqlite3.Connection, key: str) -> list[dict[str, str]]:
    raw = db.kv_get(conn, key)
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[dict[str, str]] = []
    for entry in parsed:
        if isinstance(entry, dict):
            plat = norm_platform(entry.get("platform"))
            handle = str(entry.get("handle") or "").strip().lstrip("@").lower()
            if plat and handle:
                rec = {"platform": plat, "handle": handle}
                if entry.get("id"):
                    rec["id"] = str(entry["id"])
                out.append(rec)
    return out


def linked_accounts(conn: sqlite3.Connection) -> list[dict[str, str]]:
    """Return the last observed active linked Vyro accounts (empty list if never read or invalid)."""
    return _read_account_records(conn, LINKED_KEY)


def reconnect_accounts(conn: sqlite3.Connection) -> list[dict[str, str]]:
    """Return the last observed Vyro accounts that need reconnect (empty list if none)."""
    return _read_account_records(conn, RECONNECT_KEY)


def linked_checked_at(conn: sqlite3.Connection) -> str | None:
    """Return the ISO timestamp of the last successful Vyro account list read, or None."""
    raw = db.kv_get(conn, LINKED_AT_KEY)
    return str(raw) if raw else None


def linked_list_known(conn: sqlite3.Connection) -> bool:
    """True iff Vyro's `/social-accounts/me` list has been read and stored as a valid JSON list."""
    raw = db.kv_get(conn, LINKED_KEY)
    if raw is None:
        return False
    try:
        return isinstance(json.loads(raw), list)
    except Exception:
        return False


def linked(conn: sqlite3.Connection, handle: str, platform: str | None = None) -> bool:
    """True iff `handle` (and optional `platform`) is an observed active account on Vyro."""
    want_h = str(handle or "").strip().lstrip("@").lower()
    if not want_h:
        return False
    want_p = norm_platform(platform) if platform else ""
    for rec in linked_accounts(conn):
        if rec["handle"] != want_h:
            continue
        if want_p and rec["platform"] != want_p:
            continue
        return True
    return False


def account_link_state(conn: sqlite3.Connection, handle: str, platform: str | None = None) -> str:
    """Return Vyro link state for an account: linked, reconnect, not_linked, or unknown.

    Never makes a network call. Returns unknown when Vyro's account list has never been read.
    """
    if not linked_list_known(conn):
        return "unknown"
    want_h = str(handle or "").strip().lstrip("@").lower()
    if not want_h:
        return "not_linked"
    want_p = norm_platform(platform) if platform else ""
    if linked(conn, want_h, want_p or None):
        return "linked"
    for rec in reconnect_accounts(conn):
        if rec["handle"] != want_h:
            continue
        if want_p and rec["platform"] != want_p:
            continue
        return "reconnect"
    return "not_linked"


def refresh_linked(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    client: Any = None,
    now_iso: str | None = None,
) -> bool:
    """Read Vyro's `/social-accounts/me` once and update stored states.

    On any error, non-200 response, or malformed payload, leaves the last known states and
    timestamp untouched and returns False.
    """
    if client is not None and hasattr(client, "request_json"):
        api, owned_ctx = client, None
    else:
        api, owned_ctx, _ = build_vyro_client(cfg, client)
    if api is None:
        return False
    try:
        status, body = api.request_json("GET", SOCIAL_ACCOUNTS_PATH)
        if status != 200:
            return False
        if _raw_social_items(body) is None:
            return False
        note_linked(conn, body, now_iso=now_iso)
        return True
    except Exception:
        return False
    finally:
        if owned_ctx is not None:
            try:
                owned_ctx.close()
            except Exception:
                pass


def _vyro_inputs(campaign: Campaign) -> dict[str, Any]:
    sf = campaign.score_factors if isinstance(campaign.score_factors, dict) else {}
    inp = sf.get("inputs") if isinstance(sf.get("inputs"), dict) else {}
    return inp


def _campaign_for_platform(campaign: Campaign, platform: str) -> Campaign:
    """Attach per-platform required mentions when `platform_mentions` is present."""
    plat = norm_platform(platform)
    if not plat:
        return campaign
    sf = campaign.score_factors if isinstance(campaign.score_factors, dict) else {}
    inp = _vyro_inputs(campaign)
    pm = sf.get("platform_mentions") or inp.get("platform_mentions")
    if not isinstance(pm, dict):
        return campaign
    extra = pm.get(plat)
    if not isinstance(extra, list) or not extra:
        return campaign
    have = {str(m).strip().lower() for m in (campaign.required_mentions or []) if str(m).strip()}
    merged = list(campaign.required_mentions or [])
    for m in extra:
        s = str(m).strip()
        if not s:
            continue
        nm = s if s.startswith("@") else f"@{s}"
        if nm.lower() not in have:
            merged.append(nm)
            have.add(nm.lower())
    return replace(campaign, required_mentions=merged)



_NOTICE_QUOTE_MAP = str.maketrans({
    "\u2018": "'",
    "\u2019": "'",
    "\u02bc": "'",
    "\u2032": "'",
    "`": "'",
    "\u201c": '"',
    "\u201d": '"',
})
_APPROVAL_WAIT_BODY_RE = re.compile(
    r"wait\s+for\s+(?:one\s+of\s+)?your\s+posts?\s+to\s+be\s+approved\s+before\s+you\s+can\s+submit\s+another"
)


def _norm_notice_text(text: Any) -> str:
    s = str(text or "").translate(_NOTICE_QUOTE_MAP)
    return re.sub(r"\s+", " ", s).strip().lower()


def _quote_notice_text(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:360]


def is_approval_wait_notice(text: Any) -> bool:
    """VW1: True when page text shows Vyro's first-approval wait dialog."""
    norm = _norm_notice_text(text)
    if not norm:
        return False
    return "wait before posting again" in norm or bool(_APPROVAL_WAIT_BODY_RE.search(norm))


def _norm_login(login: str | None) -> str:
    s = str(login or "").strip()
    return s or "default"


def _client_login(client: Any) -> str:
    for obj in (client, getattr(client, "_client", None)):
        if obj is None:
            continue
        for attr in ("login", "_login"):
            raw = getattr(obj, attr, None)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        for attr in ("_workspace", "workspace"):
            raw = getattr(obj, attr, None)
            ws = parse_workspace_id(raw)
            if ws:
                return ws
    return ""


def active_login(
    conn: sqlite3.Connection,
    *,
    client: Any = None,
    login: str | None = None,
    remember: bool = False,
) -> str:
    """Resolve the active Vyro login id (explicit login > client login/workspace > stored > 'default')."""
    if login is not None and str(login).strip():
        return str(login).strip()
    from_client = _client_login(client)
    if from_client:
        if remember:
            db.kv_set(conn, ACTIVE_LOGIN_KEY, from_client)
        return from_client
    stored = (db.kv_get(conn, ACTIVE_LOGIN_KEY) or "").strip()
    return stored or "default"


def approval_wait_key(campaign_id: str, login: str | None = None) -> str:
    return f"{APPROVAL_WAIT_PREFIX}{_norm_login(login)}:{str(campaign_id or '').strip()}"


def note_approval_wait(
    conn: sqlite3.Connection,
    campaign_id: str,
    now: datetime | None = None,
    *,
    client: Any = None,
    login: str | None = None,
    commit: bool = True,
) -> str:
    """VW1: remember that `(login, campaign_id)` saw Vyro's approval-wait notice at `now`."""
    cid = str(campaign_id or "").strip()
    if not cid:
        return ""
    eff_now = now or datetime.now(timezone.utc)
    if eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)
    eff_login = active_login(conn, client=client, login=login, remember=login is None)
    key = approval_wait_key(cid, eff_login)
    db.kv_set(conn, key, iso(eff_now), commit=commit)
    return key


def clear_approval_wait(
    conn: sqlite3.Connection,
    campaign_id: str,
    *,
    client: Any = None,
    login: str | None = None,
    commit: bool = True,
) -> bool:
    """VW1: clear the stored approval-wait notice for `(login, campaign_id)`."""
    cid = str(campaign_id or "").strip()
    if not cid:
        return False
    eff_login = active_login(conn, client=client, login=login, remember=login is None)
    key = approval_wait_key(cid, eff_login)
    cur = conn.execute("DELETE FROM kv WHERE key=?", (key,))
    if commit:
        conn.commit()
    return bool(cur.rowcount)


def approval_wait_active(
    conn: sqlite3.Connection,
    campaign_id: str,
    now: datetime | None = None,
    *,
    client: Any = None,
    login: str | None = None,
) -> bool:
    """VW1: True while `(login, campaign_id)` saw the approval-wait notice less than 48 h before `now`."""
    cid = str(campaign_id or "").strip()
    if not cid:
        return False
    eff_login = active_login(conn, client=client, login=login, remember=False)
    seen = db.kv_time(conn, approval_wait_key(cid, eff_login))
    if seen is None:
        return False
    eff_now = now or datetime.now(timezone.utc)
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    if eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)
    return (eff_now - seen) < timedelta(hours=APPROVAL_WAIT_HOURS)


def handin_refused(conn: sqlite3.Connection) -> str | None:
    """The refusal of the newest Vyro hand-in that has an answer, when Vyro turned the request itself down (VY13).

    A clip has to be handed in within minutes of its post, so nothing more is posted for Vyro until a hand-in works."""
    rows = conn.execute(
        """SELECT p.id, s.status, s.marketplace_ref FROM posts p
           JOIN clips c ON c.id = p.clip_id JOIN campaigns k ON k.id = c.campaign_id
           LEFT JOIN submissions s ON s.post_id = p.id
           WHERE LOWER(TRIM(k.source)) = 'vyro' AND p.status = 'published' ORDER BY p.id DESC LIMIT 20"""
    ).fetchall()
    for row in rows:
        text = str(row["marketplace_ref"] or "") if row["status"] else str(db.kv_get(conn, f"err:submit:{row['id']}") or "")
        if not row["status"] and not text:
            continue  # not handed in yet: the post before it has the last answer
        if row["status"] in (None, "expired") and "HTTP 401" in text:
            return "Vyro refused the last hand-in"
        return None
    return None


def campaign_block_reason(conn: sqlite3.Connection, campaign: Campaign, cfg: Any = None) -> str | None:
    """Return a plain refusal reason when a Vyro campaign cannot be worked, else None."""
    if str(getattr(campaign, "source", "") or "").strip().lower() != "vyro":
        return None
    sf = campaign.score_factors if isinstance(campaign.score_factors, dict) else {}
    inp = _vyro_inputs(campaign)

    if inp.get("is_locked") or str(inp.get("status") or "").strip().lower() == "locked":
        return "vyro: campaign locked"
    if getattr(campaign, "requires_application", False):
        return "vyro: application required"

    accepted = {norm_platform(p) for p in (campaign.platforms or []) if str(p).strip()}
    if not accepted:
        return "vyro: no open platform reserve"

    restrictions = sf.get("vyro_restrictions")
    if not isinstance(restrictions, list):
        restrictions = inp.get("restrictions") if isinstance(inp.get("restrictions"), list) else []
    for r in restrictions:
        if not isinstance(r, dict):
            continue
        reason = str(r.get("reason") or "").strip().lower()
        if reason in ("", "platform"):
            continue
        if reason == "followers" and r.get("minFollowers"):
            return f"vyro restriction: minimum {int(r['minFollowers'])} followers required"
        return f"vyro restriction: {reason}"

    if inp.get("require_fresh_profile"):
        return "vyro: dedicated fresh profile required"
    if inp.get("logo_urls"):
        return "vyro: campaign logo overlay required"
    if inp.get("audio_links"):
        return "vyro: required audio track"

    # Check disclosure modes: if every accepted platform requires paid_partnership without a supported switch.
    modes = sf.get("disclosure_modes") or inp.get("disclosure_modes")
    if isinstance(modes, dict) and modes:
        supported_plats = [
            p for p in accepted
            if str(modes.get(p) or "").strip().lower() != "paid_partnership" or p == "youtube"
        ]
        if not supported_plats:
            return "vyro: paid partnership disclosure switch required on all accepted platforms"

    if not (campaign.source_footage_urls or []):
        if not inp.get("signed_in"):
            return "vyro: signed-in brief and footage not read yet"
        return "vyro: no readable footage"

    if cfg is not None:
        own = [a for a in cfg.active_accounts() if norm_platform(getattr(a, "platform", "")) in accepted]
        if not own:
            return "vyro: no active account on an accepted open platform"
        states = [(a, account_link_state(conn, a.handle, a.platform)) for a in own]
        if any(st == "linked" for _, st in states):
            return None
        if all(st == "unknown" for _, st in states):
            return "vyro: linked accounts not checked yet"
        unlinked = [a for a, st in states if st in ("reconnect", "not_linked")]
        first = unlinked[0] if unlinked else own[0]
        handle = str(getattr(first, "handle", "") or "").strip()
        return f"link {handle} on Vyro" if handle else "link account on Vyro"

    if not linked_list_known(conn):
        return "vyro: linked accounts not checked yet"
    la = linked_accounts(conn)
    if any(norm_platform(a.get("platform")) in accepted and a.get("handle") for a in la):
        return None
    return "link account on Vyro"


def _human_pause(sleep_fn: Callable[[float], None] | None) -> None:
    if sleep_fn is not None:
        sleep_fn(round(random.uniform(1.2, 2.5), 3))


_JS_VYRO_DPOP_FETCH = r"""
async ({method, url, body, bearer, lastNonce, workspace}) => {
  const b64u = (buf) => {
    const bytes = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
    let bin = '';
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  };
  const parseWs = (raw) => {
    if (raw === null || raw === undefined) return '';
    if (typeof raw === 'object') {
      const id = typeof raw.id === 'string' ? raw.id.trim() : '';
      return /^[A-Za-z0-9_-]{1,64}$/.test(id) ? id : '';
    }
    if (typeof raw !== 'string') return '';
    let s = raw.trim();
    if (!s) return '';
    if (s[0] === '{' || s[0] === '[' || s[0] === '"') {
      try {
        const parsed = JSON.parse(s);
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          s = typeof parsed.id === 'string' ? parsed.id.trim() : '';
        } else if (typeof parsed === 'string') {
          s = parsed.trim();
        } else {
          return '';
        }
      } catch (e) {
        return '';
      }
    }
    return /^[A-Za-z0-9_-]{1,64}$/.test(s) ? s : '';
  };
  const enc = new TextEncoder();
  const db = await new Promise((res, rej) => {
    const r = indexedDB.open('vyro-sdk-dpop');
    r.onsuccess = () => res(r.result);
    r.onerror = () => rej(r.error);
  });
  const kp = await new Promise((res, rej) => {
    const tx = db.transaction('keys', 'readonly');
    const q = tx.objectStore('keys').get('vyro-default');
    q.onsuccess = () => res(q.result);
    q.onerror = () => rej(q.error);
  });
  db.close();
  if (!kp || !kp.privateKey || !kp.publicJwk) {
    return {status: 401, body: {message: 'missing_dpop_key'}, nonce: lastNonce || ''};
  }
  const jwk = {
    crv: kp.publicJwk.crv,
    kty: kp.publicJwk.kty,
    x: kp.publicJwk.x,
    y: kp.publicJwk.y,
  };
  const parsed = new URL(url);
  const htu = parsed.origin + parsed.pathname;
  const ath = b64u(await crypto.subtle.digest('SHA-256', enc.encode(bearer)));
  const ws = parseWs(workspace) || parseWs(window.localStorage.getItem('vyro-active-workspace') || '');

  const makeProof = async (nonce) => {
    const hdr = b64u(enc.encode(JSON.stringify({typ: 'dpop+jwt', alg: 'ES256', jwk})));
    const pldObj = {jti: crypto.randomUUID(), htm: method.toUpperCase(), htu, iat: Math.floor(Date.now() / 1000), ath};
    if (nonce) pldObj.nonce = nonce;
    const pld = b64u(enc.encode(JSON.stringify(pldObj)));
    const sig = await crypto.subtle.sign({name: 'ECDSA', hash: 'SHA-256'}, kp.privateKey, enc.encode(hdr + '.' + pld));
    return hdr + '.' + pld + '.' + b64u(sig);
  };

  const doFetch = async (nonce) => {
    const headers = {
      'Accept': 'application/json',
      'Authorization': 'Bearer ' + bearer,
      'DPoP': await makeProof(nonce),
      'x-realm': 'vyro-app',
    };
    if (ws) headers['ap-workspace'] = ws;
    const init = {method: method.toUpperCase(), headers, credentials: 'include'};
    if (body !== null && body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    return await fetch(url, init);
  };

  let resp = await doFetch(lastNonce || '');
  let nextNonce = resp.headers.get('dpop-nonce') || lastNonce || '';
  if (resp.status === 401 && resp.headers.get('dpop-nonce') && resp.headers.get('dpop-nonce') !== lastNonce) {
    nextNonce = resp.headers.get('dpop-nonce');
    resp = await doFetch(nextNonce);
    nextNonce = resp.headers.get('dpop-nonce') || nextNonce;
  }
  let data = {};
  try { data = await resp.json(); } catch (e) { data = {}; }
  return {status: resp.status, body: data, nonce: nextNonce};
}
"""


REVIEW_WAIT_S = 90  # Vyro's own checks after "Continue"; its brand safety review says "less than a minute" (VH8)


class _VyroDpopBrowserAdapter:
    """In-browser RFC 9449 DPoP client using Vyro's non-exportable WebCrypto IndexedDB key."""

    def __init__(self, cm: Any, page: Any, bearer: str, nonce: str = "", workspace: str = "", tmp_root: Any = None) -> None:
        self._cm = cm
        self._page = page
        self._bearer = bearer
        self._nonce = nonce
        self._workspace = parse_workspace_id(workspace)
        self._tmp_root = tmp_root
        self._closed = False

    @property
    def page(self) -> Any:
        return self._page

    @classmethod
    def open(cls, cfg: Any) -> "_VyroDpopBrowserAdapter | None":
        import base64
        from .. import connections
        from ..post.browser import LockBusy, ProfileBusy, open_profile

        pdir = connections.profile_dir_for(cfg, "vyro")
        if not pdir.is_dir() or not (pdir / "Default").is_dir():
            return None

        cm = None
        try:
            try:
                cm = open_profile(pdir, headless=True, cfg=cfg)
                _ctx, page = cm.__enter__()
            except (ProfileBusy, LockBusy):
                return None

            state = {"bearer": "", "nonce": "", "ws": ""}

            def _on_req(req: Any) -> None:
                try:
                    if "api.vyro.com" not in req.url:
                        return
                    auth_hdr = req.headers.get("authorization") or ""
                    if auth_hdr.lower().startswith("bearer "):
                        if not state["bearer"]:
                            state["bearer"] = auth_hdr[7:].strip()
                        dpop = req.headers.get("dpop") or ""
                        parts = dpop.split(".")
                        if len(parts) == 3:
                            pld = json.loads(base64.urlsafe_b64decode(parts[1] + "==="))
                            nonce = str(pld.get("nonce") or "")
                            if nonce:
                                state["nonce"] = nonce
                    ws_hdr = parse_workspace_id(req.headers.get("ap-workspace") or "")
                    if ws_hdr and not state["ws"]:
                        state["ws"] = ws_hdr
                except Exception:
                    pass

            page.on("request", _on_req)
            page.goto(VYRO_APP_URL, wait_until="domcontentloaded", timeout=25_000)
            bearer_ticks = 0
            for _ in range(24):
                if state["bearer"] and state["ws"]:
                    break
                if state["bearer"]:
                    bearer_ticks += 1
                    if bearer_ticks >= 8:
                        break
                page.wait_for_timeout(250)

            if not state["bearer"]:
                cm.__exit__(None, None, None)
                return None

            if not state["ws"]:
                try:
                    raw_ws = page.evaluate("() => window.localStorage.getItem('vyro-active-workspace') || ''")
                    state["ws"] = parse_workspace_id(raw_ws)
                except Exception:
                    state["ws"] = ""

            return cls(cm, page, state["bearer"], state["nonce"], state["ws"])
        except Exception:
            if cm is not None:
                try:
                    cm.__exit__(None, None, None)
                except Exception:
                    pass
            return None

    def request_json(self, method: str, path: str, *, json_body: Any = None) -> tuple[int, Any]:
        url = path if path.startswith("http") else f"{VYRO_API_BASE}{path if path.startswith('/') else '/' + path}"
        res = self._page.evaluate(
            _JS_VYRO_DPOP_FETCH,
            {
                "method": method,
                "url": url,
                "body": json_body,
                "bearer": self._bearer,
                "lastNonce": self._nonce,
                "workspace": self._workspace,
            },
        )
        if isinstance(res, dict):
            if res.get("nonce"):
                self._nonce = str(res["nonce"])
            return int(res.get("status") or 0), res.get("body")
        return 0, {}

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._cm.__exit__(None, None, None)
        except Exception:
            pass


def build_vyro_client(
    cfg: Any,
    client: Any = None,
    *,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[Any, Any, Callable[[float], None] | None]:
    """Return `(api, owned_resource, pace_fn)` or `(None, None, None)` when unauthenticated."""
    if client is not None:
        return JsonApiAdapter(client, VYRO_API_BASE), None, sleep_fn

    pace = sleep_fn if sleep_fn is not None else time.sleep
    dpop_client = _VyroDpopBrowserAdapter.open(cfg)
    if dpop_client is not None:
        return dpop_client, dpop_client, pace

    auth = extract_marketplace_auth(cfg, "vyro", host_suffix="vyro.com", cookie_names=("vyro_sid", "sid", "session"),
                                    probe_url=VYRO_APP_URL)
    if not auth:
        return None, None, None
    bearer = auth.get("bearer_token") or ""
    cookies = {k: v for k, v in auth.items() if k != "bearer_token"}

    headers: dict[str, str] = {"Accept": "application/json", "Origin": "https://app.vyro.com", "Referer": "https://app.vyro.com/"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    http = httpx.Client(base_url=VYRO_API_BASE, cookies=cookies, headers=headers, timeout=25.0, follow_redirects=True)

    if bearer:
        return JsonApiAdapter(http, VYRO_API_BASE), http, pace

    try:
        r = http.post("/auth/refresh", json={})
        if r.status_code >= 400:
            r = http.post("/auth/refresh")
        data = r.json() if r.content else {}
        tok = (
            data.get("accessToken")
            or data.get("access_token")
            or data.get("token")
            or (data.get("data") or {}).get("accessToken")
            if isinstance(data, dict)
            else None
        )
        if r.status_code < 400 and tok:
            http.headers["Authorization"] = f"Bearer {tok}"
            return JsonApiAdapter(http, VYRO_API_BASE), http, pace
        http.close()
        return None, None, None
    except Exception:
        http.close()
        return None, None, None


def _resolve_vyro_campaign(
    conn: sqlite3.Connection,
    campaign: Campaign,
    api: Any,
    pace: Callable[[float], None] | None,
) -> tuple[str | None, bool]:
    """Return `(vyro_24hex_id, is_locked_or_depleted)`."""
    sf = campaign.score_factors if isinstance(campaign.score_factors, dict) else {}
    vyro_id = str(sf.get("vyro_id") or "").strip()
    slug = str(sf.get("slug") or "").strip()
    if not slug and campaign.id.startswith("vyro-"):
        slug = campaign.id[len("vyro-"):]
    if not slug and campaign.url:
        m = re.search(r"/campaigns/([^/?#]+)", campaign.url)
        if m:
            slug = m.group(1)

    if vyro_id and _HEX24_RE.match(vyro_id):
        return vyro_id, False

    if slug:
        _human_pause(pace)
        st, body = api.request_json("GET", f"/catalog/campaigns/{slug}")
        if st == 200 and isinstance(body, dict):
            obj = body.get("campaign") or body.get("data") or body
            if isinstance(obj, dict):
                cand = str(obj.get("_id") or obj.get("id") or "").strip()
                bud = obj.get("budget")
                if isinstance(bud, dict):
                    rem = bud.get("remaining")
                    tot = bud.get("value")
                else:
                    rem = obj.get("remainingBudget")
                    tot = obj.get("budget")
                status_val = obj.get("status")
                st_str = str(status_val.get("id") if isinstance(status_val, dict) else (status_val or "")).lower()
                locked = bool(
                    obj.get("isLocked")
                    or obj.get("locked")
                    or st_str in ("locked", "ended", "closed", "completed")
                    or (isinstance(rem, (int, float)) and isinstance(tot, (int, float)) and tot > 0 and rem <= 0)
                )
                if cand:
                    sf_copy = dict(sf)
                    sf_copy["vyro_id"] = cand
                    sf_copy["slug"] = slug
                    campaign.score_factors = sf_copy
                    conn.execute("UPDATE campaigns SET json=? WHERE id=?", (campaign.to_json(), campaign.id))
                    conn.commit()
                    return cand, locked
    if vyro_id and _HEX24_RE.match(vyro_id):
        return vyro_id, False
    return (vyro_id or None), False


def _find_oauth_account(payload: Any, platform: str, handle: str | None = None) -> str | None:
    """Return the active linked social account ID for `platform` (and exact `handle` when given), else None.

    Only accounts with `status == 'active'` count; `'unlinked'` accounts are ignored.
    """
    plat = norm_platform(platform)
    want_handle = str(handle or "").strip().lstrip("@").lower()
    candidates: list[dict[str, Any]] = []
    for item in active_social_accounts(payload):
        p = norm_platform(item.get("platform") or item.get("provider") or item.get("type"))
        if plat and p != plat:
            continue
        candidates.append(item)
    if not candidates:
        return None
    if want_handle:
        for c in candidates:
            if _account_handle(c) == want_handle:
                return _account_id(c) or None
        return None  # another account of ours is linked, not this one: a clip is never handed in under the wrong account
    return _account_id(candidates[0]) or None


def _enrolled(payload: Any, vyro_id: str) -> bool | None:
    """True or False when the answer is a list of enrollments we can read, None when it is any other shape (VY7 e)."""
    items: Any = payload
    for _ in range(2):  # the list itself, or one or two wrappers around it
        if not isinstance(items, dict):
            break
        items = next((items[k] for k in ("enrollments", "data", "items", "campaigns") if isinstance(items.get(k), (list, dict))), None)
    if not isinstance(items, list):
        return None
    readable = True
    for item in items:
        camp = item.get("campaign") if isinstance(item, dict) else None
        camp = camp if isinstance(camp, dict) else {"_id": camp}
        cid = (item.get("campaignId") or item.get("campaign_id") or camp.get("_id") or camp.get("id")
               or item.get("_id") or item.get("id")) if isinstance(item, dict) else None
        if not cid:
            readable = False
        elif str(cid) == vyro_id:
            return True
    return False if readable else None


def _extract_msg(body: Any) -> str:
    if isinstance(body, dict):
        for k in ("message", "error", "detail", "reason"):
            v = body.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
            if isinstance(v, list) and v:
                return "; ".join(str(x) for x in v)
    return str(body or "")[:240]


def _extract_clip_ref(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    nested = body.get("clip") or body.get("data") or body.get("submission") or {}
    if not isinstance(nested, dict):
        nested = {}
    return str(body.get("_id") or body.get("id") or body.get("clipId") or nested.get("_id") or nested.get("id") or "").strip()


def _is_confirmed_submission_body(body: Any) -> bool:
    if _extract_clip_ref(body):
        return True
    if isinstance(body, dict):
        if body.get("ok") is True or body.get("success") is True:
            return True
        st = str(body.get("status") or "").strip().lower()
        if st in ("pending", "submitted", "approved", "created", "accepted"):
            return True
    return False


_SHORTS_RE = re.compile(r"^https?://(?:www\.|m\.)?youtube\.com/shorts/([A-Za-z0-9_-]{11})/?(?:[?#].*)?$", re.I)


def page_link(url: str | None) -> str:
    """The link typed into Vyro's form (VH3). Vyro answers "We couldn't find this post" to a /shorts/ link, and finds
    the same video by its watch address. Every other link is typed as it is."""
    raw = str(url or "").strip()
    m = _SHORTS_RE.match(raw)
    return f"https://www.youtube.com/watch?v={m.group(1)}" if m else raw


def _norm_post_url(url: str | None) -> str:
    return str(url or "").strip().rstrip("/")


def _existing_submission_for_post(
    conn: sqlite3.Connection,
    pid_str: str,
    *,
    campaign_id: str = "",
    post_url: str = "",
) -> Submission | None:
    if pid_str:
        row = conn.execute("SELECT * FROM submissions WHERE post_id=? LIMIT 1", (pid_str,)).fetchone()
        if row is not None:
            return Submission(
                id=str(row["id"] or ""),
                post_id=str(row["post_id"] or ""),
                campaign_id=str(row["campaign_id"] or ""),
                status=str(row["status"] or "submitted"),
                marketplace_ref=row["marketplace_ref"],
            )
    norm_u = _norm_post_url(post_url)
    if campaign_id and norm_u:
        row = conn.execute(
            """SELECT s.* FROM submissions s
               JOIN posts p ON p.id = s.post_id
               WHERE s.campaign_id=? AND RTRIM(p.post_url, '/')=?
                 AND s.status IN ('submitted', 'approved', 'paid', 'unknown')
               LIMIT 1""",
            (campaign_id, norm_u),
        ).fetchone()
        if row is not None:
            return Submission(
                id=str(row["id"] or ""),
                post_id=str(row["post_id"] or ""),
                campaign_id=str(row["campaign_id"] or ""),
                status=str(row["status"] or "submitted"),
                marketplace_ref=row["marketplace_ref"],
            )
        if not pid_str:
            kv_raw = db.kv_get(conn, f"vyro_submitted:{campaign_id}:{norm_u}")
            if kv_raw:
                try:
                    rec = json.loads(kv_raw)
                    if isinstance(rec, dict) and rec.get("status") in ("submitted", "unknown"):
                        return Submission(
                            id=str(rec.get("id") or ""),
                            post_id="",
                            campaign_id=campaign_id,
                            status=str(rec["status"]),
                            marketplace_ref=str(rec.get("marketplace_ref") or "vyro:submitted"),
                        )
                except ValueError:
                    pass
    return None


def _campaign_slug(campaign: Campaign) -> str:
    sf = campaign.score_factors if isinstance(campaign.score_factors, dict) else {}
    slug = str(sf.get("slug") or "").strip()
    if not slug and campaign.id.startswith("vyro-"):
        slug = campaign.id[len("vyro-"):]
    if not slug and campaign.url:
        m = re.search(r"[?&]c=([^&#]+)", campaign.url)
        if m:
            slug = m.group(1).strip()
    if not slug and campaign.url:
        m = re.search(r"/campaigns/([^/?#]+)", campaign.url)
        if m:
            slug = m.group(1).strip()
    return slug


_DEFINITE_PAGE_REFUSALS = frozenset({
    "refused",
    "rejected_precheck",
    "campaign_locked",
    "throttled",
    "needs_login",
    "needs_oauth_link",
})


@dataclass(frozen=True)
class VyroPageResult:
    """Structured outcome of a single `VyroPageDriver` step."""

    outcome: str
    message: str = ""
    clip_ref: str = ""


class VyroPageDriver:
    """Drives Vyro's own page controls inside the signed-in browser profile for Join and clip hand-in.

    Never builds or signs Vyro POST requests: clicks the page's own controls and passively inspects
    on-screen text and responses triggered by the page itself.
    """

    def __init__(self, page: Any, *, cm: Any = None) -> None:
        self._page = page
        self._cm = cm
        self._pending_submit: Any = None
        self._form_filled = False  # this page still shows the link of an earlier hand-in
        self._closed = False

    @classmethod
    def open_from_cfg(cls, cfg: Any) -> "VyroPageDriver | None":
        from .. import connections
        from ..post.browser import LockBusy, ProfileBusy, open_profile

        pdir = connections.profile_dir_for(cfg, "vyro")
        if not pdir.is_dir() or not (pdir / "Default").is_dir():
            return None
        cm = None
        try:
            cm = open_profile(pdir, headless=True, cfg=cfg)
            _ctx, page = cm.__enter__()
            return cls(page, cm=cm)
        except (ProfileBusy, LockBusy):
            return None
        except Exception:
            if cm is not None:
                try:
                    cm.__exit__(None, None, None)
                except Exception:
                    pass
            return None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._pending_submit = None
        if self._cm is not None:
            try:
                self._cm.__exit__(None, None, None)
            except Exception:
                pass

    @staticmethod
    def _campaign_app_url(slug: str, campaign_url: str = "") -> str:
        if slug:
            return f"https://app.vyro.com/campaigns?c={slug}"
        if campaign_url and "app.vyro.com" in campaign_url:
            return campaign_url
        return "https://app.vyro.com/campaigns"

    def _body_text(self) -> str:
        try:
            return str(self._page.evaluate("() => document.body ? document.body.innerText : ''") or "")
        except Exception:
            return ""

    def _dialog_and_alert_text(self) -> str:
        try:
            parts = self._page.evaluate(
                """() => Array.from(document.querySelectorAll(
                    '[role="dialog"], [role="alert"], [role="status"], [data-sonner-toast], [data-state="open"]'
                )).map(el => (el.innerText || '').trim()).filter(Boolean)"""
            )
            if isinstance(parts, list):
                return "\n".join(str(p) for p in parts if p)
        except Exception:
            pass
        return ""

    def _check_page_blockers(self, text: str = "") -> VyroPageResult | None:
        url = str(getattr(self._page, "url", "") or "").lower()
        body = text or self._body_text()
        low = body.lower()

        if any(tok in url for tok in ("/login", "/sign-in", "/signin", "/auth/login")):
            return VyroPageResult("needs_login", "vyro: session expired, sign in via autoclip connect vyro")
        if ("sign in" in low or "log in" in low or "continue with google" in low) and "campaigns" not in low:
            return VyroPageResult("needs_login", "vyro: session expired, sign in via autoclip connect vyro")

        if "set up payouts to join" in low or "need a payout method before you can join" in low:
            return VyroPageResult(
                "refused",
                "vyro: set up payouts on app.vyro.com before joining campaigns (Whop payout setup required)",
            )
        if "verify you are human" in low or "security check" in low or "captcha" in low:
            return VyroPageResult("refused", "vyro: page requested a security check")
        if is_approval_wait_notice(body):
            self._dismiss_notice_dialog(self._active_dialog())
            return VyroPageResult("campaign_locked", f"vyro: {_quote_notice_text(body)}"[:400])
        if any(tok in low for tok in ("locked for new posts", "campaign locked", "out of budget", "campaign ended", "campaign closed")):
            return VyroPageResult("campaign_locked", "vyro: campaign locked or out of budget")
        if any(tok in low for tok in ("rate limit", "too many requests", "throttled", "wait before submitting")):
            return VyroPageResult("throttled", "vyro: throttled by page")
        return None

    def _attach_api_observer(self, path_substr: str) -> tuple[list[dict[str, Any]], Callable[[Any], None]]:
        events: list[dict[str, Any]] = []

        def _on_resp(resp: Any) -> None:
            try:
                if "api.vyro.com" not in resp.url:
                    return
                if resp.request.method.upper() == "GET":
                    return
                if path_substr and path_substr not in resp.url:
                    return
                body: Any = {}
                try:
                    raw = resp.text()
                    body = json.loads(raw) if raw else {}
                except Exception:
                    body = {}
                events.append({"url": resp.url, "status": int(resp.status), "body": body})
            except Exception:
                pass

        self._page.on("response", _on_resp)
        return events, _on_resp

    def _detach_api_observer(self, handler: Callable[[Any], None]) -> None:
        try:
            self._page.remove_listener("response", handler)
        except Exception:
            pass

    def join_campaign(self, *, slug: str, vyro_id: str, campaign_url: str = "") -> VyroPageResult:
        """Open the campaign page on app.vyro.com and click its Join campaign button."""
        target = self._campaign_app_url(slug, campaign_url)
        self._page.goto(target, wait_until="domcontentloaded", timeout=25_000)
        self._page.wait_for_timeout(3000)

        dialog_text = self._dialog_and_alert_text()
        blocker = self._check_page_blockers(dialog_text or self._body_text())
        if blocker is not None:
            return blocker

        join_btn = self._page.get_by_role("button", name=re.compile(r"^\s*join(\s+campaign)?\s*$", re.I)).first
        if join_btn.count() == 0:
            submit_btn = self._page.get_by_role("button", name=re.compile(r"(submit|add)\s+(post|clip)", re.I)).first
            if submit_btn.count() > 0 or "joined" in dialog_text.lower() or "leave campaign" in dialog_text.lower():
                return VyroPageResult("already", "already enrolled")
            return VyroPageResult("refused", "vyro: Join campaign button not found on campaign page")

        if join_btn.is_disabled():
            return VyroPageResult("campaign_locked", "vyro: Join campaign button is disabled")

        events, handler = self._attach_api_observer("/members/join")
        try:
            join_btn.click(timeout=10_000)
            for _ in range(20):
                self._page.wait_for_timeout(250)
                after_dialog = self._dialog_and_alert_text()
                blocker = self._check_page_blockers(after_dialog)
                if blocker is not None:
                    return blocker
                if events:
                    break
        finally:
            self._detach_api_observer(handler)

        after_dialog = self._dialog_and_alert_text()
        blocker = self._check_page_blockers(after_dialog or self._body_text())
        if blocker is not None:
            return blocker

        if events:
            ev = events[-1]
            st = ev["status"]
            msg = _extract_msg(ev["body"])
            if st == 409 or "already" in msg.lower():
                return VyroPageResult("already", msg or "already enrolled")
            if st in (401, 403):
                return VyroPageResult("needs_login", f"vyro: session expired while joining (HTTP {st}: {msg})"[:400])
            if st == 429:
                return VyroPageResult("throttled", f"vyro: throttled while joining ({msg})"[:400])
            if st >= 400:
                if "locked" in msg.lower():
                    return VyroPageResult("campaign_locked", f"vyro: {msg}"[:400])
                return VyroPageResult("refused", f"vyro: join refused on page (HTTP {st}: {msg})"[:400])
            return VyroPageResult("ok", msg or "joined")

        submit_btn = self._page.get_by_role("button", name=re.compile(r"(submit|add)\s+(post|clip)", re.I)).first
        if submit_btn.count() > 0 or "joined" in after_dialog.lower():
            return VyroPageResult("ok", "joined")
        return VyroPageResult("refused", f"vyro: join did not complete ({after_dialog[:200] or 'no confirmation'})")

    @staticmethod
    def _is_visible(loc: Any) -> bool:
        try:
            if hasattr(loc, "is_visible"):
                return bool(loc.is_visible())
            return loc.count() > 0
        except Exception:
            return False

    @staticmethod
    def _is_disabled(loc: Any) -> bool:
        try:
            if hasattr(loc, "is_disabled") and loc.is_disabled():
                return True
        except Exception:
            pass
        try:
            aria = str(loc.get_attribute("aria-disabled") or "").strip().lower()
            if aria == "true":
                return True
        except Exception:
            pass
        return False

    @classmethod
    def _visible_first(cls, loc: Any) -> Any | None:
        try:
            n = loc.count()
        except Exception:
            return None
        if n == 0:
            return None
        for i in range(n):
            el = loc.nth(i)
            if cls._is_visible(el):
                return el
        return None

    @staticmethod
    def _campaign_match_terms(slug: str, vyro_id: str, campaign_title: str = "") -> list[str]:
        terms: list[str] = []
        for raw in (vyro_id, slug, campaign_title):
            s = str(raw or "").strip().lower()
            if s and s not in terms:
                terms.append(s)
        slug_clean = str(slug or "").strip().lower()
        if slug_clean:
            stem = re.sub(r"-[a-z0-9]{6,12}$", "", slug_clean)
            human = re.sub(r"[-_]+", " ", stem).strip()
            if len(human) >= 4 and human not in terms:
                terms.append(human)
        return terms

    @classmethod
    def _matches_campaign(cls, text: str, slug: str, vyro_id: str, campaign_title: str = "") -> bool:
        """VH2: does this text name c(p)? The id or slug decides. Without them the title must be a whole line of the
        text, so "I Cooked For a Monkey Part Two" is never "I Cooked For a Monkey"."""
        raw = str(text or "")
        low = raw.lower()
        vid, own = str(vyro_id or "").strip(), str(slug or "").strip().lower()
        if (vid and re.search(rf"(?<![A-Za-z0-9]){re.escape(vid)}(?![A-Za-z0-9])", raw)) or (
            own and re.search(rf"(?<![a-z0-9-]){re.escape(own)}(?![a-z0-9-])", low)
        ):
            return True
        linked = re.findall(r"[?&]c=([a-z0-9-]+)", low)
        if linked and own:  # the text links to other campaigns only
            return False

        def plain(part: str) -> str:
            return re.sub(r"[-_\s\u2010-\u2015\u2212]+", " ", part).strip()  # any kind of dash

        lines = {plain(part) for sep in (r"[\n\r]+", r"[\n\r|\u00b7\u2022]+") for part in re.split(sep, low)}  # a title may hold a "|"
        titles = {plain(t) for t in cls._campaign_match_terms(slug, vyro_id, campaign_title)}
        return any(len(t) >= 4 and t in lines for t in titles)

    def _active_dialog(self) -> Any | None:
        dlg = self._page.locator('[role="dialog"]:not([data-slot="popover-content"])')
        return self._visible_first(dlg)

    def _scope_text(self, scope: Any) -> str:
        if scope is not None and scope is not self._page:
            try:
                t = str(scope.inner_text() or "").strip()
                if t:
                    return t
            except Exception:
                pass
        return self._dialog_and_alert_text() or self._body_text()

    def _find_link_input(self, scope: Any) -> Any | None:
        loc = scope.locator(
            'input[name="videoUrl"], input[type="url"], input[name*="url" i], input[name*="link" i], '
            'input[placeholder*="url" i], input[placeholder*="link" i], input[placeholder*="paste" i]'
        )
        return self._visible_first(loc)

    def _find_use_link_btn(self, scope: Any) -> Any | None:
        pat = re.compile(r"use\s+a\s+link\s+instead", re.I)
        for role in ("button", "link"):
            try:
                el = self._visible_first(scope.get_by_role(role, name=pat))
                if el is not None:
                    return el
            except Exception:
                pass
        try:
            el = self._visible_first(scope.locator('button:has-text("Use a link instead"), a:has-text("Use a link instead")'))
            if el is not None:
                return el
        except Exception:
            pass
        return None

    def _find_continue_btn(self, scope: Any) -> Any | None:
        pat = re.compile(r"^\s*continue\s*$", re.I)
        try:
            el = self._visible_first(scope.get_by_role("button", name=pat))
            if el is not None:
                return el
        except Exception:
            pass
        try:
            el = self._visible_first(scope.locator('button:has-text("Continue")'))
            if el is not None and re.fullmatch(r"\s*continue\s*", str(el.inner_text() or ""), re.I):
                return el
        except Exception:
            pass
        return None

    def _find_final_submit_btn(self, scope: Any) -> Any | None:
        try:
            btns = scope.locator("button, input[type='submit']")
            n = btns.count()
        except Exception:
            return None
        preferred: list[tuple[int, Any]] = []
        skip_re = re.compile(r"^\s*(?:continue|back|cancel|close|ok|use\s+a\s+link\s+instead)\s*$", re.I)
        for i in range(n):
            b = btns.nth(i)
            if not self._is_visible(b):
                continue
            try:
                txt = str(b.inner_text() or b.get_attribute("value") or "").strip()
            except Exception:
                txt = ""
            if skip_re.match(txt):
                continue
            low = txt.lower()
            btype = ""
            try:
                btype = str(b.get_attribute("type") or "").strip().lower()
            except Exception:
                pass
            if low in ("submit post", "submit clip", "add post", "add clip"):
                preferred.append((0, b))
            elif "submit post" in low or "submit clip" in low or "add post" in low:
                preferred.append((1, b))
            elif low == "submit" or btype == "submit":
                preferred.append((2, b))
            elif "submit" in low and "not submitted" not in low:
                preferred.append((3, b))
        if not preferred:
            return None
        preferred.sort(key=lambda pair: pair[0])
        return preferred[0][1]

    @staticmethod
    def _is_campaign_picker(loc: Any) -> bool:
        try:
            info = loc.evaluate(
                """(el) => {
                    const attrs = [
                        el.getAttribute('name') || '',
                        el.getAttribute('id') || '',
                        el.getAttribute('aria-label') || '',
                        el.innerText || '',
                    ].join(' ');
                    let lbl = '';
                    const id = el.getAttribute('id');
                    if (id) {
                        const l = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                        if (l) lbl += ' ' + (l.innerText || '');
                    }
                    const prev = el.previousElementSibling;
                    if (prev && prev.tagName === 'LABEL') lbl += ' ' + (prev.innerText || '');
                    const parent = el.parentElement;
                    if (parent) {
                        const pl = parent.querySelector(':scope > label');
                        if (pl) lbl += ' ' + (pl.innerText || '');
                    }
                    return {attrs, lbl};
                }"""
            )
            lbl = str((info or {}).get("lbl") or "").strip().lower()
            attrs = str((info or {}).get("attrs") or "").strip().lower()
            if "social" in lbl or "account" in lbl or "select social account" in attrs:
                return False
            if "campaign" in lbl or re.search(r"\bcampaign\b", attrs):
                return True
        except Exception:
            pass
        return False

    def _ensure_campaign_in_scope(
        self,
        scope: Any,
        *,
        slug: str,
        vyro_id: str,
        campaign_title: str = "",
    ) -> VyroPageResult | None:
        cur_url = str(getattr(self._page, "url", "") or "").lower()
        pinned_by_url = bool(slug and f"c={slug.lower()}" in cur_url)
        if pinned_by_url and not campaign_title:
            return None

        # Native campaign <select>
        try:
            selects = scope.locator("select")
            for i in range(selects.count()):
                sel = selects.nth(i)
                if not self._is_visible(sel) or not self._is_campaign_picker(sel):
                    continue
                opts = sel.locator("option")
                n = opts.count()
                if n == 0:
                    continue
                labels = [str(opts.nth(j).inner_text() or "").strip() for j in range(n)]
                values = [str(opts.nth(j).get_attribute("value") or "") for j in range(n)]
                for lb, val in zip(labels, values):
                    if self._matches_campaign(f"{lb}\n{val}", slug, vyro_id, campaign_title):
                        sel.select_option(value=val) if val else sel.select_option(label=lb)
                        return None
                return VyroPageResult(
                    "refused",
                    f"vyro: campaign {campaign_title or slug or vyro_id} not listed in campaign selector",
                )
        except Exception:
            pass

        # Custom campaign combobox
        try:
            combos = scope.locator('[role="combobox"], button[aria-haspopup="listbox"]')
            for i in range(combos.count()):
                cb = combos.nth(i)
                if not self._is_visible(cb) or not self._is_campaign_picker(cb):
                    continue
                cur_txt = str(cb.inner_text() or "").strip()
                if self._matches_campaign(cur_txt, slug, vyro_id, campaign_title):
                    return None
                if pinned_by_url:
                    return None
                cb.click(timeout=5_000)
                self._page.wait_for_timeout(400)
                opt_loc = self._page.locator(
                    '[role="option"], [role="listbox"] [role="button"], '
                    '[data-radix-popper-content-wrapper] [role="button"], [cmdk-item]'
                )
                matched = False
                for j in range(opt_loc.count()):
                    opt = opt_loc.nth(j)
                    if not self._is_visible(opt):
                        continue
                    otxt = str(opt.inner_text() or "").strip()
                    if self._matches_campaign(otxt, slug, vyro_id, campaign_title):
                        opt.click(timeout=5_000)
                        self._page.wait_for_timeout(400)
                        matched = True
                        break
                if not matched:
                    try:
                        self._page.keyboard.press("Escape")
                    except Exception:
                        pass
                    return VyroPageResult(
                        "refused",
                        f"vyro: campaign {campaign_title or slug or vyro_id} not found in campaign picker",
                    )
                return None
        except Exception:
            pass
        return None

    def _open_form_of(self, slug: str, vyro_id: str) -> Any | None:
        """VH2: the visible part of the page that is marked as `c(p)` and holds its link form."""
        marked = self._page.locator("[data-campaign-id], [data-campaign-slug], [data-slug]")
        for i in range(marked.count()):
            part = marked.nth(i)
            marks = "\n".join(str(part.get_attribute(a) or "") for a in ("data-campaign-id", "data-campaign-slug", "data-slug"))
            if self._is_visible(part) and self._matches_campaign(marks, slug, vyro_id) and (
                self._find_use_link_btn(part) is not None or self._find_link_input(part) is not None
            ):
                return part
        return None

    def _dismiss_notice_dialog(self, dlg: Any) -> None:
        """Close a notice-only dialog via its Ok/Close button if present; press nothing else."""
        if dlg is None:
            return
        try:
            btn = self._visible_first(
                dlg.get_by_role("button", name=re.compile(r"^\s*(ok|close|got\s+it|dismiss)\s*$", re.I))
            )
            if btn is not None and not self._is_disabled(btn):
                btn.click(timeout=3_000)
                self._page.wait_for_timeout(200)
        except Exception:
            pass

    def _check_approval_wait(self, scope: Any = None) -> VyroPageResult | None:
        """VW1: recognise Vyro's 'Wait before posting again' dialog before looking for a link field."""
        dlg = self._active_dialog()
        candidates: list[tuple[str, Any]] = []
        if dlg is not None:
            candidates.append((self._scope_text(dlg), dlg))
        if scope is not None and scope is not dlg and scope is not self._page:
            candidates.append((self._scope_text(scope), None))
        alert_text = self._dialog_and_alert_text()
        if alert_text:
            candidates.append((alert_text, dlg))
        body_text = self._body_text()
        if body_text:
            candidates.append((body_text, dlg))
        for txt, close_dlg in candidates:
            if is_approval_wait_notice(txt):
                self._dismiss_notice_dialog(close_dlg)
                return VyroPageResult("campaign_locked", f"vyro: {_quote_notice_text(txt)}"[:400])
        return None

    def _locate_campaign_form_scope(
        self,
        *,
        slug: str,
        vyro_id: str,
        campaign_title: str = "",
    ) -> tuple[Any, VyroPageResult | None]:
        """Locate the form belonging to `c(p)` (VH1, VH2). Never fills anything if `c(p)` is missing."""
        dlg = self._active_dialog()
        if dlg is not None:
            if notice := self._check_approval_wait(dlg):
                return None, notice
            if self._find_use_link_btn(dlg) is not None or self._find_link_input(dlg) is not None:
                err = self._ensure_campaign_in_scope(dlg, slug=slug, vyro_id=vyro_id, campaign_title=campaign_title)
                return (None, err) if err is not None else (dlg, None)
            # Campaign details drawer/dialog (e.g. /campaigns?c=<slug>) containing a "Submit post" button
            dlg_open = self._visible_first(
                dlg.get_by_role("button", name=re.compile(r"(submit|add)\s+(a\s+)?(post|clip|video|link)", re.I))
            )
            if dlg_open is not None:
                if self._is_disabled(dlg_open):
                    return None, VyroPageResult("campaign_locked", "vyro: the campaign's Submit post button is disabled, so its link form does not open")
                dlg_open.click(timeout=10_000)
                self._page.wait_for_timeout(1200)
                dlg2 = self._active_dialog() or self._page
                if notice := self._check_approval_wait(dlg2):
                    return None, notice
                err = self._ensure_campaign_in_scope(dlg2, slug=slug, vyro_id=vyro_id, campaign_title=campaign_title)
                return (None, err) if err is not None else (dlg2, None)
            err = self._ensure_campaign_in_scope(dlg, slug=slug, vyro_id=vyro_id, campaign_title=campaign_title)
            return (None, err) if err is not None else (dlg, None)

        # 1. Explicit campaign cards (single or multiple)
        explicit_cards = self._page.locator(
            '[data-campaign-slug], [data-campaign-id], [data-testid*="campaign-card" i], .campaign-card'
        )
        n_explicit = 0
        try:
            n_explicit = explicit_cards.count()
        except Exception:
            n_explicit = 0
        if n_explicit > 0:
            for i in range(n_explicit):
                card = explicit_cards.nth(i)
                if not self._is_visible(card):
                    continue
                try:
                    cslug = str(card.get_attribute("data-campaign-slug") or "")
                    cid = str(card.get_attribute("data-campaign-id") or "")
                    ctext = str(card.inner_text() or "")
                    hrefs = card.evaluate("el => Array.from(el.querySelectorAll('a[href]')).map(a => a.getAttribute('href')||'').join(' ')")
                    blob = "\n".join((cslug, cid, hrefs, ctext))
                except Exception:
                    blob = ""
                if self._matches_campaign(blob, slug, vyro_id, campaign_title):
                    if self._find_use_link_btn(card) is not None or self._find_link_input(card) is not None:
                        return card, None
                    open_btn = self._visible_first(
                        card.get_by_role("button", name=re.compile(r"(submit|add)\s+(a\s+)?(post|clip|video|link)", re.I))
                    )
                    if open_btn is not None:
                        if self._is_disabled(open_btn):
                            return None, VyroPageResult("campaign_locked", "vyro: the campaign's Submit post button is disabled, so its link form does not open")
                        open_btn.click(timeout=10_000)
                        self._page.wait_for_timeout(1200)
                        # The form can replace the list, so card number i may now be another campaign or nothing.
                        scope2 = self._active_dialog() or self._open_form_of(slug, vyro_id) or self._page
                        if notice := self._check_approval_wait(scope2):
                            return None, notice
                        err = self._ensure_campaign_in_scope(scope2, slug=slug, vyro_id=vyro_id, campaign_title=campaign_title)
                        return (None, err) if err is not None else (scope2, None)
                    return card, None
            return None, VyroPageResult(
                "refused",
                f"vyro: campaign {campaign_title or slug or vyro_id} not listed among campaigns on page",
            )

        # 2. Multiple Submit/Add post buttons -> page lists several campaigns as cards (e.g. /campaigns/add-clips)
        open_btns = self._page.get_by_role(
            "button",
            name=re.compile(r"(submit|add)\s+(a\s+)?(post|clip|video|link)", re.I),
        )
        vis_btns: list[Any] = []
        try:
            for i in range(open_btns.count()):
                b = open_btns.nth(i)
                if self._is_visible(b):
                    vis_btns.append(b)
        except Exception:
            vis_btns = []

        if len(vis_btns) > 1:
            for b in vis_btns:
                try:
                    card_blob = str(
                        b.evaluate(
                            """(btn) => {
                                let el = btn.parentElement;
                                let best = '';
                                while (el && el !== document.body) {
                                    const subBtns = el.querySelectorAll('button');
                                    let visSubmitCount = 0;
                                    for (const sb of subBtns) {
                                        if (!/(submit|add)\\s+(a\\s+)?(post|clip|video|link)/i.test(sb.innerText || '')) continue;
                                        const r = sb.getBoundingClientRect();
                                        if (r.width > 0 && r.height > 0) visSubmitCount++;
                                    }
                                    if (visSubmitCount > 1) break;
                                    const txt = (el.innerText || '').trim();
                                    const links = Array.from(el.querySelectorAll('a[href]')).map(a => a.getAttribute('href') || '').join(' ');
                                    const attrs = [
                                        el.getAttribute('data-campaign-slug') || '',
                                        el.getAttribute('data-campaign-id') || '',
                                    ].join(' ');
                                    best = attrs + '\\n' + links + '\\n' + txt;
                                    el = el.parentElement;
                                }
                                return best;
                            }"""
                        )
                        or ""
                    )
                except Exception:
                    card_blob = ""
                if self._matches_campaign(card_blob, slug, vyro_id, campaign_title):
                    if self._is_disabled(b):
                        return None, VyroPageResult("campaign_locked", "vyro: the campaign's Submit post button is disabled, so its link form does not open")
                    b.click(timeout=10_000)
                    self._page.wait_for_timeout(1200)
                    dlg2 = self._active_dialog()
                    scope2 = dlg2 or self._page
                    if notice := self._check_approval_wait(scope2):
                        return None, notice
                    err = self._ensure_campaign_in_scope(scope2, slug=slug, vyro_id=vyro_id, campaign_title=campaign_title)
                    return (None, err) if err is not None else (scope2, None)
            return None, VyroPageResult(
                "refused",
                f"vyro: campaign {campaign_title or slug or vyro_id} not found among listed campaigns",
            )

        # 3. Page already shows "Use a link instead" or the link field directly (VH1)
        if self._find_use_link_btn(self._page) is not None or self._find_link_input(self._page) is not None:
            err = self._ensure_campaign_in_scope(self._page, slug=slug, vyro_id=vyro_id, campaign_title=campaign_title)
            return (None, err) if err is not None else (self._page, None)

        # 4. Single opener button on a campaign page (e.g. /campaigns?c=<slug>)
        if len(vis_btns) == 1:
            if self._is_disabled(vis_btns[0]):
                return None, VyroPageResult("campaign_locked", "vyro: the Submit post button is disabled, so its link form does not open")
            vis_btns[0].click(timeout=10_000)
            self._page.wait_for_timeout(1200)
            dlg2 = self._active_dialog()
            scope2 = dlg2 or self._page
            if notice := self._check_approval_wait(scope2):
                return None, notice
            err = self._ensure_campaign_in_scope(scope2, slug=slug, vyro_id=vyro_id, campaign_title=campaign_title)
            return (None, err) if err is not None else (scope2, None)

        return self._page, None

    def _select_exact_handle_on_page(
        self,
        handle: str,
        platform: str,
        *,
        scope: Any = None,
    ) -> VyroPageResult | None:
        """Select the exact matching `@handle` in any account picker on the submission form (VY6/VY7/VH3)."""
        want = str(handle or "").strip().lstrip("@").lower()
        if not want:
            return VyroPageResult("needs_oauth_link", f"vyro: missing handle for {platform}")
        want_plat = norm_platform(platform)
        plat_words = {
            "youtube": ("youtube", "shorts", "yt"),
            "instagram": ("instagram", "reels", "ig"),
            "tiktok": ("tiktok", "tt"),
            "x": ("twitter", "x"),
        }.get(want_plat, (want_plat,) if want_plat else ())
        other_plat_words = tuple(
            w for p, ws in (
                ("youtube", ("youtube",)),
                ("instagram", ("instagram",)),
                ("tiktok", ("tiktok",)),
                ("x", ("twitter",)),
            ) if p != want_plat for w in ws
        )

        root = scope if scope is not None else self._page

        def _matches(text: str, *, strict_platform: bool = True) -> bool:
            low = str(text or "").lower()
            tokens = re.findall(r"@?[a-z0-9._-]+", low)
            if not any(t.lstrip("@") == want for t in tokens):
                return False
            if strict_platform and want_plat:
                has_other = any(re.search(rf"\b{re.escape(w)}\b", low) for w in other_plat_words)
                has_want = any(re.search(rf"\b{re.escape(w)}\b", low) for w in plat_words)
                if has_other and not has_want:
                    return False
            return True

        # 1. Native <select> account dropdown
        selects = root.locator("select")
        for i in range(selects.count()):
            sel = selects.nth(i)
            if not self._is_visible(sel) or self._is_campaign_picker(sel):
                continue
            try:
                opts = sel.locator("option")
                n = opts.count()
                if n == 0:
                    continue
                labels = [str(opts.nth(j).inner_text() or "").strip() for j in range(n)]
                values = [str(opts.nth(j).get_attribute("value") or "") for j in range(n)]
                if any(_matches(lb) for lb in labels):
                    for lb, val in zip(labels, values):
                        if _matches(lb):
                            sel.select_option(value=val) if val else sel.select_option(label=lb)
                            return None
                if any("@" in lb or (want_plat and want_plat in lb.lower()) or "account" in lb.lower() for lb in labels):
                    return VyroPageResult("needs_oauth_link", f"vyro: @{want} not found in account selector on page")
            except Exception:
                continue

        # 2. Custom combobox / dropdown trigger (skipping the Campaign combobox)
        combos = root.locator('[role="combobox"], button[aria-haspopup="listbox"], button[aria-haspopup="dialog"]')
        acct_combo = None
        for i in range(combos.count()):
            cb = combos.nth(i)
            if not self._is_visible(cb) or self._is_campaign_picker(cb):
                continue
            acct_combo = cb
            break
        if acct_combo is not None:
            try:
                cur_txt = str(acct_combo.inner_text() or "").strip()
                if not _matches(cur_txt):
                    acct_combo.click(timeout=5_000)
                    self._page.wait_for_timeout(500)
                    options = self._page.locator(
                        '[role="option"], [role="listbox"] [role="button"], '
                        '[role="listbox"] [role="menuitem"], '
                        '[data-radix-popper-content-wrapper] [role="button"], [cmdk-item]'
                    )
                    matched = False
                    for strict in (True, False):
                        for i in range(options.count()):
                            opt = options.nth(i)
                            if not self._is_visible(opt):
                                continue
                            if _matches(str(opt.inner_text() or ""), strict_platform=strict):
                                opt.click(timeout=5_000)
                                self._page.wait_for_timeout(400)
                                matched = True
                                break
                        if matched:
                            break
                    if not matched:
                        try:
                            self._page.keyboard.press("Escape")
                        except Exception:
                            pass
                        return VyroPageResult("needs_oauth_link", f"vyro: @{want} not selectable on submission page")
                return None
            except Exception as exc:
                return VyroPageResult("refused", f"vyro: could not select @{want} on page ({exc})"[:400])

        # 3. Radio / card account buttons
        radios = root.locator('[role="radio"], [data-account-handle]')
        if radios.count() > 0:
            for i in range(radios.count()):
                r = radios.nth(i)
                if not self._is_visible(r):
                    continue
                try:
                    txt = str(r.inner_text() or "") + " " + str(r.get_attribute("data-account-handle") or "")
                    if _matches(txt):
                        r.click(timeout=5_000)
                        self._page.wait_for_timeout(300)
                        return None
                except Exception:
                    continue
            return VyroPageResult("needs_oauth_link", f"vyro: @{want} not selectable among linked accounts on page")

        return None

    def _tick_rules_checkbox(self, scope: Any) -> None:
        """Tick the rules checkbox if one exists and is not already ticked (VH3). Never unticks a ticked box."""
        # Prefer custom role="checkbox" (e.g. Radix button[role="checkbox"]) when visible
        role_cbs = scope.locator('[role="checkbox"]')
        cb = self._visible_first(role_cbs)
        if cb is not None:
            aria = str(cb.get_attribute("aria-checked") or "").strip().lower()
            state = str(cb.get_attribute("data-state") or "").strip().lower()
            if aria in ("true", "mixed") or state == "checked":
                return
            cb.click(timeout=5_000)
            self._page.wait_for_timeout(300)
            return

        # Fall back to visible native input[type="checkbox"]
        native_cbs = scope.locator('input[type="checkbox"]')
        ncb = self._visible_first(native_cbs)
        if ncb is not None:
            try:
                if ncb.is_checked():
                    return
            except Exception:
                pass
            if hasattr(ncb, "check"):
                ncb.check(timeout=5_000)
            else:
                ncb.click(timeout=5_000)
            self._page.wait_for_timeout(300)

    def prepare_clip(
        self,
        *,
        slug: str,
        vyro_id: str,
        post_url: str,
        platform: str,
        handle: str,
        social_account_id: str,
        campaign_title: str = "",
    ) -> VyroPageResult:
        """Open the right campaign's submission form and ready the final Submit control without pressing it (VH1-VH5)."""
        self._pending_submit = None
        target = self._campaign_app_url(slug)
        cur_url = str(getattr(self._page, "url", "") or "")
        cur_low = cur_url.lower()
        if not cur_url or cur_low == "about:blank":
            if slug:
                self._page.goto(target, wait_until="domcontentloaded", timeout=25_000)
                self._page.wait_for_timeout(3000)
        elif "app.vyro.com" in cur_low and slug and f"c={slug.lower()}" not in cur_low and "/campaigns/add-clips" not in cur_low:
            self._page.goto(target, wait_until="domcontentloaded", timeout=25_000)
            self._page.wait_for_timeout(3000)
        elif self._form_filled and slug:  # the form still shows an earlier link: start on a fresh page
            self._page.goto(target, wait_until="domcontentloaded", timeout=25_000)
            self._page.wait_for_timeout(3000)
        self._form_filled = False

        blocker = self._check_page_blockers(self._dialog_and_alert_text() or self._body_text())
        if blocker is not None:
            return blocker

        # VH1 & VH2: Locate the right campaign's card/form (refuse without filling if listed campaigns exclude c(p))
        scope, scope_err = self._locate_campaign_form_scope(
            slug=slug,
            vyro_id=vyro_id,
            campaign_title=campaign_title,
        )
        if scope_err is not None:
            return scope_err
        if scope is None:
            scope = self._page
        if notice := self._check_approval_wait(scope):
            return notice

        # Fallback to /campaigns/add-clips ONLY on live app.vyro.com when no link/use-link control was reached
        if (
            "app.vyro.com" in str(getattr(self._page, "url", "") or "").lower()
            and "/campaigns/add-clips" not in str(getattr(self._page, "url", "") or "").lower()
            and self._find_use_link_btn(scope) is None
            and self._find_link_input(scope) is None
        ):
            self._page.goto("https://app.vyro.com/campaigns/add-clips", wait_until="domcontentloaded", timeout=25_000)
            self._page.wait_for_timeout(3000)
            blocker = self._check_page_blockers(self._body_text())
            if blocker is not None:
                return blocker
            scope, scope_err = self._locate_campaign_form_scope(
                slug=slug,
                vyro_id=vyro_id,
                campaign_title=campaign_title,
            )
            if scope_err is not None:
                return scope_err
            if scope is None:
                scope = self._page

        # VH1: If "Use a link instead" is visible, press it before looking for the link field
        use_link_btn = self._find_use_link_btn(scope)
        if use_link_btn is not None:
            if self._is_disabled(use_link_btn):
                return VyroPageResult("refused", "vyro: 'Use a link instead' control is disabled")
            use_link_btn.click(timeout=10_000)
            for _ in range(10):
                self._page.wait_for_timeout(200)
                if self._find_link_input(scope) is not None:
                    break

        # VH5 / VW1: Check for approval-wait notice before reporting missing link field
        if notice := self._check_approval_wait(scope):
            return notice
        url_input = self._find_link_input(scope)
        if url_input is None:
            snippet = self._scope_text(scope)[:200]
            return VyroPageResult(
                "refused",
                f"vyro: missing link field on submission page ({snippet or 'link input not found'})"[:400],
            )
        if self._is_disabled(url_input):
            return VyroPageResult("refused", "vyro: link field is disabled on submission page")

        # VH3 step 1: Fill the link of the post, u(p) = page_link(post_url)
        pre_events, handler = self._attach_api_observer("/pre-check")
        try:
            self._form_filled = True
            url_input.fill(page_link(post_url), timeout=10_000)
            self._page.wait_for_timeout(800)
            # On live Vyro SPA, Social account / checkbox mount asynchronously after filling videoUrl
            if (
                "app.vyro.com" in str(getattr(self._page, "url", "") or "").lower()
                and scope.locator('[role="combobox"], select, [role="checkbox"], input[type="checkbox"]').count() == 0
            ):
                for _ in range(8):
                    self._page.wait_for_timeout(250)
                    if scope.locator('[role="combobox"], select, [role="checkbox"], input[type="checkbox"]').count() > 0:
                        break
        finally:
            self._detach_api_observer(handler)

        if pre_events:
            ev = pre_events[-1]
            st = ev["status"]
            body = ev["body"]
            msg = _extract_msg(body)
            if st == 409 or "already" in msg.lower():
                return VyroPageResult("already", msg or "already submitted", clip_ref=_extract_clip_ref(body))
            if st in (401, 403):
                return VyroPageResult("needs_login", f"vyro: session expired on pre-check (HTTP {st})")
            if st == 429:
                return VyroPageResult("throttled", f"vyro: throttled on pre-check ({msg})"[:400])
            if st >= 400 or (isinstance(body, dict) and body.get("allowed") is False):
                return VyroPageResult("rejected_precheck", f"vyro pre-check: {msg or f'HTTP {st}'}"[:400])

        # Re-check Campaign selector if it appeared dynamically after filling URL
        camp_err = self._ensure_campaign_in_scope(scope, slug=slug, vyro_id=vyro_id, campaign_title=campaign_title)
        if camp_err is not None:
            return camp_err

        # VH3 step 2: Choose exact account a(p)
        acct_err = self._select_exact_handle_on_page(handle, platform, scope=scope)
        if acct_err is not None:
            return acct_err

        # VH3 step 3: Tick rules checkbox if one exists and is not ticked (never unticks a ticked box)
        self._tick_rules_checkbox(scope)

        # VH3 step 4: Press "Continue" if it exists
        cont_btn = self._find_continue_btn(scope)
        if cont_btn is not None:
            if self._is_disabled(cont_btn):
                snippet = self._scope_text(scope)[:200]
                return VyroPageResult(
                    "rejected_precheck",
                    f"vyro: Continue button is disabled ({snippet or 'form incomplete'})"[:400],
                )
            cont_events, cont_handler = self._attach_api_observer("/pre-check")
            try:
                cont_btn.click(timeout=10_000)
                # Wait for Step 2 review & async checks ("Checking…", "Submit unlocks when every check is done.")
                for _ in range(REVIEW_WAIT_S * 1000 // 400):
                    self._page.wait_for_timeout(400)
                    cur_scope = self._active_dialog() or scope
                    stext = self._scope_text(cur_scope)
                    slow = stext.lower()
                    if any(tok in slow for tok in ("already submitted", "already been submitted", "duplicate")):
                        return VyroPageResult("already", stext[:300])
                    blocker = self._check_page_blockers(stext)
                    if blocker is not None:
                        return blocker
                    if any(tok in slow for tok in ("no longer accepting", "campaign has closed", "campaign has ended")):
                        return VyroPageResult("campaign_locked", f"vyro: {stext[:300]}")
                    if any(tok in slow for tok in (
                        "post not submitted",
                        "couldn't find this video",
                        "could not find this video",
                        "not eligible",
                        "failed check",
                        "check failed",
                    )):
                        return VyroPageResult("rejected_precheck", f"vyro: Continue failed ({stext[:260]})"[:400])
                    if cont_events:
                        ev = cont_events[-1]
                        st = ev["status"]
                        body = ev["body"]
                        msg = _extract_msg(body)
                        if st == 409 or "already" in msg.lower():
                            return VyroPageResult("already", msg or "already submitted", clip_ref=_extract_clip_ref(body))
                        if st in (401, 403):
                            return VyroPageResult("needs_login", f"vyro: session expired on Continue (HTTP {st})")
                        if st == 429:
                            return VyroPageResult("throttled", f"vyro: throttled on Continue ({msg})"[:400])
                        if st >= 400 or (isinstance(body, dict) and body.get("allowed") is False):
                            return VyroPageResult("rejected_precheck", f"vyro: Continue pre-check failed ({msg or f'HTTP {st}'})"[:400])
                    sb = self._find_final_submit_btn(cur_scope)
                    if sb is not None and not self._is_disabled(sb):
                        scope = cur_scope
                        break
                    still_checking = any(tok in slow for tok in ("checking", "unlocks when", "verifying", "loading",
                                                                 "is reviewing", "waiting for"))
                    if not still_checking:
                        scope = cur_scope
                        break
            finally:
                self._detach_api_observer(cont_handler)

        cur_scope = self._active_dialog() or scope
        cur_text = self._scope_text(cur_scope)
        cur_low = cur_text.lower()
        if any(tok in cur_low for tok in ("already submitted", "already been submitted", "duplicate")):
            return VyroPageResult("already", cur_text[:300])
        blocker = self._check_page_blockers(cur_text)
        if blocker is not None:
            return blocker

        # VH3 step 5, VH4, VH5: Locate final "Submit post" control (0 presses here!)
        submit_btn = self._find_final_submit_btn(cur_scope)
        if submit_btn is None:
            return VyroPageResult(
                "refused",
                f"vyro: final Submit post button missing ({cur_text[:200] or 'not found'})"[:400],
            )
        if self._is_disabled(submit_btn):
            return VyroPageResult(
                "rejected_precheck",
                f"vyro: final Submit post button disabled ({cur_text[:200] or 'checks did not pass'})"[:400],
            )

        self._pending_submit = submit_btn
        return VyroPageResult("ok", "ready to submit")

    def confirm_clip(self) -> VyroPageResult:
        """Press the prepared final Submit button once and read the page's own confirmation or refusal."""
        submit_btn = self._pending_submit
        self._pending_submit = None
        if submit_btn is None:
            return VyroPageResult("refused", "vyro: confirm_clip called without prepared submit button")

        events: list[dict[str, Any]] = []

        def _on_resp(resp: Any) -> None:
            try:
                if "api.vyro.com" not in resp.url:
                    return
                if resp.request.method.upper() != "POST":
                    return
                if "/clips" not in resp.url or "/pre-check" in resp.url:
                    return
                body: Any = {}
                try:
                    raw = resp.text()
                    body = json.loads(raw) if raw else {}
                except Exception:
                    body = {}
                events.append({"url": resp.url, "status": int(resp.status), "body": body})
            except Exception:
                pass

        self._page.on("response", _on_resp)
        try:
            submit_btn.click(timeout=10_000)
            for _ in range(40):
                self._page.wait_for_timeout(300)
                if events:
                    self._page.wait_for_timeout(500)
                    break
                alert_low = self._dialog_and_alert_text().lower()
                if any(tok in alert_low for tok in ("submitted", "clip added", "post added", "already submitted")):
                    break
        finally:
            self._detach_api_observer(_on_resp)

        if events:
            ev = events[-1]
            st = ev["status"]
            body = ev["body"]
            msg = _extract_msg(body)
            clip_ref = _extract_clip_ref(body)
            if st == 0 or st >= 500:
                return VyroPageResult("unknown", f"vyro: unconfirmed response (HTTP {st}: {msg})"[:400])
            if st == 409 or "already" in msg.lower():
                return VyroPageResult("already", msg or "already submitted", clip_ref=clip_ref)
            if st in (401, 403):
                return VyroPageResult("needs_login", f"vyro: session expired on hand-in (HTTP {st}: {msg})"[:400])
            if st == 429:
                return VyroPageResult("throttled", f"vyro: throttled ({msg})"[:400])
            if st >= 400:
                if "locked" in msg.lower() or is_approval_wait_notice(msg):
                    return VyroPageResult("campaign_locked", f"vyro: {msg}"[:400])
                return VyroPageResult("refused", f"vyro: {msg or f'HTTP {st}'}"[:400])
            if _is_confirmed_submission_body(body):
                return VyroPageResult("ok", msg or "submitted", clip_ref=clip_ref)
            after = self._dialog_and_alert_text().lower()
            if any(tok in after for tok in ("submitted", "clip added", "post added", "pending review", "under review")):
                return VyroPageResult("ok", "submitted", clip_ref=clip_ref)
            return VyroPageResult("unknown", f"vyro: unconfirmed 2xx response (HTTP {st})")

        after = self._dialog_and_alert_text()
        after_low = after.lower()
        blocker = self._check_page_blockers(after)
        if blocker is not None:
            return blocker
        if "already submitted" in after_low or "duplicate" in after_low:
            return VyroPageResult("already", after[:300])
        if any(tok in after_low for tok in ("submitted", "clip added", "post added", "pending review", "under review")):
            return VyroPageResult("ok", after[:300])
        return VyroPageResult("unknown", "vyro: submit clicked but confirmation was not observed on page")


def _submission_from_page_refusal(
    conn: sqlite3.Connection,
    campaign: Campaign,
    pid_str: str,
    res: VyroPageResult,
    *,
    default_prefix: str = "vyro",
    client: Any = None,
    now: datetime | None = None,
) -> Submission:
    msg = (res.message or "").strip()
    if res.outcome == "campaign_locked":
        if is_approval_wait_notice(msg):
            note_approval_wait(conn, campaign.id, now=now, client=client)
        else:
            db.set_campaign_status(conn, campaign.id, "closed")
        return Submission(
            id="",
            post_id=pid_str,
            campaign_id=campaign.id,
            status="campaign_locked",
            marketplace_ref=(msg or "vyro: campaign locked or out of budget")[:500],
        )
    if res.outcome == "needs_login":
        return Submission(
            id="",
            post_id=pid_str,
            campaign_id=campaign.id,
            status="needs_login",
            marketplace_ref=(msg or "vyro: session expired, sign in via autoclip connect vyro")[:500],
        )
    if res.outcome == "throttled":
        return Submission(
            id="",
            post_id=pid_str,
            campaign_id=campaign.id,
            status="throttled",
            marketplace_ref=(msg or "vyro: throttled")[:500],
        )
    if res.outcome == "needs_oauth_link":
        return Submission(
            id="",
            post_id=pid_str,
            campaign_id=campaign.id,
            status="needs_oauth_link",
            marketplace_ref=(msg or "vyro: linked account not available on page")[:500],
        )
    if res.outcome == "rejected_precheck":
        return Submission(
            id="",
            post_id=pid_str,
            campaign_id=campaign.id,
            status="rejected_precheck",
            marketplace_ref=(msg if msg.lower().startswith("vyro") else f"vyro pre-check: {msg or 'rejected'}")[:500],
        )
    ref = msg if msg.lower().startswith("vyro") else f"{default_prefix}: {msg or res.outcome}"
    return Submission(
        id="",
        post_id=pid_str,
        campaign_id=campaign.id,
        status="error",
        marketplace_ref=ref[:500],
    )


def submit_vyro_url(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    post_url: str,
    campaign: Campaign,
    platform: str | None = None,
    handle: str | None = None,
    post_id: int | str = "",
    caption: str | None = None,
    duration_s: float | None = None,
    client: Any = None,
    page_driver: Any = None,
    sleep_fn: Callable[[float], None] | None = None,
    now: datetime | None = None,
) -> Submission:
    """Human-paced Vyro submission for a published `post_url`.

    Flow (VY6, VY7, VY13):
      0. Existing submission guard (a post goes in once; unknown is never repeated blindly)
      1. Resolve 24-hex campaign ID (`score_factors["vyro_id"]` or `GET /catalog/campaigns/<slug>`)
      2. `GET /social-accounts/me` -> exact active `(platform, handle)` match (`"unlinked"` ignored)
      3. `GET /enrollments` -> if not enrolled, join via `VyroPageDriver.join_campaign` using the page's own button
      4. `GET /clips/throttle-status/<id>` -> stop if throttled
      5. `VyroPageDriver.prepare_clip` -> select exact handle, fill `post_url`, verify ready without pressing submit
      6. Commit `submissions(status="unknown")` BEFORE `VyroPageDriver.confirm_clip()`, then mark `"submitted"`,
         keep `"unknown"` on uncertain answers, or delete the temporary row only on a definite refusal.
    """
    from autoclip.approval_policy import manual_reason

    pid_str = str(post_id or "")
    if reason := manual_reason(conn, "vyro"):
        return Submission(id="", post_id=pid_str, campaign_id=campaign.id,
                          status="needs_owner", marketplace_ref=reason)
    existing = _existing_submission_for_post(conn, pid_str, campaign_id=campaign.id, post_url=post_url)
    if existing is not None:
        return existing

    eff_plat = norm_platform(platform) or norm_platform(infer_platform_from_url(post_url))
    eff_campaign = _campaign_for_platform(campaign, eff_plat)
    comp_reasons = compliance.check_post_compliance(eff_campaign, platform=eff_plat, caption=caption, duration_s=duration_s)
    if comp_reasons:
        return Submission(
            id="",
            post_id=pid_str,
            campaign_id=campaign.id,
            status="compliance_failed",
            marketplace_ref=f"vyro: compliance failed: {'; '.join(comp_reasons)}"[:500],
        )

    api, owned_http, pace = build_vyro_client(cfg, client, sleep_fn=sleep_fn)
    if api is None:
        return Submission(
            id="",
            post_id=pid_str,
            campaign_id=campaign.id,
            status="needs_login",
            marketplace_ref="vyro: sign in via autoclip connect vyro",
        )

    active_login(conn, client=api, remember=True)
    owned_driver: VyroPageDriver | None = None

    def _get_driver() -> tuple[Any, Submission | None]:
        nonlocal owned_driver
        if page_driver is not None:
            return page_driver, None
        if owned_driver is not None:
            return owned_driver, None
        browser_page = getattr(api, "page", None)
        if browser_page is not None:
            owned_driver = VyroPageDriver(browser_page)
            return owned_driver, None
        if client is not None:
            return None, Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="error",
                marketplace_ref="vyro: page_driver required for page-driven join and hand-in",
            )
        opened = VyroPageDriver.open_from_cfg(cfg)
        if opened is None:
            return None, Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="error",
                marketplace_ref="vyro: could not open signed-in Vyro browser profile (profile missing or busy)",
            )
        owned_driver = opened
        return owned_driver, None

    try:
        vyro_id, locked = _resolve_vyro_campaign(conn, campaign, api, pace)
        if locked:
            db.set_campaign_status(conn, campaign.id, "closed")
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="campaign_locked",
                marketplace_ref="vyro: campaign locked or out of budget",
            )
        if not vyro_id:
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="error",
                marketplace_ref="vyro: could not resolve 24-hex campaign id",
            )

        _human_pause(pace)
        st_acc, acc_body = api.request_json("GET", SOCIAL_ACCOUNTS_PATH)
        if st_acc in (401, 403):
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="needs_login",
                marketplace_ref="vyro: session expired, sign in via autoclip connect vyro",
            )
        if st_acc >= 400:
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="error",
                marketplace_ref=f"vyro: social accounts read failed (HTTP {st_acc}: {_extract_msg(acc_body)})"[:500],
            )
        note_linked(conn, acc_body)
        named = str(handle or "").strip().lstrip("@").strip()
        social_account_id = _find_oauth_account(acc_body, eff_plat, handle=named) if named else ""
        if not social_account_id:
            who = f"@{named}" if named else eff_plat
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="needs_oauth_link",
                marketplace_ref=f"vyro: link {who} on Vyro (active {eff_plat} account with id required)",
            )

        _human_pause(pace)
        st_enr, enr_body = api.request_json("GET", "/enrollments")
        if st_enr in (401, 403):
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="needs_login",
                marketplace_ref="vyro: session expired while reading enrollments",
            )
        enrolled = _enrolled(enr_body, vyro_id)
        if st_enr >= 400 or enrolled is None:
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="error",
                marketplace_ref=f"vyro: unexpected enrollments response (HTTP {st_enr}: {_extract_msg(enr_body)})"[:500],
            )

        slug = _campaign_slug(campaign)

        if not enrolled:
            driver, drv_err = _get_driver()
            if drv_err is not None:
                return drv_err
            _human_pause(pace)
            try:
                join_res = driver.join_campaign(slug=slug, vyro_id=vyro_id, campaign_url=str(campaign.url or ""))
            except Exception as exc:
                return Submission(
                    id="",
                    post_id=pid_str,
                    campaign_id=campaign.id,
                    status="error",
                    marketplace_ref=f"vyro: page join failed ({exc})"[:500],
                )
            if join_res.outcome not in ("ok", "already"):
                return _submission_from_page_refusal(conn, campaign, pid_str, join_res, default_prefix="vyro: join refused", client=api, now=now)

        _human_pause(pace)
        st_thr, thr_body = api.request_json("GET", f"/clips/throttle-status/{vyro_id}")
        if st_thr in (401, 403):
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="needs_login",
                marketplace_ref="vyro: session expired while reading throttle status",
            )
        if st_thr == 429 or (isinstance(thr_body, dict) and (thr_body.get("throttled") or thr_body.get("isThrottled"))):
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="throttled",
                marketplace_ref=f"vyro: throttled ({_extract_msg(thr_body)})"[:500],
            )

        driver, drv_err = _get_driver()
        if drv_err is not None:
            return drv_err

        _human_pause(pace)
        try:
            prep_kwargs: dict[str, Any] = {
                "slug": slug,
                "vyro_id": vyro_id,
                "post_url": post_url,
                "platform": eff_plat,
                "handle": named,
                "social_account_id": social_account_id,
            }
            if isinstance(driver, VyroPageDriver):
                prep_kwargs["campaign_title"] = str(campaign.title or "")
            prep_res = driver.prepare_clip(**prep_kwargs)
        except Exception as exc:
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="error",
                marketplace_ref=f"vyro: page hand-in setup failed ({exc})"[:500],
            )
        norm_u = _norm_post_url(post_url)
        url_kv_key = f"vyro_submitted:{campaign.id}:{norm_u}" if (not pid_str and norm_u) else ""
        if prep_res.outcome == "already":
            sid = f"vyro-{pid_str or int(time.time())}"
            clip_ref = str(prep_res.clip_ref or "").strip()
            ref = f"vyro:{clip_ref}" if clip_ref else "vyro:already_submitted"
            if pid_str:
                conn.execute(
                    """INSERT INTO submissions(id, post_id, campaign_id, status, marketplace_ref, submitted_at, cr_status, cr_submission_id)
                       VALUES (?, ?, ?, 'submitted', ?, datetime('now'), 'pending', ?)""",
                    (sid, pid_str, campaign.id, ref, clip_ref or None),
                )
                conn.commit()
            elif url_kv_key:
                db.kv_set(conn, url_kv_key, json.dumps({"id": sid, "status": "submitted", "marketplace_ref": ref}))
            return Submission(id=sid, post_id=pid_str, campaign_id=campaign.id, status="submitted", marketplace_ref=ref)
        if prep_res.outcome != "ok":
            return _submission_from_page_refusal(conn, campaign, pid_str, prep_res, default_prefix="vyro", client=api, now=now)

        _human_pause(pace)
        sid = f"vyro-{pid_str or int(time.time())}"
        if pid_str:
            conn.execute(
                """INSERT INTO submissions(id, post_id, campaign_id, status, marketplace_ref, submitted_at, cr_status, cr_submission_id)
                   VALUES (?, ?, ?, 'unknown', ?, datetime('now'), 'pending', NULL)""",
                (sid, pid_str, campaign.id, "vyro: hand-in sent, awaiting confirmation"),
            )
            conn.commit()
        elif url_kv_key:
            db.kv_set(
                conn,
                url_kv_key,
                json.dumps({"id": sid, "status": "unknown", "marketplace_ref": "vyro: hand-in sent, awaiting confirmation"}),
            )

        try:
            conf_res = driver.confirm_clip()
        except Exception as exc:
            ref = f"vyro: unconfirmed hand-in ({exc})"[:500]
            if pid_str:
                conn.execute("UPDATE submissions SET status='unknown', marketplace_ref=? WHERE id=?", (ref, sid))
                conn.commit()
            elif url_kv_key:
                db.kv_set(conn, url_kv_key, json.dumps({"id": sid, "status": "unknown", "marketplace_ref": ref}))
            return Submission(id=sid, post_id=pid_str, campaign_id=campaign.id, status="unknown", marketplace_ref=ref)

        if conf_res.outcome in ("ok", "already"):
            clip_ref = str(conf_res.clip_ref or "").strip()
            if clip_ref:
                ref = f"vyro:{clip_ref}"
            elif conf_res.outcome == "already":
                ref = "vyro:already_submitted"
            else:
                ref = "vyro:submitted"
            if pid_str:
                conn.execute(
                    """UPDATE submissions
                       SET status='submitted', marketplace_ref=?, cr_status='pending', cr_submission_id=?
                       WHERE id=?""",
                    (ref, clip_ref or None, sid),
                )
                conn.commit()
            elif url_kv_key:
                db.kv_set(conn, url_kv_key, json.dumps({"id": sid, "status": "submitted", "marketplace_ref": ref}))
            return Submission(id=sid, post_id=pid_str, campaign_id=campaign.id, status="submitted", marketplace_ref=ref)

        if conf_res.outcome in _DEFINITE_PAGE_REFUSALS:
            if pid_str:
                conn.execute("DELETE FROM submissions WHERE id=? AND status='unknown'", (sid,))
                conn.commit()
            elif url_kv_key:
                conn.execute("DELETE FROM kv WHERE key=?", (url_kv_key,))
                conn.commit()
            return _submission_from_page_refusal(conn, campaign, pid_str, conf_res, default_prefix="vyro", client=api, now=now)

        ref = (conf_res.message or "vyro: unconfirmed page hand-in")[:500]
        if not ref.lower().startswith("vyro"):
            ref = f"vyro: {ref}"[:500]
        if pid_str:
            conn.execute("UPDATE submissions SET status='unknown', marketplace_ref=? WHERE id=?", (ref, sid))
            conn.commit()
        elif url_kv_key:
            db.kv_set(conn, url_kv_key, json.dumps({"id": sid, "status": "unknown", "marketplace_ref": ref}))
        return Submission(id=sid, post_id=pid_str, campaign_id=campaign.id, status="unknown", marketplace_ref=ref)
    finally:
        if owned_driver is not None:
            owned_driver.close()
        if owned_http is not None:
            owned_http.close()


def submit_vyro(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    post: Any,
    campaign: Campaign,
    client: Any = None,
    page_driver: Any = None,
    sleep_fn: Callable[[float], None] | None = None,
    now: datetime | None = None,
) -> Submission:
    """Adapter entry point matching `submit_contentrewards` / `submit_clipster`."""
    expired = expire_if_stale(conn, post, campaign.id, source="vyro", cfg=cfg)
    if expired is not None:
        return expired

    def _pget(obj: Any, key: str, default: Any = None) -> Any:
        if isinstance(obj, sqlite3.Row):
            return obj[key] if key in obj.keys() else default
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)

    post_url = str(_pget(post, "post_url", "") or _pget(post, "url", "") or "")
    post_id = _pget(post, "id", "")
    acct_id = _pget(post, "account_id", "")
    clip_id = _pget(post, "clip_id", None)

    platform = ""
    handle = None
    if cfg is not None and acct_id:
        try:
            acct = cfg.account(acct_id)
            if acct is not None:
                platform = str(acct.platform or "")
                handle = str(acct.handle or "")
        except Exception:
            pass

    caption = None
    duration_s = None
    if clip_id:
        clip_rec = exactcaption.as_posted(conn, db.get_clip(conn, clip_id))
        if clip_rec is not None:
            caption = " ".join(p for p in [clip_rec.caption_text, " ".join(clip_rec.hashtags or [])] if p).strip()
            duration_s = clip_rec.duration_s

    return submit_vyro_url(
        conn,
        cfg,
        post_url=post_url,
        campaign=campaign,
        platform=platform or None,
        handle=handle,
        post_id=post_id,
        caption=caption,
        duration_s=duration_s,
        client=client,
        page_driver=page_driver,
        sleep_fn=sleep_fn,
        now=now,
    )
