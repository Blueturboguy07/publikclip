"""Post stage: Instagram Reels, YouTube Shorts and TikTok through persistent real-Chrome profiles.

Public API (INTERFACES.md):
  post(cfg, platform, account_id, video_path, caption, hashtags, cover_path, idempotency_key) -> PostResult
  public_check(url) -> bool
  pacing.next_slot(conn, cfg, account_id, now) -> datetime | None

Status vocabulary: published | failed_safe | unknown.
  failed_safe  nothing was published (or the account is blocked); safe to try again later with the same key
  unknown      the Share/Publish click may have happened; NEVER uploaded again, only re-checked on the profile

posts row life cycle for one idempotency_key (the loop inserts the row as 'pending' before calling post(); if it is
missing, post() inserts it as 'pending' itself):
  1. pending (retryable): proceed with the upload, the row is updated, never duplicated
  2. unknown (posted_at set) right before the Share/Publish click, the point of no return
  3. published with post_url, post_id, verified_public, short_confirmed after confirmation
failed_safe rows are retryable too. A crash before step 2 leaves a retryable row, a crash after it leaves unknown.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from autoclip.types import PostResult

from . import browser as B
from . import captions, pacing
from .browser import BlockedError, LockBusy, ShareUnknown, StepError

__all__ = ["post", "public_check", "public_check_detail", "pacing", "recheck_unknown"]

IN_PROGRESS = "in_progress"
# Notes that only report what happened (not a problem): returned in PostResult.notes, kept out of posts.error
# so a clean post does not show an error in the dashboard.
_INFO_NOTE_PREFIXES = ("cover sent", "no cover", "processing at publish:", "paid_disclosure:")


def _problem_notes(notes: list[str]) -> str | None:
    return "; ".join(n for n in notes if not n.startswith(_INFO_NOTE_PREFIXES)) or None
PUBLIC_RETRIES = 3
PUBLIC_RETRY_SECONDS = 20

# Instagram serves an empty SPA shell to browser user agents, so a logged-out check needs the link-preview
# crawler view (og: meta tags only exist for real public posts). Verified 2026-11-25 on a nonexistent code and on
# a profile page; the existing-reel case is SELECTOR-UNVERIFIED (no real reel code was available).
_IG_CRAWLER_UA = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------------------------------
# public_check
# ---------------------------------------------------------------------------------------------------


_LAST_PUBLIC_REASON: dict[str, str] = {}  # url -> reason of the latest public_check_detail call


def public_check_reason(url: str) -> str:
    """Why the latest logged-out check of `url` said what it said ("" when no check ran, e.g. a test fake)."""
    return _LAST_PUBLIC_REASON.get(url, "")


def public_check_detail(url: str, *, client: Any | None = None) -> tuple[bool, str]:
    """Logged-out fetch. Returns (is_public, reason). Never uses any cookie or profile."""
    ok, reason = _public_check_detail(url, client=client)
    if len(_LAST_PUBLIC_REASON) > 500:
        _LAST_PUBLIC_REASON.clear()
    _LAST_PUBLIC_REASON[url] = reason
    return ok, reason


_TIKTOK_PRIVATE_VISIBILITIES = frozenset({"private", "friends", "only_me", "only me", "self_only", "followers"})


def _is_tiktok_item_private(item: dict[str, Any]) -> bool:
    for flag in ("privateItem", "secret", "private"):
        v = item.get(flag)
        if v is True or (isinstance(v, str) and v.strip().lower() == "true"):
            return True
    for key in ("privacyStatus", "visibility", "visibilityStatus"):
        v = item.get(key)
        if v is not None and str(v).strip().lower() in _TIKTOK_PRIVATE_VISIBILITIES:
            return True
    sc = item.get("statusCode", item.get("status_code"))
    if sc is not None and sc not in (0, "0"):
        return True
    return False


def _tiktok_public_check(html: str, video_id: str) -> tuple[bool, str]:
    """TK11: True only when parsed hydration data holds an item with id == video_id, detail statusCode
    is 0 or absent, and the item is not private. Unreadable or missing data returns (False, reason)."""
    if not html:
        return False, "empty response body"
    found_script = False
    parse_error = False
    for script_id in ("__UNIVERSAL_DATA_FOR_REHYDRATION__", "SIGI_STATE"):
        m = re.search(rf'<script[^>]*id="{script_id}"[^>]*>(.*?)</script>', html, re.S | re.I)
        if not m:
            continue
        found_script = True
        try:
            data = json.loads(m.group(1))
        except Exception:
            parse_error = True
            continue
        if not isinstance(data, dict):
            parse_error = True
            continue

        if script_id == "__UNIVERSAL_DATA_FOR_REHYDRATION__":
            scope = data.get("__DEFAULT_SCOPE__")
            detail = scope.get("webapp.video-detail") if isinstance(scope, dict) else None
            if not isinstance(detail, dict):
                continue
            sc = detail.get("statusCode", detail.get("status_code"))
            if sc is not None and sc not in (0, "0"):
                return False, f"video detail statusCode {sc}"
            info = detail.get("itemInfo")
            item = info.get("itemStruct") if isinstance(info, dict) else None
            if isinstance(item, dict) and str(item.get("id") or "").strip() == video_id:
                if _is_tiktok_item_private(item):
                    return False, "video is private"
                return True, "ok"
            return False, "video id not found in hydration data"

        if script_id == "SIGI_STATE":
            item_mod = data.get("ItemModule")
            if not isinstance(item_mod, dict):
                continue
            item = item_mod.get(video_id)
            if isinstance(item, dict) and str(item.get("id") or video_id).strip() == video_id:
                for container_key in ("VideoPage", "ItemList"):
                    box = data.get(container_key)
                    if isinstance(box, dict):
                        sc = box.get("statusCode", box.get("status_code"))
                        if sc is not None and sc not in (0, "0"):
                            return False, f"video detail statusCode {sc}"
                if _is_tiktok_item_private(item):
                    return False, "video is private"
                return True, "ok"
            return False, "video id not found in hydration data"

    if not found_script:
        return False, "hydration script missing"
    if parse_error:
        return False, "hydration data unreadable"
    return False, "video detail missing in hydration data"


def _public_check_detail(url: str, *, client: Any | None = None) -> tuple[bool, str]:
    import httpx

    own = client is None
    try:
        p = urlparse(url or "")
        host = (p.hostname or "").lower()
        if host.endswith("instagram.com"):
            m = re.fullmatch(r"/(?:[A-Za-z0-9_.]+/)?(?:reel|reels|p)/([A-Za-z0-9_-]+)/?", p.path)
            if not m:
                return False, "not an instagram post url"
            code = m.group(1)
            c = client or httpx.Client(timeout=25, follow_redirects=True, headers={"User-Agent": _IG_CRAWLER_UA})
            r = c.get(f"https://www.instagram.com/reel/{code}/")
            if r.status_code != 200:
                return False, f"http {r.status_code}"
            if "/accounts/login" in str(r.url):
                return False, "redirected to login"
            og = re.findall(r'<meta property="og:(?:url|type|video|image)" content="([^"]*)"', r.text)
            if any(code in v for v in og) or ('property="og:video' in r.text and code in r.text):
                return True, "og tags present"
            return False, "no og tags for this code (missing, private or still processing)"
        if host.endswith("youtube.com") or host == "youtu.be":
            m = re.search(r"/shorts/([A-Za-z0-9_-]{11})", p.path) or re.search(r"[?&]v=([A-Za-z0-9_-]{11})", p.query)
            if not m:
                return False, "not a youtube video url"
            vid = m.group(1)
            c = client or httpx.Client(
                timeout=25, follow_redirects=True, headers={"User-Agent": _BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"}
            )
            r = c.get(f"https://www.youtube.com/watch?v={vid}")
            if r.status_code != 200:
                return False, f"http {r.status_code}"
            if "consent.youtube.com" in str(r.url):
                return False, "consent wall"
            st = re.search(r'"playabilityStatus":\{"status":"(\w+)"', r.text)
            if st and st.group(1) == "LOGIN_REQUIRED" and re.search(
                    r'"playabilityStatus":\{"status":"LOGIN_REQUIRED","reason":"[^"]{0,40}not a bot', r.text):
                # YouTube doubts this visitor, not the video (a private one gives another reason). Its public embed
                # lookup answers 200 only for a video people can open, 401, 403 or 404 for a private or missing one.
                e = c.get(f"https://www.youtube.com/oembed?format=json&url=https://www.youtube.com/watch?v={vid}")
                return e.status_code == 200, f"playabilityStatus LOGIN_REQUIRED (bot check), embed lookup {e.status_code}"
            if st:
                return (st.group(1) == "OK"), f"playabilityStatus {st.group(1)}"
            return False, "no playabilityStatus found"
        if host.endswith("tiktok.com"):
            m = re.fullmatch(r"/@([A-Za-z0-9._]+)/video/(\d+)/?", p.path)
            if not m:
                return False, "not a tiktok video url"
            vid = m.group(2)
            c = client or httpx.Client(timeout=25, follow_redirects=True, headers={"User-Agent": _BROWSER_UA})
            r = c.get(url)
            if r.status_code != 200:
                return False, f"http {r.status_code}"
            if "/login" in str(r.url):
                return False, "redirected to login"
            return _tiktok_public_check(r.text, vid)
        return False, "unsupported host"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
    finally:
        if own:
            try:
                c.close()  # type: ignore[possibly-undefined]
            except Exception:
                pass


def public_check(url: str) -> bool:
    """True when a logged-out httpx fetch shows the post as public (INTERFACES.md)."""
    return public_check_detail(url)[0]


# ---------------------------------------------------------------------------------------------------
# DB helpers (posts table, schema owned by db.py)
# ---------------------------------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_result(row: sqlite3.Row) -> PostResult:
    return PostResult(
        status=row["status"],
        post_url=row["post_url"],
        post_id=row["post_id"],
        verified_public=bool(row["verified_public"]),
        short_confirmed=bool(row["short_confirmed"]),
        evidence_dir=row["evidence_dir"],
        error=None if row["error"] == IN_PROGRESS else row["error"],
    )


def _get_row(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM posts WHERE idempotency_key=?", (key,)).fetchone()


def _exact(conn: sqlite3.Connection, row: sqlite3.Row | None) -> tuple[str, str] | None:
    """(caption, title) stored for the clip of this posts row, to publish as they are; None for the bot's own text."""
    from autoclip import exactcaption

    return exactcaption.get(conn, row["clip_id"]) if row is not None and row["clip_id"] is not None else None


