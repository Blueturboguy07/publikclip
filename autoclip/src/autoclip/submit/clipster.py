"""Clipster API submitter (`submit_clipster` & `submit_clipster_url`).

Authenticates via a read-only temp clone of `connections.profile_dir_for(cfg, "clipster")` (`.clipster.com`
`session_token` cookie / Bearer token) or an injected `client` in tests. Never touches or locks the live profile.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

import httpx

from .. import compliance, db, exactcaption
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


def _note_linked(conn: Any, payload: Any) -> None:
    """Remember which of our accounts are linked on Clipster at all (connected or in need of a reconnect)."""
    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
    accounts = data.get("accounts") if isinstance(data, dict) else None
    names = sorted({str(a.get("username") or "").strip().lstrip("@").lower() for a in accounts or [] if isinstance(a, dict)} - {""})
    if names:
        db.kv_set(conn, LINKED_KEY, json.dumps(names))


def linked(conn: Any, handle: str) -> bool:
    """False when Clipster's account list was read and does not hold `handle`: a clip posted there cannot be submitted."""
    try:
        names = json.loads(db.kv_get(conn, LINKED_KEY) or "[]")
    except ValueError:
        return True
    return not names or not handle or handle.strip().lstrip("@").lower() in names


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
            return Submission(
                id="",
                post_id=pid_str,
                campaign_id=campaign.id,
                status="rejected_precheck",
                marketplace_ref=f"clipster: {msg}"[:500],
            )

        st_sub, sub_body = api.request_json(
            "POST",
            f"/campaigns/{uuid}/submissions-async",
            json_body={
                "campaign_id": uuid,
                "content_list": [{"content_url": clean_url, "submission_method": "link"}],
            },
        )
        if st_sub >= 400:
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
