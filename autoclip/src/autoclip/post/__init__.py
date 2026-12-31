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
from uuid import uuid4
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from autoclip import clipsterbrief, disclosure as adtext, requirements  # post() has an argument named disclosure
from autoclip import mild_words
from autoclip.types import Campaign, ClipRecord, PostResult

from . import browser as B
from . import captions, instagram, pacing
from .browser import BlockedError, LockBusy, ShareUnknown, StepError

__all__ = ["post", "public_check", "public_check_detail", "pacing", "recheck_unknown"]

IN_PROGRESS = "in_progress"
POSTING_STOPPED = "Posting stopped: "
# Notes that only report what happened (not a problem): returned in PostResult.notes, kept out of posts.error
# so a clean post does not show an error in the dashboard.
_INFO_NOTE_PREFIXES = ("cover sent", "no cover", "processing at publish:", "paid_disclosure:", "copyright check:")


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


def public_check_detail(
    url: str, *, client: Any | None = None, expected_author: str = "", stop_on_refusal: bool = False,
) -> tuple[bool, str]:
    """Logged-out fetch with optional author verification or a strict warm-up refusal check."""
    ok, reason = _public_check_detail(
        url, client=client, expected_author=expected_author, stop_on_refusal=stop_on_refusal,
    )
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


def _tiktok_public_check(html: str, video_id: str, expected_author: str = "") -> tuple[bool, str]:
    """TK11: True only when parsed hydration data holds an item with id == video_id, detail statusCode
    is 0 or absent, and the item is not private. Unreadable or missing data returns (False, reason)."""
    if not html:
        return False, "empty response body"
    def item_result(item: dict[str, Any]) -> tuple[bool, str]:
        if _is_tiktok_item_private(item):
            return False, "video is private"
        author = item.get("author")
        if isinstance(author, dict):
            author = author.get("uniqueId")
        if expected_author and isinstance(author, str) and author.casefold() != expected_author.casefold():
            return False, "different post author"
        return True, "ok"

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
                return item_result(item)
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
                return item_result(item)
            return False, "video id not found in hydration data"

    if not found_script:
        return False, "hydration script missing"
    if parse_error:
        return False, "hydration data unreadable"
    return False, "video detail missing in hydration data"


def _public_refusal(html: str) -> str:
    text = re.sub(r"(?is)<(?:script|style)\b[^>]*>.*?</(?:script|style)>", "", html)
    text = " ".join(re.sub(r"<[^>]*>", " ", text).lower().split())
    if re.search(r"not a bot|verify (?:that )?you(?: are|'re) human|\bcaptcha\b|unusual traffic", text):
        return "bot check"
    if re.search(r"access denied|too many requests|request blocked", text):
        return "site refused request"
    if not text and not re.search(r"<(?:script|meta|video)\b", html, re.I):
        return "empty response body"
    return ""