def handed_text(platform: str, caption: str, hashtags: list[str], exact: tuple[str, str] | None) -> tuple[str, str]:
    """(caption or description, title) as the site gets them: the exact pair as it is, else the bot's text cleaned up."""
    if exact:
        return exact
    if platform == "youtube":
        return captions.youtube_description(caption, hashtags), captions.youtube_title(caption)
    if platform == "tiktok":
        return captions.build_caption(caption, hashtags, max_len=10**9), captions.youtube_title(caption)
    return captions.build_caption(caption, hashtags), captions.youtube_title(caption)


def _claimed(conn: sqlite3.Connection, platform: str, key: str) -> set[str]:
    """Media codes and video ids recorded for the other posts on this platform (EC7)."""
    out: set[str] = set()
    for r in conn.execute("SELECT post_id, post_url FROM posts WHERE platform=? AND idempotency_key!=?", (platform, key)):
        in_url = re.search(r"/(?:p|reels?|shorts|video)/([A-Za-z0-9_-]+)|[?&]v=([A-Za-z0-9_-]+)", r["post_url"] or "")
        out.update(x for x in (r["post_id"], *(in_url.groups() if in_url else ())) if x)
    return out


def _update(conn: sqlite3.Connection, key: str, **fields: Any) -> None:
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE posts SET {cols} WHERE idempotency_key=?", (*fields.values(), key))
    conn.commit()


