"""Submit stage (SPEC section 5): give a published, publicly visible post to the campaign it was made for.

  submit(conn, cfg, post_id, campaign_id) -> Submission
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any

from autoclip.post import browser as B
from autoclip.types import Campaign, Submission

from ._profile_auth import infer_platform_from_url
from .clipster import submit_clipster, submit_clipster_url
from .sync_cr import normalize_post_key
from .vyro import submit_vyro, submit_vyro_url

__all__ = [
    "submit",
    "submit_url",
    "can_submit",
    "can_post_to_campaign",
    "refresh_status",
    "sync_contentrewards",
    "join_campaign",
    "submit_vyro",
    "submit_clipster",
    "infer_platform_from_url",
]

WARMUP_REFUSED = "warm-up post, never submitted to a campaign"  # PS5
_SUBMITTABLE_SOURCES = frozenset({"contentrewards", "clipster", "vyro"})


def _norm_source(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def can_submit(source: str | None) -> bool:
    """True when this source has a real submitter (normalised like submit's dispatch)."""
    return _norm_source(str(source or "")) in _SUBMITTABLE_SOURCES


def can_post_to_campaign(
    conn: sqlite3.Connection,
    cfg: Any,
    campaign: Campaign,
    platform: str,
    country: str = "US",
) -> tuple[bool, str]:
    """Pre-post eligibility check enforcing US geo-rate rules (`platform_earns_in_country`) and
    verified marketplace connection state for Clipster and Vyro."""
    from autoclip import compliance, connections

    src = _norm_source(getattr(campaign, "source", ""))
    if not can_submit(src):
        return False, f"no_submitter:{src or 'unknown'}"

    plat = (platform or "").strip().lower()
    if not compliance.platform_earns_in_country(campaign, plat, country):
        return False, f"platform_rate_zero:{plat}:{country.upper()}"

    if src in ("clipster", "vyro"):
        conns = {c.marketplace: c.status for c in connections.list_connections(conn, cfg)}
        if conns.get(src) != "connected":
            return False, f"marketplace_not_connected:{src}"

    return True, "ok"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_submission(row: sqlite3.Row) -> Submission:
    return Submission(
        id=str(row["id"]),
        post_id=str(row["post_id"]) if row["post_id"] is not None else "",
        campaign_id=row["campaign_id"],
        status=row["status"],
        marketplace_ref=row["marketplace_ref"],
    )


def _nothing(post_id: Any, campaign_id: str, status: str, why: str, cfg: Any) -> Submission:
    try:
        from autoclip.config import log_event

        log_event(cfg, "submit", "info", f"{status}: {why}", post_id=post_id, campaign_id=campaign_id)
    except Exception:
        pass
    return Submission(id="", post_id=str(post_id), campaign_id=campaign_id, status=status, marketplace_ref=why)



def _submission_claim(cfg: Any, key: tuple[str, str] | None) -> Any:
    if key is None:
        return nullcontext()
    slug = hashlib.sha256(json.dumps(key).encode("utf-8")).hexdigest()[:24]
    return B.file_lock(cfg.home / "locks" / f"submission-{slug}.lock", wait_seconds=0)


def _matching_posts(conn: sqlite3.Connection, url: str | None, key: tuple[str, str] | None) -> list[sqlite3.Row]:
    if key is None:
        return conn.execute("SELECT * FROM posts WHERE post_url=? ORDER BY id", (url,)).fetchall()
    return [
        row for row in conn.execute(
            "SELECT * FROM posts WHERE post_url=? OR post_id=? OR instr(post_url, ?) > 0 ORDER BY id",
            (url, key[1], key[1]),
        )
        if (url and row["post_url"] == url) or normalize_post_key(row["platform"], row["post_url"], row["post_id"]) == key
    ]


def _existing_submission(
    conn: sqlite3.Connection, cfg: Any, campaign_id: str, posts: list[sqlite3.Row],
    key: tuple[str, str] | None, post_id: int | str = "",
) -> Submission | None:
    prior: list[sqlite3.Row] = []
    post_ids = {p["id"] for p in posts}
    if post_id != "":
        post_ids.add(post_id)
    for pid in sorted(post_ids, key=str):
        row = conn.execute("SELECT * FROM submissions WHERE post_id=?", (pid,)).fetchone()
        if row is not None:
            prior.append(row)
    if key is not None:
        for row in conn.execute(
            "SELECT s.*, k.value AS meta FROM submissions s JOIN kv k ON k.key='submission_meta:'||s.id "
            "WHERE s.post_id IS NULL",
        ):
            try:
                meta = json.loads(row["meta"])
            except (ValueError, TypeError):
                continue
            if isinstance(meta, dict) and normalize_post_key(meta.get("platform"), meta.get("post_url")) == key:
                prior.append(row)
    if not prior:
        return None
    same = next((s for s in prior if s["campaign_id"] == campaign_id), None)
    if same is not None:
        return _row_submission(same)
    old = min(prior, key=lambda s: (s["submitted_at"] or "", s["id"]))
    return _nothing(post_id, campaign_id, "duplicate",
                    f"post already submitted to campaign {old['campaign_id']}, never two campaigns", cfg)

def submit(conn: sqlite3.Connection, cfg: Any, post_id: int | str, campaign_id: str) -> Submission:
    if cfg.pause_file.exists():
        return _nothing(post_id, campaign_id, "paused", "PAUSE file present", cfg)

    prow = conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
    if prow is None:
        return _nothing(post_id, campaign_id, "not_ready", "no such post", cfg)

    key = normalize_post_key(prow["platform"], prow["post_url"], prow["post_id"])
    try:
        with _submission_claim(cfg, key):
            return _submit_claimed(conn, cfg, post_id, campaign_id, prow, key)
    except B.LockBusy:
        return _nothing(post_id, campaign_id, "paused", "this video is already being submitted", cfg)


def _submit_claimed(
    conn: sqlite3.Connection, cfg: Any, post_id: int | str, campaign_id: str, prow: sqlite3.Row,
    key: tuple[str, str] | None,
) -> Submission:
    from autoclip import approval_policy, approvals, db, post as postmod

    campaign = db.get_campaign(conn, campaign_id)
    origin = db.get_clip(conn, prow["clip_id"])
    original_campaign = db.get_campaign(conn, origin.campaign_id) if origin else None
    for candidate in (campaign, original_campaign):
        if candidate and (reason := approval_policy.submission_reason(conn, candidate.source)):
            return _nothing(post_id, campaign_id, "needs_owner", reason, cfg)

    if origin and original_campaign and (approvals.review(conn, origin.id)
                                         or approval_policy.mode(conn, original_campaign.source) == approval_policy.ASK):
        account = cfg.account(prow["account_id"])
        if (not account or campaign is None or campaign.id != origin.campaign_id
                or not approvals.allowed(conn, origin, original_campaign, account, datetime.now(timezone.utc),
                                         verify_file=True)):
            return _nothing(post_id, campaign_id, "needs_owner", "This post needs fresh approval.", cfg)

    posts = _matching_posts(conn, prow["post_url"], key) if prow["post_url"] or key else [prow]
    prior = _existing_submission(conn, cfg, campaign_id, posts, key, post_id)
    if prior is not None:
        return prior

    if any(conn.execute("SELECT 1 FROM warmups WHERE clip_id=?", (p["clip_id"],)).fetchone() for p in posts):
        return _nothing(post_id, campaign_id, "unsupported", WARMUP_REFUSED, cfg)

    if prow["status"] != "published" or not prow["post_url"]:
        return _nothing(post_id, campaign_id, "not_ready", f"post status is {prow['status']!r}", cfg)

    if not postmod.public_check(prow["post_url"]):
        why = postmod.public_check_reason(prow["post_url"]) if hasattr(postmod, "public_check_reason") else ""
        return _nothing(
            post_id,
            campaign_id,
            "not_ready",
            "logged-out check says the post is not public (yet)" + (f": {why}" if why else ""),
            cfg,
        )
    if not prow["verified_public"]:
        conn.execute("UPDATE posts SET verified_public=1 WHERE id=?", (post_id,))
        conn.commit()

    if campaign is None:
        return _nothing(post_id, campaign_id, "not_ready", "campaign not in db", cfg)
    if prow["platform"] not in [p.lower() for p in campaign.platforms]:
        return _nothing(post_id, campaign_id, "not_ready", f"campaign does not accept {prow['platform']}", cfg)

    src = _norm_source(campaign.source)
    if src in ("", "contentrewards"):
        from .contentrewards import submit_post
    elif src == "vyro":
        submit_post = submit_vyro
    elif src == "clipster":
        submit_post = submit_clipster
    else:
        return _nothing(post_id, campaign_id, "unsupported", f"no submitter for source {campaign.source!r}", cfg)

    try:
        return submit_post(conn, cfg, post=prow, campaign=campaign)
    except NotImplementedError as e:
        return _nothing(post_id, campaign_id, "unsupported", str(e), cfg)


def submit_url(
    conn: sqlite3.Connection,
    cfg: Any,
    *,
    campaign_id: str,
    post_url: str,
    platform: str | None = None,
    client: Any = None,
) -> Submission:
    """Submit a direct `https://` post URL to ContentRewards, Clipster, or Vyro (used by CLI & PublikClip UI)."""
    if cfg.pause_file.exists():
        return _nothing("", campaign_id, "paused", "PAUSE file present", cfg)

    clean_url = str(post_url or "").strip()
    if not clean_url.startswith("https://"):
        raise ValueError("post_url must start with https://")

    key = normalize_post_key(platform, clean_url)
    try:
        with _submission_claim(cfg, key):
            return _submit_url_claimed(conn, cfg, campaign_id, clean_url, platform, client, key)
    except B.LockBusy:
        return _nothing("", campaign_id, "paused", "this video is already being submitted", cfg)


def _submit_url_claimed(
    conn: sqlite3.Connection, cfg: Any, campaign_id: str, clean_url: str,
    platform: str | None, client: Any, key: tuple[str, str] | None,
) -> Submission:
    from autoclip import approval_policy, approvals, compliance, db
    from . import contentrewards

    posts = _matching_posts(conn, clean_url, key)
    if any(conn.execute("SELECT 1 FROM warmups WHERE clip_id=?", (p["clip_id"],)).fetchone() for p in posts):
        return _nothing("", campaign_id, "unsupported", WARMUP_REFUSED, cfg)

    campaign = db.get_campaign(conn, campaign_id)
    if campaign is None:
        raise LookupError(f"no campaign id={campaign_id!r}")

    origins = [db.get_clip(conn, row["clip_id"]) for row in posts]
    for candidate in [campaign, *(db.get_campaign(conn, clip.campaign_id) for clip in origins if clip)]:
        if candidate and (reason := approval_policy.submission_reason(conn, candidate.source)):
            return _nothing("", campaign_id, "needs_owner", reason, cfg)

    prior = _existing_submission(conn, cfg, campaign_id, posts, key)
    if prior is not None:
        return prior
    if (approval_policy.mode(conn, campaign.source) == approval_policy.ASK
            or any(clip and approvals.review(conn, clip.id) for clip in origins)):
        return _nothing("", campaign_id, "needs_owner", "Use Ready for you to approve this clip.", cfg)
    eff_plat = key[0] if key else (platform or infer_platform_from_url(clean_url)).strip().lower()
    source = _norm_source(campaign.source)

    if source == "clipster":
        return submit_clipster_url(
            conn, cfg, post_url=clean_url, campaign=campaign, platform=eff_plat or None, client=client
        )
    if source == "vyro":
        return submit_vyro_url(
            conn, cfg, post_url=clean_url, campaign=campaign, platform=eff_plat or None, client=client
        )
    if source in ("", "contentrewards"):
        violations = compliance.check_post_compliance(campaign, platform=eff_plat or None)
        if violations:
            return Submission(
                id="",
                post_id="",
                campaign_id=campaign.id,
                status="compliance_failed",
                marketplace_ref=f"contentrewards: {'; '.join(violations)}"[:500],
            )
        prow = next((p for p in posts if p["status"] == "published" and p["post_url"]), None)
        if prow is None:
            identity = json.dumps(key or (eff_plat, clean_url))
            idem = f"manual-url:{identity}"
            conn.execute(
                """INSERT OR IGNORE INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, verified_public, short_confirmed, posted_at)
                   VALUES (?, ?, ?, ?, 'published', ?, 1, 1, ?)""",
                ("", "manual", eff_plat or "instagram", idem, clean_url, _now_iso()),
            )
            conn.commit()
            prow = conn.execute("SELECT * FROM posts WHERE idempotency_key=?", (idem,)).fetchone()
        return contentrewards.submit_post(conn, cfg, post=prow, campaign=campaign)

    return _nothing("", campaign_id, "unsupported", f"no submitter for source {campaign.source!r}", cfg)


def refresh_status(conn: sqlite3.Connection, cfg: Any) -> int:
    if cfg.pause_file.exists():
        return 0
    from .contentrewards import refresh_unknown

    return refresh_unknown(conn, cfg)


def join_campaign(cfg: Any, campaign_url: str):
    from .contentrewards import join_campaign as _join

    return _join(cfg, campaign_url)


def sync_contentrewards(conn: sqlite3.Connection, cfg: Any, *, force: bool = False) -> dict[str, Any]:
    from .sync_cr import sync_contentrewards as _sync

    return _sync(conn, cfg, force=force)