def _public_check_detail(
    url: str, *, client: Any | None = None, expected_author: str = "", stop_on_refusal: bool = False,
) -> tuple[bool, str]:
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
            if stop_on_refusal and (reason := _public_refusal(r.text)):
                return False, reason
            if "/accounts/login" in str(r.url):
                return False, "redirected to login"
            owner = re.search(r'<meta property="instapp:owner_user_id" content="(\d+)"', r.text)
            if expected_author and owner and owner[1] != expected_author:
                return False, "different post author"
            og = re.findall(r'<meta property="og:(?:url|type|video|image)" content="([^"]*)"', r.text)
            if any(code in v for v in og) or ('property="og:video' in r.text and code in r.text):
                return True, "og tags present"
            if stop_on_refusal:
                return False, "post metadata unreadable"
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
            if stop_on_refusal and (reason := _public_refusal(r.text)):
                return False, reason
            if "consent.youtube.com" in str(r.url):
                return False, "consent wall"
            st = re.search(r'"playabilityStatus":\{"status":"(\w+)"', r.text)
            if st and st.group(1) == "LOGIN_REQUIRED" and re.search(
                    r'"playabilityStatus":\{"status":"LOGIN_REQUIRED","reason":"[^"]{0,40}not a bot', r.text):
                if stop_on_refusal:
                    return False, "playabilityStatus LOGIN_REQUIRED (bot check)"
                # YouTube doubts this visitor, not the video (a private one gives another reason). Its public embed
                # lookup answers 200 only for a video people can open, 401, 403 or 404 for a private or missing one.
                e = c.get(f"https://www.youtube.com/oembed?format=json&url=https://www.youtube.com/watch?v={vid}")
                return e.status_code == 200, f"playabilityStatus LOGIN_REQUIRED (bot check), embed lookup {e.status_code}"
            if st:
                return (st.group(1) == "OK"), f"playabilityStatus {st.group(1)}"
            return False, "playabilityStatus unreadable" if stop_on_refusal else "no playabilityStatus found"
        if host.endswith("tiktok.com"):
            m = re.fullmatch(r"/@([A-Za-z0-9._]+)/video/(\d+)/?", p.path)
            if not m:
                return False, "not a tiktok video url"
            vid = m.group(2)
            c = client or httpx.Client(timeout=25, follow_redirects=True, headers={"User-Agent": _BROWSER_UA})
            r = c.get(url)
            if r.status_code != 200:
                return False, f"http {r.status_code}"
            if stop_on_refusal and (reason := _public_refusal(r.text)):
                return False, reason
            if "/login" in str(r.url):
                return False, "redirected to login"
            return _tiktok_public_check(r.text, vid, expected_author)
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


def _drop_masked_tags(text: str, keep_tags: set[str], keep_exact: tuple[str, ...]) -> str:
    """MW6: a hashtag in the text with a masked word is taken out whole, unless the campaign asks for it."""
    def swap(m: re.Match[str]) -> str:
        tag = m[0].strip()
        return m[0] if tag.lower() in keep_tags or not mild_words.has_masked_word(tag, keep_exact=keep_exact) else ""

    return re.sub(r"[ \t]*(?<![\w&/#])#\w+", swap, text or "").strip()


def handed_text(
    platform: str, caption: str, hashtags: list[str], exact: tuple[str, str] | None, *,
    keep_exact: tuple[str, ...] = (), mask: bool = True,
) -> tuple[str, str]:
    """(caption or description, title) as the site gets them: the exact pair as it is, else the bot's text cleaned up."""
    if exact:
        return exact
    keep_tags = {k.lower() for k in keep_exact if k.startswith("#")}
    if mask:
        caption = _drop_masked_tags(caption, keep_tags, keep_exact)
    safe_tags = [
        t for t in (hashtags or [])
        if not mask or t.lower() in keep_tags or not mild_words.has_masked_word(t, keep_exact=keep_exact)
    ]
    if platform == "youtube":
        full, title = captions.youtube_description(caption, safe_tags), captions.youtube_title(caption)
    elif platform == "tiktok":
        full, title = captions.build_caption(caption, safe_tags, max_len=10**9), captions.youtube_title(caption)
    else:
        full, title = captions.build_caption(caption, safe_tags), captions.youtube_title(caption)
    if mask:
        full = mild_words.mask_text(full, keep_exact=keep_exact)
        title = mild_words.mask_text(title, keep_exact=keep_exact)
    return full, title


def _clip_title(text: str | None, campaign: Campaign) -> str:
    """A title stored with the clip as YouTube can carry it, or "" when it is empty, only names the campaign, or has no
    whole sentence within the limit."""
    from autoclip.post.lines import whole_title

    line = re.sub(r"#\w+|[<>]", "", text or "")
    words = lambda s: re.findall(r"\w+", str(s or "").lower())  # noqa: E731
    return "" if words(line) == words(campaign.title) else whole_title(line, captions.YT_TITLE_MAX)