def _log(cfg: Any, level: str, msg: str, **fields: Any) -> None:
    try:
        from autoclip.config import log_event

        log_event(cfg, "post", level, msg, **fields)
    except Exception:
        pass


def _event(conn: sqlite3.Connection, cfg: Any, account_id: str, kind: str, detail: str) -> None:
    try:
        from autoclip import db

        db.record_event(conn, account_id, kind, detail[:500])
    except Exception:
        conn.execute(
            "INSERT INTO account_events(account_id,ts,kind,detail) VALUES(?,?,?,?)", (account_id, _now_iso(), kind, detail[:500])
        )
        conn.commit()
    _log(cfg, "warn", f"account event {kind}", account_id=account_id, detail=detail[:200], notify_owner=True)


HANDED_PREFIX = "handed_text:"  # kv prefix: [caption, title] a post handed to the site, per idempotency key
NO_CHANNEL_ID = "account {account} has no channel_id in accounts.yaml: no upload without a channel to check against"
NO_TIKTOK_HANDLE = "wrong tiktok handle: account {account} has no handle in accounts.yaml: no upload without a handle to check against"


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", s)[:80]


# ---------------------------------------------------------------------------------------------------
# re-check of unknown posts (profile read, never an upload)
# ---------------------------------------------------------------------------------------------------


