"""Status and paced YouTube Studio backfill for paid post disclosures."""
from __future__ import annotations

import re
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import db, disclosure, exactcaption, loop, unpaid
from .config import Account, Config, iso
from .post import HANDED_PREFIX, PAID_PROMOTION_PREFIX, handed_text, read_handed_text
from .post import browser as B
from .post import pacing, youtube

RUN_LIMIT = 10
DAY_LIMIT = 30
DUE_MARGIN = timedelta(minutes=15)
EDIT_PREFIX = "adlabel:edit:"
DAY_PREFIX = "adlabel:day:"
TRIES_PREFIX = "adlabel:tries:"
NEXT_PREFIX = "adlabel:next:"
RETRY_BASE = timedelta(minutes=15)
RETRY_MAX = timedelta(hours=12)
TELL_AFTER = 3  # failed tries of one post before the owner hears of it, once


class StopBackfill(Exception):
    """The timing or session no longer permits maintenance."""


def _published(conn: sqlite3.Connection, account: str | None = None, post: str | None = None) -> list[sqlite3.Row]:
    return conn.execute(
        f"SELECT p.*, c.campaign_id FROM posts p JOIN clips c ON c.id=p.clip_id "
        f"JOIN campaigns ca ON ca.id=c.campaign_id WHERE p.status='published' AND {db.NOT_WARMUP} "
        "AND c.campaign_id!=? AND lower(ca.source) NOT IN ('warmup', ?) AND (? IS NULL OR p.account_id=?) "
        "AND (? IS NULL OR CAST(p.id AS TEXT)=? OR p.post_id=?) ORDER BY p.id",
        (unpaid.CAMPAIGN_ID, unpaid.CAMPAIGN_ID, account, account, post, post, post),
    ).fetchall()