def paid_text(platform: str, caption: str, hashtags: list[str], exact: tuple[str, str] | None,
              campaign: Campaign, rules_text: str = "", *, clip: ClipRecord | None = None) -> tuple[str, str]:
    """The final text before posting a paying campaign, including older rendered clips. On YouTube the title written for
    this `clip` is used first, and the campaign's name only when nothing else is left (YN1, YN2)."""
    if exact:
        return exact
    if clip is not None and not adtext.paid(campaign):  # a warm-up keeps its own title (YN4)
        clip = None
    keep = adtext.keep_exact_of(campaign, platform, rules_text)
    disc_tags = adtext.accepted_tags(campaign)
    req_tags = {"#" + t.strip().lstrip("#").lower() for t in campaign.required_tags or []}
    body = _drop_masked_tags(adtext.strip_tags(caption, campaign), req_tags, keep)
    body = mild_words.mask_text(body, keep_exact=keep)
    if adtext.forbids_extra(campaign, rules_text):
        allowed = req_tags | {t.lower() for t in adtext.campaign_tags(campaign)}
        topical = [t for t in captions.clean_tags(hashtags) if t.lower() not in disc_tags and t.lower() in allowed]
    else:
        topical = [
            t for t in captions.clean_tags(hashtags)
            if t.lower() not in disc_tags and (t.lower() in req_tags or not mild_words.has_masked_word(t, keep_exact=keep))
        ]
    full, title = handed_text(platform, body, topical, None, keep_exact=keep)
    if platform == "youtube" and (written := _clip_title(clip and clip.checked_title, campaign)):
        title = written
    elif platform == "youtube" and str(campaign.kind or "").lower() != "music":
        from autoclip import clip as clipmod
        from autoclip.post.lines import whole_title

        first = re.sub(r"#\w+", "", body.split("\n", 1)[0]).replace("<", "").replace(">", "").strip()
        intact = whole_title(first, captions.YT_TITLE_MAX)
        if intact != first or (clip and not first):
            title = intact or _clip_title(clip and clip.title, campaign) or clipmod._title(first, campaign)
    full = adtext.generated_text(full, campaign, platform, rules_text)
    title = mild_words.mask_text(title, keep_exact=keep)
    max_len = captions.YT_DESC_MAX if platform == "youtube" else captions.IG_CAPTION_MAX
    return full[:max_len].rstrip(), title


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


def _event(conn: sqlite3.Connection, cfg: Any, account_id: str, kind: str, detail: str, *, platform: str = "") -> None:
    try:
        from autoclip import db

        db.record_event(conn, account_id, kind, detail[:500])
    except Exception:
        conn.execute(
            "INSERT INTO account_events(account_id,ts,kind,detail) VALUES(?,?,?,?)", (account_id, _now_iso(), kind, detail[:500])
        )
        conn.commit()
    sentence = B.plain_block_sentence(platform, kind, detail) if platform else detail[:200]
    _log(cfg, "warn", f"account event {kind}", account_id=account_id, platform=platform or None,
         detail=sentence, reason=detail[:200], notify_owner=True)


PAID_PROMOTION_PREFIX = "adlabel:youtube:"  # kv per idempotency key: pending or confirmed
HANDED_PREFIX = "handed_text:"  # kv prefix: [caption, title] a post handed to the site, per idempotency key
NO_CHANNEL_ID = "account {account} has no channel_id in accounts.yaml: no upload without a channel to check against"
NO_TIKTOK_HANDLE = "wrong tiktok handle: account {account} has no handle in accounts.yaml: no upload without a handle to check against"