def _recheck_profile(cfg: Any, account: Any, platform: str, caption_full: str, title: str, evidence_dir: Path,
                     known: set[str]) -> str | None:
    """Open the account profile and look for the post. Returns media code or video id, or None."""
    from . import instagram, tiktok, youtube

    with B.browser_locks(cfg.home, account.id):
        with B.open_profile(account.profile_dir, proxy=account.proxy, cfg=cfg) as (ctx, page):
            if platform == "instagram":
                return instagram.find_recent_post(
                    ctx, page, caption=caption_full, expected_handle=account.handle, evidence_dir=evidence_dir, known=known
                )
            if platform == "tiktok":
                return tiktok.find_recent_post(
                    ctx, page, caption=caption_full, expected_handle=account.handle, evidence_dir=evidence_dir, known=known
                )
            page.goto(youtube.STUDIO_URL, wait_until="domcontentloaded", timeout=120_000)
            page.wait_for_timeout(3000)
            B.ensure_clear(page, "youtube", evidence_dir, "recheck-home")
            return youtube.find_recent_post(ctx, page, title=title, evidence_dir=evidence_dir,
                                            expected_channel_id=account.channel_id, known=known)


def recheck_unknown(
    cfg: Any, conn: sqlite3.Connection, idempotency_key: str, *, caption: str, hashtags: list[str]
) -> PostResult:
    """Look for an `unknown` post on the profile. Found: row becomes published. Not found: stays unknown.

    The text to look for is the one post() handed to the site; for a row without it, it is made again from the caption
    and hashtags, the same ones given to post(). An id that belongs to another post is never the answer (EC7).
    """
    from autoclip import db

    row = _get_row(conn, idempotency_key)
    if row is None:
        return PostResult(status="failed_safe", error="no posts row for this idempotency key")
    if row["status"] != "unknown":
        return _row_result(row)
    account = cfg.account(row["account_id"])
    if account is None:
        return PostResult(status="unknown", error="account no longer in accounts.yaml", evidence_dir=row["evidence_dir"])
    platform = row["platform"]
    handed = db.kv_get(conn, f"{HANDED_PREFIX}{idempotency_key}")
    full, title = json.loads(handed) if handed else handed_text(platform, caption, hashtags, _exact(conn, row))
    ev = Path(row["evidence_dir"] or (cfg.home / "evidence" / _safe(idempotency_key))) / f"recheck-{datetime.now():%Y%m%d-%H%M%S}"
    try:
        found = _recheck_profile(cfg, account, platform, full, title, ev, _claimed(conn, platform, idempotency_key))
    except B.ProfileBusy as e:
        _log(cfg, "warn", "recheck profile busy, will retry", key=idempotency_key, error=str(e)[:300])
        return PostResult(status="unknown", evidence_dir=str(ev), error=f"profile busy, recheck later: {e}"[:300])
    except BlockedError as e:
        _event(conn, cfg, account.id, e.kind, f"recheck: {e.detail}")
        return PostResult(status="unknown", evidence_dir=str(ev), error=f"recheck blocked: {e.kind}")
    except Exception as e:  # noqa: BLE001
        _log(cfg, "error", "recheck failed", key=idempotency_key, error=str(e)[:300])
        return PostResult(status="unknown", evidence_dir=str(ev), error=f"recheck failed: {type(e).__name__}: {e}"[:300])
    if not found or found in _claimed(conn, platform, idempotency_key):
        return PostResult(status="unknown", evidence_dir=str(ev), error="not found on profile yet, still unknown")
    if platform == "instagram":
        url = f"https://www.instagram.com/reel/{found}/"
    elif platform == "tiktok":
        from . import tiktok

        url = tiktok.video_url(account.handle, found)
    else:
        url = f"https://www.youtube.com/shorts/{found}"
    return _finish(cfg, conn, idempotency_key, platform, url, found, str(ev), prior_error=None)


