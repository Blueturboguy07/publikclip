"""Human-paced Vyro API submitter (`submit_vyro` & `submit_vyro_url`).

Respects Vyro's anti-scraping rules:
  * 1.2s–2.5s jittered human-pace delay between sequential live API calls (skipped when `client` is injected in tests).
  * Read-only temporary profile clone of `connections.profile_dir_for(cfg, "vyro")` -> `vyro_sid` cookie ->
    `POST https://api.vyro.com/auth/refresh` -> `{"accessToken": "<JWT>"}`.
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
import time
from typing import Any, Callable

import httpx

from .. import compliance, db, exactcaption
from ..types import Campaign, Submission
from ._profile_auth import JsonApiAdapter, extract_marketplace_auth, infer_platform_from_url
from .window import expire_if_stale

VYRO_API_BASE = "https://api.vyro.com"
VYRO_APP_URL = "https://app.vyro.com/"
_HEX24_RE = re.compile(r"^[0-9a-fA-F]{24}$")


def _human_pause(sleep_fn: Callable[[float], None] | None) -> None:
    if sleep_fn is not None:
        sleep_fn(round(random.uniform(1.2, 2.5), 3))


_JS_VYRO_DPOP_FETCH = """
async ({method, url, body, bearer, lastNonce, workspace}) => {
  const b64u = (buf) => {
    const bytes = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
    let bin = '';
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, '');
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
  const ws = workspace || (window.localStorage.getItem('vyro-active-workspace') || '').replace(/^"|"$/g, '');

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


class _VyroDpopBrowserAdapter:
    """In-browser RFC 9449 DPoP client using Vyro's non-exportable WebCrypto IndexedDB key."""

    def __init__(self, cm: Any, page: Any, bearer: str, nonce: str = "", workspace: str = "", tmp_root: Any = None) -> None:
        self._cm = cm
        self._page = page
        self._bearer = bearer
        self._nonce = nonce
        self._workspace = workspace
        self._tmp_root = tmp_root
        self._closed = False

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
                    auth_hdr = req.headers.get("authorization") or ""
                    if "api.vyro.com" in req.url and auth_hdr.lower().startswith("bearer ") and not state["bearer"]:
                        state["bearer"] = auth_hdr[7:].strip()
                        state["ws"] = req.headers.get("ap-workspace") or ""
                        dpop = req.headers.get("dpop") or ""
                        parts = dpop.split(".")
                        if len(parts) == 3:
                            pld = json.loads(base64.urlsafe_b64decode(parts[1] + "==="))
                            state["nonce"] = str(pld.get("nonce") or "")
                except Exception:
                    pass

            page.on("request", _on_req)
            page.goto(VYRO_APP_URL, wait_until="domcontentloaded", timeout=25_000)
            for _ in range(24):
                if state["bearer"]:
                    break
                page.wait_for_timeout(250)

            if not state["bearer"]:
                cm.__exit__(None, None, None)
                return None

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
            return int(res.get("status") or 500), res.get("body")
        return 500, {"message": "vyro_dpop_eval_failed"}

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._cm.__exit__(None, None, None)
        except Exception:
            pass
        if self._tmp_root is not None:
            import shutil
            shutil.rmtree(self._tmp_root, ignore_errors=True)


def build_vyro_client(
    cfg: Any, client: Any = None, *, sleep_fn: Callable[[float], None] | None = None
) -> tuple[Any | None, Any | None, Callable[[float], None] | None]:
    """Return `(api_adapter, owned_httpx_client, pace_sleep_fn)`.
    When `client` is injected (unit tests), `pace_sleep_fn` defaults to None unless `sleep_fn` was explicitly given."""
    if client is not None:
        api = JsonApiAdapter(client, VYRO_API_BASE)
        # Allow injected test client to optionally implement `/auth/refresh`
        try:
            st, body = api.request_json("POST", "/auth/refresh", json_body={})
            if st < 400 and isinstance(body, dict) and body.get("accessToken"):
                api.set_bearer(str(body["accessToken"]))
        except Exception:
            pass
        return api, None, sleep_fn

    pace = sleep_fn or time.sleep
    dpop_client = _VyroDpopBrowserAdapter.open(cfg)
    if dpop_client is not None:
        return dpop_client, dpop_client, pace

    auth = extract_marketplace_auth(
        cfg,
        "vyro",
        host_suffix="vyro.com",
        cookie_names=("vyro_sid", "vyro_rt", "access_token", "accessToken"),
        probe_url=VYRO_APP_URL,
    )
    if not auth:
        return None, None, None

    cookies: dict[str, str] = {}
    for ck in ("vyro_sid", "vyro_rt"):
        if auth.get(ck):
            cookies[ck] = auth[ck]
    headers = {
        "Origin": "https://app.vyro.com",
        "Referer": "https://app.vyro.com/",
    }
    raw_client = httpx.Client(headers=headers, cookies=cookies, timeout=25.0, follow_redirects=True)
    api = JsonApiAdapter(raw_client, VYRO_API_BASE, headers)

    if auth.get("bearer_token"):
        api.set_bearer(auth["bearer_token"])
        return api, raw_client, pace

    try:
        st, body = api.request_json("POST", "/auth/refresh", json_body={})
        token = ""
        if st < 400 and isinstance(body, dict):
            data = body.get("data") if isinstance(body.get("data"), dict) else body
            token = str(data.get("accessToken") or data.get("access_token") or data.get("token") or "").strip()
        if not token:
            raw_client.close()
            return None, None, None
        api.set_bearer(token)
        return api, raw_client, pace
    except Exception:
        raw_client.close()
        return None, None, None


def _resolve_vyro_campaign(
    conn: sqlite3.Connection,
    campaign: Campaign,
    api: JsonApiAdapter,
    pace: Callable[[float], None] | None,
) -> tuple[str | None, bool]:
    """Return `(vyro_24hex_id, is_locked_or_depleted)`."""
    sf = getattr(campaign, "score_factors", None) or {}
    inputs = sf.get("inputs") if isinstance(sf.get("inputs"), dict) else {}
    vyro_id = str(sf.get("vyro_id") or "").strip()
    slug = str(sf.get("slug") or "").strip()
    if not slug:
        cid = str(campaign.id or "")
        slug = cid[5:] if cid.startswith("vyro-") else cid

    if str(inputs.get("status") or "").lower() == "locked":
        return vyro_id or None, True
    rem = inputs.get("budget_remaining_usd")
    if rem is not None and float(rem) <= 0.0 and (campaign.budget_total or 0) > 0:
        return vyro_id or None, True

    # Fetch live campaign status/id by slug whenever vyro_id is missing or to verify lock/budget state
    if slug:
        try:
            _human_pause(pace)
            st, body = api.request_json("GET", f"/catalog/campaigns/slug/{slug}")
            if st == 404:
                return None, True
            if st < 400 and isinstance(body, dict):
                cobj = body.get("campaign") if isinstance(body.get("campaign"), dict) else (
                    body.get("data") if isinstance(body.get("data"), dict) else body
                )
                resolved_id = str(cobj.get("_id") or cobj.get("id") or vyro_id).strip()
                is_locked = bool(
                    cobj.get("isLocked")
                    or cobj.get("locked")
                    or str(cobj.get("status") or "").lower() in ("locked", "ended", "closed", "completed")
                )
                rem_b = cobj.get("remainingBudget")
                if rem_b is None:
                    rem_b = cobj.get("budgetRemaining")
                tot_b = cobj.get("totalBudget") or cobj.get("budgetTotal") or cobj.get("budget")
                if rem_b is not None and float(rem_b) <= 0.0 and (tot_b is None or float(tot_b) > 0.0):
                    is_locked = True
                if resolved_id:
                    vyro_id = resolved_id
                if is_locked:
                    return vyro_id or None, True
        except Exception:
            pass

    if vyro_id and _HEX24_RE.match(vyro_id):
        return vyro_id, False
    return (vyro_id or None), False


def _find_oauth_account(payload: Any, platform: str, handle: str | None = None) -> str | None:
    items: list[Any] = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for k in ("socialAccounts", "accounts", "data", "items"):
            if isinstance(payload.get(k), list):
                items = payload[k]
                break
    plat = (platform or "").strip().lower()
    want_handle = (handle or "").strip().lstrip("@").lower()
    candidates: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        conn_type = str(raw.get("connectionType") or raw.get("authType") or "").strip().lower()
        if conn_type != "oauth":
            continue
        raw_st = raw.get("status")
        st = str(raw_st.get("id") if isinstance(raw_st, dict) else (raw_st or "active")).strip().lower()
        if st in ("disconnected", "revoked", "expired", "inactive", "disabled", "unlinked"):
            continue
        acct_plat = str(raw.get("platform") or raw.get("provider") or "").strip().lower()
        if plat and plat not in acct_plat:
            continue
        candidates.append(raw)

    if not candidates:
        return None
    if want_handle:
        for c in candidates:
            h = str(c.get("username") or c.get("handle") or c.get("accountHandle") or "").strip().lstrip("@").lower()
            if h == want_handle:
                return str(c.get("_id") or c.get("id") or "")
    return str(candidates[0].get("_id") or candidates[0].get("id") or "") or None


def _is_enrolled(payload: Any, vyro_id: str) -> bool:
    items: list[Any] = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for k in ("enrollments", "items", "data", "campaigns"):
            if isinstance(payload.get(k), list):
                items = payload[k]
                break
    for it in items:
        if isinstance(it, str) and it == vyro_id:
            return True
        if isinstance(it, dict):
            cid = str(
                it.get("campaignId")
                or ((it.get("campaign") or {}).get("_id") if isinstance(it.get("campaign"), dict) else "")
                or ((it.get("campaign") or {}).get("id") if isinstance(it.get("campaign"), dict) else "")
                or it.get("_id")
                or it.get("id")
                or ""
            )
            if cid == vyro_id:
                return True
    return False


def _is_throttled(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if data.get("throttled") is True or data.get("isThrottled") is True:
        return True
    if data.get("canSubmit") is False or data.get("allowed") is False:
        return True
    for rem_key in ("remaining", "remainingToday", "remainingPending"):
        if data.get(rem_key) is not None:
            try:
                if int(data[rem_key]) <= 0:
                    return True
            except (TypeError, ValueError):
                pass
    return False


def _post_field(post: Any, key: str, default: Any = None) -> Any:
    if post is None:
        return default
    if isinstance(post, dict):
        return post.get(key, default)
    try:
        return post[key]
    except Exception:
        return getattr(post, key, default)


def submit_vyro_url(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    post_url: str,
    campaign: Campaign,
    platform: str | None = None,
    handle: str | None = None,
    post_id: int | str | None = None,
    caption: str | None = None,
    duration_s: float | None = None,
    client: Any = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> Submission:
    """Submit a published `post_url` to Vyro (`POST /clips/pre-check` -> `POST /clips/v2`)."""
    pid_str = str(post_id) if post_id not in (None, "", 0, "0") else ""
    clean_url = str(post_url or "").strip()
    eff_plat = (platform or infer_platform_from_url(clean_url)).strip().lower()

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
            marketplace_ref=f"vyro: {'; '.join(violations)}"[:500],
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
        st_acc, acc_body = api.request_json("GET", "/social-accounts")
        if st_acc >= 400 and st_acc not in (401, 403):
            st_acc, acc_body = api.request_json("GET", "/social-accounts/me")
        if st_acc in (401, 403):
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="needs_login",
                marketplace_ref="vyro: session expired, sign in via autoclip connect vyro",
            )
        social_account_id = _find_oauth_account(acc_body, eff_plat, handle=handle)
        if not social_account_id:
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="needs_oauth_link",
                marketplace_ref="vyro: OAuth social account required",
            )

        _human_pause(pace)
        st_enr, enr_body = api.request_json("GET", "/enrollments")
        if st_enr < 400 and not _is_enrolled(enr_body, vyro_id):
            _human_pause(pace)
            st_join, join_body = api.request_json("POST", f"/campaigns/{vyro_id}/members/join", json_body={})
            if st_join >= 400:
                msg = (join_body.get("message") if isinstance(join_body, dict) else str(join_body)) or f"HTTP {st_join}"
                if "locked" in str(msg).lower():
                    db.set_campaign_status(conn, campaign.id, "closed")
                    return Submission(
                        id="",
                        post_id=pid_str,
                        campaign_id=campaign.id,
                        status="campaign_locked",
                        marketplace_ref=f"vyro: {msg}"[:500],
                    )

        _human_pause(pace)
        st_thr, thr_body = api.request_json("GET", f"/clips/throttle-status/{vyro_id}")
        if st_thr == 429 or _is_throttled(thr_body):
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="throttled",
                marketplace_ref="vyro: campaign pending/daily cap reached",
            )

        payload = {
            "videoUrl": clean_url,
            "socialAccountId": social_account_id,
            "campaignId": vyro_id,
        }
        _human_pause(pace)
        st_pre, pre_body = api.request_json("POST", "/clips/pre-check", json_body=payload)
        if st_pre >= 400 or (
            isinstance(pre_body, dict)
            and (pre_body.get("valid") is False or pre_body.get("eligible") is False or pre_body.get("ok") is False)
        ):
            msg = (
                (pre_body.get("message") or pre_body.get("error") or pre_body.get("reason"))
                if isinstance(pre_body, dict)
                else str(pre_body)
            ) or f"HTTP {st_pre}"
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="rejected_precheck",
                marketplace_ref=f"vyro: {msg}"[:500],
            )

        _human_pause(pace)
        st_v2, v2_body = api.request_json("POST", "/clips/v2", json_body=payload)
        if st_v2 >= 400:
            msg = (
                (v2_body.get("message") or v2_body.get("error"))
                if isinstance(v2_body, dict)
                else str(v2_body)
            ) or f"HTTP {st_v2}"
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="error",
                marketplace_ref=f"vyro: {msg}"[:500],
            )

        clip_ref = ""
        if isinstance(v2_body, dict):
            data = v2_body.get("data") if isinstance(v2_body.get("data"), dict) else (
                v2_body.get("clip") if isinstance(v2_body.get("clip"), dict) else v2_body
            )
            clip_ref = str(data.get("_id") or data.get("id") or data.get("clipId") or "").strip()

        marketplace_ref = clip_ref or f"vyro:{vyro_id}:{clean_url}"
        sub = db.insert_submission(
            conn,
            post_id=post_id,
            campaign_id=campaign.id,
            status="submitted",
            marketplace_ref=marketplace_ref,
            cr_status="pending",
            cr_submission_id=clip_ref or None,
        )
        if sub.id and not pid_str:
            db.kv_set(
                conn,
                f"submission_meta:{sub.id}",
                json.dumps({"post_url": clean_url, "platform": eff_plat, "marketplace": "vyro"}),
            )
        return sub
    finally:
        if owned_http is not None:
            owned_http.close()


def submit_vyro(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    post: Any,
    campaign: Campaign,
    client: Any = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> Submission:
    """Submit a `posts` row to Vyro after 30-min post window and compliance checks."""
    stale = expire_if_stale(conn, post, campaign.id, source="vyro")
    if stale is not None:
        return stale

    post_id = _post_field(post, "id")
    post_url = str(_post_field(post, "post_url", "") or "").strip()
    platform = str(_post_field(post, "platform", "") or "").strip().lower()
    account_id = str(_post_field(post, "account_id", "") or "").strip()
    handle: str | None = None
    for acct in getattr(cfg, "accounts", None) or []:
        if getattr(acct, "id", "") == account_id:
            handle = getattr(acct, "handle", None)
            break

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
        sleep_fn=sleep_fn,
    )