def read_handed_text(conn: sqlite3.Connection, key: str) -> tuple[str, str] | None:
    """Saved caption and title from a post attempt."""
    from autoclip import db

    raw = db.kv_get(conn, f"{HANDED_PREFIX}{key}")
    if raw is not None:
        try:
            pair = json.loads(raw)
            if isinstance(pair, list) and len(pair) == 2 and all(isinstance(text, str) for text in pair):
                return pair[0], pair[1]
        except ValueError:
            pass
    return None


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
    row = _get_row(conn, idempotency_key)
    if row is None:
        return PostResult(status="failed_safe", error="no posts row for this idempotency key")
    if row["status"] != "unknown":
        return _row_result(row)
    account = cfg.account(row["account_id"])
    if account is None:
        return PostResult(status="unknown", error="account no longer in accounts.yaml", evidence_dir=row["evidence_dir"])
    platform = row["platform"]
    full, title = read_handed_text(conn, idempotency_key) or handed_text(platform, caption, hashtags, _exact(conn, row))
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
        from autoclip import warmup as warmupmod
        from . import youtube

        # a warm-up's copyright notice stays in the row, beside any other note, until the loop has acted on it
        row = _get_row(conn, key)
        notice = next((e for e in (prior_error, row["error"]) if youtube.copyright_notice(e) or warmupmod.stored_verdict(e)), None)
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
    from autoclip import approval_policy, approvals, campaignstatus, compliance, db, exactcaption

    cfg = cfg.with_current_accounts() if hasattr(cfg, "with_current_accounts") else cfg
    platform = (platform or "").lower()
    if cfg.pause_file.exists():
        return PostResult("failed_safe", error=f"{POSTING_STOPPED}PAUSE file present, not acting")

    account = cfg.account(account_id)
    if account is None or not account.active:
        return PostResult("failed_safe", error=f"{POSTING_STOPPED}unknown or inactive account {account_id!r}")
    if not getattr(account, "posting", True):
        return PostResult("failed_safe", error=f"{POSTING_STOPPED}posting is off for account {account_id!r}")
    from autoclip import other_computer

    remote_conflict = other_computer.conflict_for_account(cfg, account)
    if remote_conflict is not None:
        return PostResult("failed_safe", error=f"{POSTING_STOPPED}{remote_conflict['reason']}")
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
            return PostResult("failed_safe", error=f"{POSTING_STOPPED}wrong account signed in for {account_id!r}")
        existing = _get_row(conn, idempotency_key)
        if existing is not None:
            if existing["status"] == "published":
                return _row_result(existing)
            if existing["status"] == "unknown":
                # Never upload again. Look at the profile instead.
                return recheck_unknown(cfg, conn, idempotency_key, caption=caption, hashtags=hashtags)

        linked_clips = conn.execute(
            "SELECT id, campaign_id, path FROM clips WHERE path IN (?, ?) OR id=?",
            (str(video_path), str(Path(video_path).expanduser().resolve()),
             existing["clip_id"] if existing else idempotency_key.rpartition(":")[0]),
        ).fetchall()
        for linked in linked_clips:
            campaign = db.get_campaign(conn, linked["campaign_id"])
            clip = db.get_clip(conn, linked["id"])
            if campaign:
                from autoclip import loop as _loop
                _rules = _loop._extra_rules(conn, campaign)
                if reason := approval_policy.clip_manual_reason(conn, campaign, _rules, platform=platform):
                    return PostResult("failed_safe", error=reason)
            if campaign and clip and not approvals.allowed(
                conn, clip, campaign, account, datetime.now(timezone.utc), verify_file=True,
            ):
                return PostResult("failed_safe", error="This clip needs approval in Ready for you.")
            if campaign and clip and approvals.review(conn, clip.id):
                expected, _ = approvals.caption(conn, clip, campaign, account)
                from autoclip import loop
                rules = loop._extra_rules(conn, campaign)
                campaign = loop.with_rules(conn, campaign, platform)
                incoming, _ = paid_text(platform, caption, hashtags, exactcaption.get(conn, clip.id), campaign, rules)
                if expected != incoming or Path(video_path).resolve() != Path(clip.path).resolve():
                    return PostResult("failed_safe", error="The approved video or caption changed.")

        until, _half = pacing.block_state(conn, cfg, account_id)
        if until is not None and until > pacing.now_naive(cfg):
            return PostResult("failed_safe", error=f"{POSTING_STOPPED}account stopped until {until:%Y-%m-%d %H:%M} local (block or challenge)")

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
        is_warmup = bool(existing and conn.execute("SELECT 1 FROM warmups WHERE clip_id=?",
                                                   (existing["clip_id"],)).fetchone())
        camp = None
        is_unpaid = False
        if existing and existing["clip_id"] and not is_warmup:
            row = conn.execute("SELECT campaign_id FROM clips WHERE id=?", (existing["clip_id"],)).fetchone()
            if row:
                from autoclip import unpaid as unpaid_mod

                is_unpaid = row["campaign_id"] == unpaid_mod.CAMPAIGN_ID
                camp = db.get_campaign(conn, row["campaign_id"])
        brief_proof = ""
        if clipsterbrief.applies(camp):
            clip = db.get_clip(conn, existing["clip_id"])
            if why := clipsterbrief.fresh_clip_problem(conn, cfg, camp, clip, platform):
                return PostResult("failed_safe", error=why)
        paid = False if is_warmup else adtext.paid(camp)
        rules = ""
        warmup_credit = ""
        if is_warmup and existing is not None and existing["clip_id"]:
            from autoclip import warmup as warmupmod

            if problem := warmupmod.source_problem(conn, cfg, account, existing["clip_id"]):
                return PostResult("failed_safe", error=problem)
            clip = db.get_clip(conn, existing["clip_id"])
            stored_text = (clip.caption_text or "", clip.title or "", *(clip.hashtags or [])) if clip else ()
            if any(adtext.holds_tag(text) for text in (caption, *(hashtags or []), *stored_text)):
                return PostResult("failed_safe", error="warm-up clip must not carry a paid ad label")
            warmup_credit = warmupmod.cc_credit_for(conn, existing["clip_id"])
        if paid:
            from autoclip import loop

            rules = loop._extra_rules(conn, camp)
            camp = loop.with_rules(conn, camp, platform)
            full_caption, title = paid_text(platform, caption, hashtags, exact, camp, rules,
                                            clip=db.get_clip(conn, existing["clip_id"]))
            why = adtext.posting_problem(full_caption, camp, platform, rules)
            missing = compliance.missing_required(camp, full_caption)
            if why or missing:
                error = why or adtext.REFUSED + "; ".join(missing)
                _log(cfg, "warn", "paid caption held", key=idempotency_key, error=error)
                return PostResult("failed_safe", error=error)
        else:
            keep = (warmup_credit,) if warmup_credit else ()
            full_caption, title = handed_text(platform, caption, hashtags, exact, keep_exact=keep, mask=not is_unpaid)
        if is_warmup:
            if adtext.holds_tag(full_caption) or adtext.holds_tag(title):
                return PostResult("failed_safe", error="warm-up clip must not carry a paid ad label")
            if problem := warmupmod.cc_credit_problem(conn, existing["clip_id"], full_caption):
                return PostResult("failed_safe", error=problem)
        if clipsterbrief.applies(camp):
            from autoclip import briefjudge, loop

            current_camp = db.get_campaign(conn, camp.id) or camp
            if not rules:
                rules = loop._extra_rules(conn, current_camp)
            if why := clipsterbrief.caption_problem(current_camp, rules, full_caption):
                return PostResult("failed_safe", error=why)
            if why := clipsterbrief.account_limit_problem(conn, current_camp, rules, account_id, platform=platform):
                return PostResult("failed_safe", error=why)
            rows = briefjudge.guidance(loop.campaign_checklist(conn, current_camp), platform)
            clip_ev = loop._stored_evidence(clip)
            if sha != clip_ev.get("clip_sha256"):
                return PostResult("failed_safe", error="The upload file does not match its Clipster brief evidence.")
            used = briefjudge.earlier_posts(conn, clip.id, idempotency_key)
            if used or briefjudge.proof_problem(rows, clip_ev, full_caption, title, platform):
                brief_proof, why = briefjudge.review(
                    cfg, rows, video, sha, full_caption, title, clip_ev.get("source_origin_url", ""), platform,
                    earlier_posts=used,
                )
                if why:
                    return PostResult("failed_safe", error=why)
            else:
                brief_proof = (clip_ev.get("clipster_review") or {}).get(platform, "")
        if camp is not None:
            if not rules:
                from autoclip import loop

                rules = loop._extra_rules(conn, camp)
            recorded_hook = ""
            try:
                ev_path = video.with_suffix(".evidence.json")
                if ev_path.is_file():
                    ev_data = json.loads(ev_path.read_text(encoding="utf-8"))
                    if isinstance(ev_data, dict):
                        recorded_hook = str(ev_data.get("hook_overlay_text") or "")
            except Exception:  # noqa: BLE001
                recorded_hook = ""
            if hook_why := requirements.hook_text_problem(recorded_hook, camp, rules):
                _log(cfg, "warn", "required hook held", key=idempotency_key, error=hook_why)
                return PostResult("failed_safe", error=hook_why)
        if platform == "youtube" and not title:
            return PostResult("failed_safe", error="empty YouTube title (caption has no first line)")
        if platform == "tiktok":
            from . import tiktok

            try:
                tiktok.check_caption_length(full_caption)
            except StepError as e:
                return PostResult("failed_safe", error=str(e)[:500])

        evidence = cfg.home / "evidence" / platform / _safe(account_id) / (
            f"{_safe(idempotency_key)}-{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:8]}"
        )
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            current_row = _get_row(conn, idempotency_key)
            if current_row is not None and current_row["status"] in ("published", "unknown", "lost", "submitted"):
                return _row_result(current_row)
            if current_row is not None and current_row["posted_at"]:
                return PostResult("unknown", error="A publish click may already have happened.")
            if current_row is not None and (
                current_row["account_id"] != account_id or current_row["platform"] != platform
            ):
                return PostResult("failed_safe", error="This post key belongs to a different account or platform.")
            if current_row != existing:
                return PostResult("failed_safe", error=f"{POSTING_STOPPED}The post claim changed.")
            evidence.mkdir(parents=True, exist_ok=True)
            conn.execute(
                "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,evidence_dir,error) "
                "VALUES(NULL,?,?,?,?,?,?) "
                "ON CONFLICT(idempotency_key) DO UPDATE SET status=excluded.status, "
                "evidence_dir=excluded.evidence_dir, error=excluded.error",
                (account_id, platform, idempotency_key, "pending", str(evidence), IN_PROGRESS),
            )
            db.kv_set(conn, f"{HANDED_PREFIX}{idempotency_key}", json.dumps([full_caption, title]), commit=False)

        def finish_failure(error: str, *, uncertain: bool = False) -> PostResult:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = _get_row(conn, idempotency_key)
                if row is None or row["evidence_dir"] != str(evidence) or row["status"] in ("published", "lost", "submitted"):
                    return _row_result(row) if row is not None else PostResult("failed_safe", error=error)
                status = "unknown" if uncertain or row["status"] == "unknown" else "failed_safe"
                if status == "failed_safe":
                    conn.execute(
                        "UPDATE posts SET status=?, error=?, like_fx_timing=NULL WHERE idempotency_key=?",
                        (status, error[:500], idempotency_key),
                    )
                else:
                    conn.execute(
                        "UPDATE posts SET status=?, error=? WHERE idempotency_key=?",
                        (status, error[:500], idempotency_key),
                    )
            return PostResult(status, evidence_dir=str(evidence), error=error[:500])

        def promotion_result(checked: bool) -> None:
            db.kv_set(conn, f"{PAID_PROMOTION_PREFIX}{idempotency_key}", "confirmed" if checked else "pending")
            if not checked:
                _log(cfg, "warn", "YouTube paid promotion could not be verified, queued for backfill", key=idempotency_key,
                     text_disclosure=adtext.holds_tag(full_caption))

        if paid and platform == "youtube":
            db.kv_set(conn, f"{PAID_PROMOTION_PREFIX}{idempotency_key}", "pending")

        def mark_unknown() -> None:
            if is_warmup:  # an upload takes a while: the day may be over, or warm-ups stopped, since it was picked
                from autoclip import warmup

                current = cfg.with_current_accounts() if hasattr(cfg, "with_current_accounts") else cfg
                # The limits as they are now: they may have been changed while the video was uploading (PSR6).
                clip_ref = existing["clip_id"] if existing is not None else None
                if why := warmup.not_due(conn, current, current.account(account_id) or account, clip_id=clip_ref):
                    raise StepError(f"{warmup.NOT_DUE} {why}")
            if camp is not None and re.sub(r"[^a-z0-9]", "", camp.source.lower()) == "contentrewards":
                why = campaignstatus.check_posting_intake(conn, cfg, camp, datetime.now(timezone.utc), at_publish=True)
                if why:
                    raise StepError(f"{campaignstatus.PUBLISH_HELD}{why}")
            # Serialize the check and the durable click marker with SQLite controls such as Hold.
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                current = cfg.with_current_accounts() if hasattr(cfg, "with_current_accounts") else cfg
                live = current.account(account_id)
                until, _half = pacing.block_state(conn, current, account_id)
                row = _get_row(conn, idempotency_key)
                reason = None
                if live is None or not live.active or not live.posting:
                    reason = "Posting is off for this account."
                elif (live.platform, live.profile_dir, live.handle, live.channel_id) != (
                    account.platform, account.profile_dir, account.handle, account.channel_id
                ) or db.account_wrong_account(conn, account_id):
                    reason = "The posting account changed."
                elif until is not None and until > pacing.now_naive(current):
                    reason = "This account is paused."
                elif row is None or row["status"] != "pending" or row["evidence_dir"] != str(evidence):
                    reason = "This post is no longer queued."
                elif row["clip_id"]:
                    if db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{row['clip_id']}") is not None:
                        reason = "This clip is held."
                    elif not db.clip_reserved_for(conn, row["clip_id"], account_id):
                        reason = "This clip is reserved for a different account."
                if not reason:
                    for linked in linked_clips:
                        current_clip = db.get_clip(conn, linked["id"])
                        current_campaign = db.get_campaign(conn, current_clip.campaign_id) if current_clip else None
                        if current_campaign and not approvals.allowed(
                            conn, current_clip, current_campaign, live, datetime.now(timezone.utc), verify_file=True,
                        ):
                            reason = "The marketplace mode or clip approval changed."
                            break
                if current.pause_file.exists():
                    reason = "The bot is paused."
                if not reason and camp is not None:
                    from .. import joinpolicy as _joinpolicy
                    current_camp = db.get_campaign(conn, camp.id) or camp
                    live_rules = loop._extra_rules(conn, current_camp)
                    if blocked := _joinpolicy.block(conn, current_camp, live_rules):
                        reason = blocked
                if not reason and is_warmup and live is not None:
                    from autoclip import warmup

                    if why := warmup.not_due(conn, current, live, clip_id=row["clip_id"] if row is not None else None):
                        raise StepError(f"{warmup.NOT_DUE} {why}")
                if not reason and clipsterbrief.applies(camp):
                    current_camp = db.get_campaign(conn, camp.id)
                    live_rules = loop._extra_rules(conn, current_camp)
                    if clipsterbrief.revision(current_camp, live_rules) != clip_ev.get("clipster_brief_revision"):
                        reason = "The Clipster brief changed during upload."
                    elif blocked := loop.campaign_block(conn, current_camp):
                        reason = blocked
                    else:
                        latest_rows = briefjudge.guidance(loop.campaign_checklist(conn, current_camp), platform)
                        checked = {**clip_ev, "clipster_review": {platform: brief_proof}}
                        reason = briefjudge.proof_problem(latest_rows, checked, full_caption, title, platform)
                        if not reason:
                            reason = clipsterbrief.account_limit_problem(
                                conn, current_camp, live_rules, account_id, platform=platform,
                            )
                if reason:
                    raise StepError(f"{POSTING_STOPPED}{reason}")
                conn.execute(
                    "UPDATE posts SET status='unknown', posted_at=?, error=? WHERE idempotency_key=?",
                    (_now_iso(), "Publish may have been clicked. Outcome not yet confirmed.", idempotency_key),
                )
                if brief_proof:
                    db.kv_set(conn, f"clipster_post_review:{idempotency_key}", brief_proof, commit=False)
                db.kv_set(conn, f"posted_sha_by:{platform}:{sha}", idempotency_key, commit=False)
                db.kv_set(conn, kv_key, account_id, commit=False)

        upload_video = video
        if platform in ("instagram", "youtube"):
            from autoclip import likefx

            upload_video = likefx.prepare_for_post(
                conn,
                cfg,
                video_path=video,
                platform=platform,
                idempotency_key=idempotency_key,
                clip_id=existing["clip_id"] if existing is not None else None,
                campaign=camp,
                rules_text=rules,
                paid=paid,
                is_warmup=is_warmup,
                is_unpaid=is_unpaid,
            )

        _log(cfg, "info", "post start", key=idempotency_key, platform=platform, account=account_id)
        try:
            with B.browser_locks(cfg.home, account_id):
                with B.open_profile(account.profile_dir, proxy=account.proxy, cfg=cfg) as (ctx, page):
                    fallback_kwargs: dict[str, Any] = {}
                    if is_warmup and platform in ("instagram", "tiktok"):
                        from autoclip import warmup as warmupmod

                        clip_ref = existing["clip_id"] if existing is not None else None
                        fb_why = warmupmod.fallback_copyright_problem(conn, cfg, clip_ref)
                        fallback_kwargs = {
                            "require_copyright_check": True,
                            "copyright_fallback_ok": fb_why is None,
                            "copyright_fallback_reason": fb_why or "",
                        }
                    if platform == "instagram":
                        identity_key = db.instagram_identity_key(account_id, account.handle)
                        with instagram.account_identity(
                            db.kv_get(conn, identity_key), lambda user_id: db.kv_set(conn, identity_key, user_id),
                        ):
                            outcome = instagram.upload_reel(
                                ctx, page, video=upload_video, caption=full_caption, cover=cover, expected_handle=account.handle,
                                evidence_dir=evidence, mark_unknown=mark_unknown, **({"exact": True} if exact else {}),
                                **fallback_kwargs,
                            )
                    elif platform == "tiktok":
                        from . import tiktok

                        # A caller can add the label, never take it off a paid campaign clip.
                        is_paid = not is_warmup and (_is_paid_clip(conn, idempotency_key, is_warmup) or bool(paid_content))
                        disc = "" if is_warmup else (disclosure if disclosure is not None else str((account.raw or {}).get("disclosure") or ""))
                        outcome = tiktok.upload_video(
                            ctx, page, video_path=video, caption=full_caption, expected_handle=account.handle,
                            is_paid=is_paid, disclosure=disc, evidence_dir=evidence, mark_unknown=mark_unknown,
                            known=_claimed(conn, platform, idempotency_key),
                            **fallback_kwargs,
                        )
                    else:
                        from . import youtube

                        outcome = youtube.upload_short(
                            ctx, page, video=upload_video, title=title, description=full_caption, cover=cover,
                            evidence_dir=evidence, mark_unknown=mark_unknown,
                            altered_content=bool((account.raw or {}).get("altered_content", False)),
                            expected_channel_id=account.channel_id, known=_claimed(conn, platform, idempotency_key),
                            **({"clean_checks_only": True} if is_warmup else {}),
                            **({"paid_promotion": promotion_result} if paid else {}),
                        )
        except BlockedError as e:
            _event(conn, cfg, account_id, e.kind, e.detail, platform=platform)
            return finish_failure(f"blocked: {e.kind}: {e.detail}")
        except ShareUnknown as e:
            if isinstance(e.cause, BlockedError):
                _event(conn, cfg, account_id, e.cause.kind, f"after share: {e.cause.detail}", platform=platform)
            _log(cfg, "error", "share outcome unknown", key=idempotency_key, error=str(e)[:300])
            return finish_failure(str(e), uncertain=True)
        except B.ProfileBusy as e:  # try later: loop.py does not count this against the account
            _log(cfg, "warn", "profile busy, will retry", key=idempotency_key, error=str(e)[:300])
            return finish_failure(f"profile busy: {e}")
        except LockBusy as e:
            return finish_failure(f"lock busy: {e}")
        except StepError as e:
            error = str(e) if str(e).startswith((campaignstatus.PUBLISH_HELD, POSTING_STOPPED, instagram.IDENTITY_REFUSED)) else f"step failed: {e}"
            return finish_failure(error)
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"[:500]
            result = finish_failure(msg)
            _log(cfg, "error", "post interrupted", key=idempotency_key, status=result.status, error=msg)
            return result

        problems = _problem_notes(outcome.notes)
        if is_warmup:
            from autoclip import warmup as warmupmod
            from . import youtube

            verdicts = {warmupmod.stored_verdict(n) for n in outcome.notes} - {""}
            if verdicts:  # judged on each note as the platform wrote it, and stored before the public look, which can die
                problems = youtube.tagged("strike" if "strike" in verdicts else "claim", problems)
                _update(conn, idempotency_key, error=problems)
        return _finish(cfg, conn, idempotency_key, platform, outcome.post_url, outcome.post_id, str(evidence),
                       prior_error=problems, notes=list(outcome.notes))
    finally:
        try:
            conn.close()
        except Exception:
            pass