# ---------------------------------------------------------------------------------------------------
# finishing a confirmed post
# ---------------------------------------------------------------------------------------------------


def _finish(
    cfg: Any, conn: sqlite3.Connection, key: str, platform: str, url: str, post_id: str, evidence_dir: str, prior_error: str | None,
    notes: list[str] | None = None,
) -> PostResult:
    verified = False
    detail = ""
    for attempt in range(PUBLIC_RETRIES):
        verified, detail = public_check_detail(url)
        if verified:
            break
        if attempt < PUBLIC_RETRIES - 1:
            time.sleep(PUBLIC_RETRY_SECONDS)
    short = False
    if platform == "youtube":
        from . import youtube

        short = youtube.check_short(post_id) is True
    err = prior_error
    if not verified:
        err = f"published but not yet public on a logged-out fetch ({detail})"
    elif platform == "youtube" and not short:
        err = "published but /shorts/<id> redirected to /watch or could not be confirmed (not classified as a Short)"
    if conn.execute("SELECT 1 FROM warmups w JOIN posts p ON p.clip_id=w.clip_id WHERE p.idempotency_key=?", (key,)).fetchone():
        from . import youtube

        # a warm-up's copyright notice stays in the row, beside any other note, until the loop has acted on it
        row = _get_row(conn, key)
        notice = next((e for e in (prior_error, row["error"]) if youtube.copyright_notice(e)), None)
        if notice and notice != err:
            err = f"{notice}; {err}" if err else notice
    _update(
        conn,
        key,
        status="published",
        post_url=url,
        post_id=post_id,
        verified_public=int(verified),
        short_confirmed=int(short),
        evidence_dir=evidence_dir,
        error=err,
    )
    _log(cfg, "info", "published", key=key, url=url, verified_public=verified, short_confirmed=short)
    return PostResult("published", url, post_id, verified, short, evidence_dir, err, list(notes or []))


# ---------------------------------------------------------------------------------------------------
# post()
# ---------------------------------------------------------------------------------------------------


def _is_paid_clip(conn: sqlite3.Connection, idempotency_key: str, is_warmup: bool) -> bool:
    """True when the posts row belongs to a paid campaign clip (not a warm-up and not unpaid)."""
    if is_warmup:
        return False
    from autoclip import unpaid

    row = conn.execute(
        "SELECT c.campaign_id FROM posts p JOIN clips c ON c.id=p.clip_id WHERE p.idempotency_key=?",
        (idempotency_key,),
    ).fetchone()
    if row is None:
        return False
    cid = str(row["campaign_id"] or "").strip()
    return bool(cid and cid != unpaid.CAMPAIGN_ID)