def stored_text(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple[str, str] | None:
    """The text handed to the site, or the legacy stored exact/clip text under that platform's formatter."""
    key = row["idempotency_key"]
    if db.kv_get(conn, f"{HANDED_PREFIX}{key}") is not None:
        return read_handed_text(conn, key)
    try:
        if pair := exactcaption.get(conn, row["clip_id"]):
            return pair
        clip = db.get_clip(conn, row["clip_id"])
        if clip and clip.caption_text:
            return handed_text(row["platform"], clip.caption_text, clip.hashtags, None)
    except (ValueError, TypeError):
        pass
    return None


def _confirmed(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    return row["platform"] == "youtube" and db.kv_get(conn, f"{PAID_PROMOTION_PREFIX}{row['idempotency_key']}") == "confirmed"


def _labelled(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    text = stored_text(conn, row)
    return _confirmed(conn, row) or bool(text and disclosure.holds_tag(text[0]))


def status(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """Published paid posts by platform. A recorded hashtag or verified platform switch counts."""
    counts = {name: {"labelled": 0, "not_labelled": 0} for name in ("instagram", "tiktok", "youtube")}
    for row in _published(conn):
        counts.setdefault(row["platform"], {"labelled": 0, "not_labelled": 0})
        counts[row["platform"]]["labelled" if _labelled(conn, row) else "not_labelled"] += 1
    return counts


def _video_id(row: sqlite3.Row) -> str | None:
    url = row["post_url"] or ""
    host = urlparse(url).hostname
    from_url = youtube._id_from_text(url) if host in {"www.youtube.com", "youtube.com", "youtu.be"} else None
    video = row["post_id"] or from_url or ""
    if from_url and video != from_url:
        return None
    return video if re.fullmatch(youtube.VIDEO_ID_RE, video) else None


def _clock() -> datetime:
    return datetime.now(timezone.utc)


def _stop_if_due(conn: sqlite3.Connection, cfg: Config) -> None:
    now = _clock()
    if cfg.pause_file.exists():
        raise StopBackfill("PAUSE file present")
    if conn.execute(
        "SELECT 1 FROM posts p LEFT JOIN kv k ON k.key='posting_since:'||p.clip_id WHERE p.status='pending' "
        "AND (p.error='in_progress' OR k.value>?) LIMIT 1",
        (iso(now - DUE_MARGIN),),
    ).fetchone():
        raise StopBackfill("a post is in progress")
    last = loop._last_post_time(conn)
    if (last is not None and now - last <= DUE_MARGIN) or any(
        pacing.due_by(conn, cfg, account, now, now + DUE_MARGIN) for account in cfg.active_accounts()
    ):
        raise StopBackfill("a post is due within 15 minutes or was just posted")


def _day_key(cfg: Config) -> str:
    return f"{DAY_PREFIX}{_clock().astimezone(pacing.zone(cfg)).date().isoformat()}"


def _backfill_one(conn: sqlite3.Connection, cfg: Config, account: Account, row: sqlite3.Row,
                  video: str, expected: tuple[str, str]) -> str | None:
    key = row["idempotency_key"]
    edit_key = f"{EDIT_PREFIX}{key}"
    campaign = db.get_campaign(conn, row["campaign_id"])
    add_tag = campaign is not None and exactcaption.get(conn, row["clip_id"]) is None and not disclosure.forbids_extra(
        campaign, loop._extra_rules(conn, campaign))

    def before_save(description: str) -> None:
        _stop_if_due(conn, cfg)
        db.kv_set(conn, edit_key, description)

    with B.browser_locks(cfg.home, account.id, wait_seconds=1.0):
        _stop_if_due(conn, cfg)
        day = _day_key(cfg)
        if int(db.kv_get(conn, day, "0") or 0) >= DAY_LIMIT:
            raise StopBackfill(f"daily limit reached ({DAY_LIMIT})")
        db.kv_incr(conn, day)
        evidence = Path(cfg.home) / "evidence" / "adlabel" / f"{row['id']}-{_clock():%Y%m%d-%H%M%S}"
        profile_cfg = replace(cfg, profile_lock_timeout_s=min(cfg.profile_lock_timeout_s, 2.0))
        with B.open_profile(account.profile_dir, proxy=account.proxy, cfg=profile_cfg) as (_context, page):
            _stop_if_due(conn, cfg)
            try:
                desc = youtube.backfill_paid_promotion(
                    page, video_id=video, expected_channel_id=account.channel_id, expected=expected,
                    add_tag=add_tag, previous_edit=db.kv_get(conn, edit_key), before_save=before_save, evidence_dir=evidence,
                )
            except B.BlockedError:
                raise
            except Exception:
                B.ensure_clear(page, "youtube", evidence, "adlabel-error")
                raise
            if desc is not None:
                db.kv_set(conn, f"{PAID_PROMOTION_PREFIX}{key}", "confirmed")
        return desc


def backfill(conn: sqlite3.Connection, cfg: Config, *, dry_run: bool = False, limit: int = RUN_LIMIT,
             account: str | None = None, post: str | None = None) -> list[dict[str, Any]]:
    """List the target posts and, unless dry run, update eligible YouTube posts."""
    if not 1 <= limit <= RUN_LIMIT:
        raise ValueError(f"limit must be between 1 and {RUN_LIMIT}")
    rows = _published(conn, account, post)
    report: list[dict[str, Any]] = []
    if dry_run:
        return _run(conn, cfg, rows, report, limit, dry_run=True)
    try:
        with B.file_lock(cfg.home / "locks" / "adlabel-backfill.lock", wait_seconds=1.0):
            return _run(conn, cfg, rows, report, limit, dry_run=False)
    except (StopBackfill, B.LockBusy) as exc:
        report.append({"action": "stop", "reason": str(exc)})
        return report


def _run(conn: sqlite3.Connection, cfg: Config, rows: list[sqlite3.Row], report: list[dict[str, Any]], limit: int,
         *, dry_run: bool) -> list[dict[str, Any]]:
    attempted = failures = 0
    for row in sorted(rows, key=lambda r: r["platform"] == "youtube"):
        label = "labelled" if _labelled(conn, row) else "not labelled"
        result = {"post": row["id"], "account": row["account_id"], "platform": row["platform"], "disclosure": label}
        report.append(result)
        if row["platform"] != "youtube":
            result.update(action="listed")
            continue
        if _confirmed(conn, row):
            result.update(action="skip", reason="paid promotion already verified")
            continue
        video, expected = _video_id(row), stored_text(conn, row)
        acct = cfg.account(row["account_id"])
        if not video or expected is None or not expected[1]:
            result.update(action="skip", reason="missing or conflicting video id, stored description or title")
            continue
        if not acct or acct.platform != "youtube" or not acct.channel_id:
            result.update(action="skip", reason="YouTube account, profile or channel is not configured")
            continue
        if attempted >= limit:
            result.update(action="skip", reason="run limit reached")
            continue
        attempted += 1
        if dry_run:
            result.update(action="would check", video=video)
            continue
        try:
            _stop_if_due(conn, cfg)
            if attempted > 1:
                B.pause(12.0, 25.0)
            desc = _backfill_one(conn, cfg, acct, row, video, expected)
        except (StopBackfill, B.BlockedError, B.LockBusy) as exc:  # a held lock: not started, not a failure
            result.update(action="stop", reason=str(exc), blocked=isinstance(exc, B.BlockedError))
            break
        except Exception as exc:  # keep the run bounded even if the browser or selector fails
            failures += 1
            result.update(action="failed", reason=f"{type(exc).__name__}: {exc}"[:300])
            if failures >= 2:
                report.append({"action": "stop", "reason": "two consecutive failures"})
                break
        else:
            if desc is None:
                result.update(action="skip", reason="Studio text differs from the stored description or title")
            else:
                failures = 0
                result.update(action="verified", disclosure="labelled")
    return report


def retry_pending(conn: sqlite3.Connection, cfg: Config, now: datetime) -> dict[str, Any] | None:
    """DL7. One try at the paid promotion switch of the newest published YouTube post whose upload could not verify
    it. A try that could not start (a post is due, a lock is held) is not counted. Returns the row's report, or None
    when nothing is due."""
    if cfg.paused:
        return None
    for row in reversed(_published(conn)):
        key = row["idempotency_key"]
        if row["platform"] != "youtube" or db.kv_get(conn, f"{PAID_PROMOTION_PREFIX}{key}") != "pending":
            continue
        account = cfg.account(row["account_id"])
        if account is None or not account.active or db.blocked_until(conn, account.id, cfg.block_hours, now=now):
            continue
        wait = db.kv_time(conn, f"{NEXT_PREFIX}{key}")
        if wait is not None and loop._aware(wait) > now:
            continue
        report = backfill(conn, cfg, limit=1, post=str(row["id"]))
        result = report[-1] if report else {"action": "stop", "reason": "the post is no longer listed"}
        if result["action"] == "verified":
            loop.log_event(cfg, loop.STAGE, "info", "paid promotion label added after the upload", key=key,
                           account=account.id, url=row["post_url"])
            return result
        if result["action"] == "stop" and not result.get("blocked"):
            db.kv_set(conn, f"{NEXT_PREFIX}{key}", iso(now + RETRY_BASE))
            return result
        tries = db.kv_incr(conn, f"{TRIES_PREFIX}{key}")
        db.kv_set(conn, f"{NEXT_PREFIX}{key}", iso(now + min(RETRY_MAX, RETRY_BASE * 2 ** min(tries - 1, 10))))
        loop.log_event(cfg, loop.STAGE, "warn",
                       f"The paid promotion label is still missing on {row['post_url']}: {result.get('reason') or result['action']}",
                       key=key, account=account.id, tries=tries, notify_owner=tries == TELL_AFTER)
        return result
    return None