def post(
    cfg: Any,
    platform: str,
    account_id: str,
    video_path: str | Path,
    caption: str,
    hashtags: list[str],
    cover_path: str | Path | None,
    idempotency_key: str,
    *,
    paid_content: bool | None = None,
    disclosure: str | None = None,
) -> PostResult:
    """Publish one clip. See the module docstring for the posts row life cycle and status meanings.

    Does not enforce pacing caps (the loop asks pacing.next_slot first). It does enforce: PAUSE file, account
    block from account_events, same file never to two accounts of one platform, and idempotency.
    """
    from autoclip import db, exactcaption

    platform = (platform or "").lower()
    if cfg.pause_file.exists():
        return PostResult("failed_safe", error="PAUSE file present, not acting")

    account = cfg.account(account_id)
    if account is None or not account.active:
        return PostResult("failed_safe", error=f"unknown or inactive account {account_id!r}")
    if not getattr(account, "posting", True):
        return PostResult("failed_safe", error=f"posting is off for account {account_id!r}")
    if account.platform != platform:
        return PostResult("failed_safe", error=f"account {account_id} is a {account.platform} account, not {platform}")
    if platform not in ("instagram", "youtube", "tiktok"):
        return PostResult("failed_safe", error=f"platform {platform!r} not supported")
    if platform == "youtube" and not account.channel_id:  # one login can hold several channels: never upload unchecked
        return PostResult("failed_safe", error=NO_CHANNEL_ID.format(account=account_id))
    if platform == "tiktok":
        from . import tiktok

        if not tiktok.normalize_handle(account.handle):
            return PostResult("failed_safe", error=NO_TIKTOK_HANDLE.format(account=account_id))

    conn = db.connect(cfg)
    try:
        if db.account_wrong_account(conn, account_id):
            return PostResult("failed_safe", error=f"wrong account signed in for {account_id!r}")
        existing = _get_row(conn, idempotency_key)
        if existing is not None:
            if existing["status"] == "published":
                return _row_result(existing)
            if existing["status"] == "unknown":
                # Never upload again. Look at the profile instead.
                return recheck_unknown(cfg, conn, idempotency_key, caption=caption, hashtags=hashtags)

        until, _half = pacing.block_state(conn, cfg, account_id)
        if until is not None and until > pacing.now_naive(cfg):
            return PostResult("failed_safe", error=f"account stopped until {until:%Y-%m-%d %H:%M} local (block or challenge)")

        video = Path(video_path).expanduser()
        if not video.is_file():
            return PostResult("failed_safe", error=f"video file not found: {video}")
        cover = Path(cover_path).expanduser() if cover_path else None
        if cover is not None and not cover.is_file():
            cover = None

        sha = _file_sha256(video)
        kv_key = f"posted_sha:{platform}:{sha}"
        prev_acct = db.kv_get(conn, kv_key)
        if not prev_acct or prev_acct == account_id:
            # Also match earlier published or unknown posts of the same file through clips.path (and str(video)).
            dup = conn.execute(
                "SELECT p.account_id FROM posts p JOIN clips c ON c.id = p.clip_id "
                "WHERE p.platform=? AND p.account_id!=? AND p.status IN ('published','unknown','lost') "
                "AND (c.path=? OR c.path=?) LIMIT 1",
                (platform, account_id, str(video_path), str(video))).fetchone()
            if dup:
                prev_acct = dup["account_id"]
        if prev_acct and prev_acct != account_id:
            return PostResult("failed_safe", error=f"same file already posted to account {prev_acct} on {platform} (never twice)")

        exact = _exact(conn, existing)  # read once: the caption and the title come from this one reading (R14)
        if exact and caption != exact[0]:  # stored or changed after the loop checked it: the next pass checks the new one
            return PostResult("failed_safe", error=exactcaption.CHANGED)
        full_caption, title = handed_text(platform, caption, hashtags, exact)
        if platform == "youtube" and not title:
            return PostResult("failed_safe", error="empty YouTube title (caption has no first line)")
        if platform == "tiktok":
            from . import tiktok

            try:
                tiktok.check_caption_length(full_caption)
            except StepError as e:
                return PostResult("failed_safe", error=str(e)[:500])

        evidence = cfg.home / "evidence" / platform / _safe(account_id) / f"{_safe(idempotency_key)}-{datetime.now():%Y%m%d-%H%M%S}"
        evidence.mkdir(parents=True, exist_ok=True)

        if existing is None:
            conn.execute(
                "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, evidence_dir, error) "
                "VALUES(?,?,?,?,?,?,?)",
                (None, account_id, platform, idempotency_key, "pending", str(evidence), IN_PROGRESS),
            )
            conn.commit()
        else:
            _update(conn, idempotency_key, status="pending", evidence_dir=str(evidence), error=IN_PROGRESS)
        db.kv_set(conn, f"{HANDED_PREFIX}{idempotency_key}", json.dumps([full_caption, title]))  # what a re-check looks for

        is_warmup = conn.execute("SELECT 1 FROM warmups w JOIN posts p ON p.clip_id=w.clip_id WHERE p.idempotency_key=?",
                                 (idempotency_key,)).fetchone() is not None

        def mark_unknown() -> None:
            if is_warmup:  # an upload takes a while: the day may be over, or warm-ups stopped, since it was picked
                from autoclip import warmup

                if why := warmup.not_due(conn, cfg, account):
                    raise StepError(f"{warmup.NOT_DUE} {why}")
            _update(conn, idempotency_key, status="unknown", posted_at=_now_iso(), error="share clicked, outcome not yet confirmed")
            db.kv_set(conn, f"posted_sha_by:{platform}:{sha}", idempotency_key)  # which try, so its outcome can be looked up
            db.kv_set(conn, kv_key, account_id)

        _log(cfg, "info", "post start", key=idempotency_key, platform=platform, account=account_id)
        try:
            with B.browser_locks(cfg.home, account_id):
                with B.open_profile(account.profile_dir, proxy=account.proxy, cfg=cfg) as (ctx, page):
                    if platform == "instagram":
                        from . import instagram

                        outcome = instagram.upload_reel(
                            ctx, page, video=video, caption=full_caption, cover=cover, expected_handle=account.handle,
                            evidence_dir=evidence, mark_unknown=mark_unknown, **({"exact": True} if exact else {}),
                        )
                    elif platform == "tiktok":
                        from . import tiktok

                        is_paid = _is_paid_clip(conn, idempotency_key, is_warmup) if paid_content is None else bool(paid_content)
                        disc = disclosure if disclosure is not None else str((account.raw or {}).get("disclosure") or "")
                        outcome = tiktok.upload_video(
                            ctx, page, video_path=video, caption=full_caption, expected_handle=account.handle,
                            is_paid=is_paid, disclosure=disc, evidence_dir=evidence, mark_unknown=mark_unknown,
                            known=_claimed(conn, platform, idempotency_key),
                        )
                    else:
                        from . import youtube

                        outcome = youtube.upload_short(
                            ctx, page, video=video, title=title, description=full_caption, cover=cover,
                            evidence_dir=evidence, mark_unknown=mark_unknown,
                            altered_content=bool((account.raw or {}).get("altered_content", False)),
                            expected_channel_id=account.channel_id, known=_claimed(conn, platform, idempotency_key),
                            **({"clean_checks_only": True} if is_warmup else {}),
                        )
        except BlockedError as e:
            _event(conn, cfg, account_id, e.kind, e.detail)
            _update(conn, idempotency_key, status="failed_safe", error=f"blocked: {e.kind}: {e.detail}"[:500])
            return PostResult("failed_safe", evidence_dir=str(evidence), error=f"blocked: {e.kind}")
        except ShareUnknown as e:
            if isinstance(e.cause, BlockedError):
                _event(conn, cfg, account_id, e.cause.kind, f"after share: {e.cause.detail}")
            _update(conn, idempotency_key, status="unknown", error=str(e)[:500])
            _log(cfg, "error", "share outcome unknown", key=idempotency_key, error=str(e)[:300])
            return PostResult("unknown", evidence_dir=str(evidence), error=str(e)[:500])
        except B.ProfileBusy as e:  # try later: loop.py does not count this against the account
            _update(conn, idempotency_key, status="failed_safe", error=f"profile busy: {e}"[:500])
            _log(cfg, "warn", "profile busy, will retry", key=idempotency_key, error=str(e)[:300])
            return PostResult("failed_safe", evidence_dir=str(evidence), error=f"profile busy: {e}"[:500])
        except LockBusy as e:
            _update(conn, idempotency_key, status="failed_safe", error=f"lock busy: {e}")
            return PostResult("failed_safe", evidence_dir=str(evidence), error=f"lock busy: {e}")
        except StepError as e:
            _update(conn, idempotency_key, status="failed_safe", error=f"step failed: {e}"[:500])
            return PostResult("failed_safe", evidence_dir=str(evidence), error=f"step failed: {e}"[:500])
        except Exception as e:  # noqa: BLE001
            row = _get_row(conn, idempotency_key)
            if row is not None and row["status"] == "unknown":
                # The click had already happened. Unknown, not failed.
                msg = f"error after share click: {type(e).__name__}: {e}"[:500]
                _update(conn, idempotency_key, error=msg)
                return PostResult("unknown", evidence_dir=str(evidence), error=msg)
            msg = f"{type(e).__name__}: {e}"[:500]
            _update(conn, idempotency_key, status="failed_safe", error=msg)
            _log(cfg, "error", "post failed before share", key=idempotency_key, error=msg)
            return PostResult("failed_safe", evidence_dir=str(evidence), error=msg)

        problems = _problem_notes(outcome.notes)
        if is_warmup:
            from . import youtube

            verdicts = {youtube.stored_verdict(n) for n in outcome.notes} - {""}
            if verdicts:  # judged on each note as Studio wrote it, and stored before the public look, which can die
                problems = youtube.tagged("strike" if "strike" in verdicts else "claim", problems)
                _update(conn, idempotency_key, error=problems)
        return _finish(cfg, conn, idempotency_key, platform, outcome.post_url, outcome.post_id, str(evidence),
                       prior_error=problems, notes=list(outcome.notes))
    finally:
        try:
            conn.close()
        except Exception:
            pass
