"""Durable per-clip review and person-led posting records."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import approval_policy as policy
from . import db, disclosure, exactcaption
from .config import iso, log_event
from .submit import window as submit_window

LIMIT = 5
LIFETIME = timedelta(hours=48)
UNDO_WINDOW = timedelta(minutes=10)
UPLOAD_URLS = {
    "youtube": "https://studio.youtube.com/",
    "instagram": "https://www.instagram.com/",
    "tiktok": "https://www.tiktok.com/tiktokstudio/upload",
}
MARKETPLACE_HOSTS = {
    "vyro": {"app.vyro.com", "vyro.com"},
    "clipping": {"clipping.net", "www.clipping.net"},
    "tryshoot": {"tryshoot.com", "www.tryshoot.com"},
    "promotefun": {"promote.fun", "www.promote.fun"},
}
SOCIAL_HOSTS = {
    "youtube": {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"},
    "instagram": {"instagram.com", "www.instagram.com"},
    "tiktok": {"tiktok.com", "www.tiktok.com", "m.tiktok.com"},
}


def _windows_parents() -> dict[int, tuple[int, str]]:
    """Every running process: its parent's id and its file name."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for step in (kernel.Process32FirstW, kernel.Process32NextW):
        step.argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
        step.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    snapshot = kernel.CreateToolhelp32Snapshot(0x2, 0)
    if snapshot in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    found: dict[int, tuple[int, str]] = {}
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            found[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile)
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return found


def _started_by(pid: int, running: dict[int, tuple[int, str]], in_venv: bool) -> str:
    """The lower-case name, without .exe, of the program that started process `pid`.

    On Windows the python.exe of a virtual environment is a small starter that runs the real Python as its
    child. So inside one, that single starter is skipped. No other process in between is ever skipped.
    """
    def name(process: int) -> str:
        return re.sub(r"\.exe$", "", running.get(process, (0, ""))[1].lower())

    parent = running.get(pid, (0, ""))[0]
    if in_venv and name(parent) in {"python", "pythonw"}:
        parent = running[parent][0]
    return name(parent)


def desktop_mark() -> bool:
    """Accept a mark from the native shell process, outside the generic CLI and chat bridge."""
    if os.environ.pop("AUTOCLIP_REVIEW_GESTURE", "") != "publikclip-review-v1":
        return False
    try:
        if os.name == "nt":
            name = _started_by(os.getpid(), _windows_parents(), sys.prefix != sys.base_prefix)
        else:
            parent = subprocess.check_output(
                ["/bin/ps", "-p", str(os.getppid()), "-o", "comm="], text=True, timeout=2
            )
            name = Path(parent.strip()).name.lower()
        return name in {"publikclip-app", "publikclip"}
    except (OSError, subprocess.SubprocessError):
        return False


def review(conn, clip_id):
    # Read-only connections can open a database from before the table was added.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='clip_reviews'").fetchone():
        return None
    return conn.execute("SELECT * FROM clip_reviews WHERE clip_id=?", (clip_id,)).fetchone()


def expiry(campaign, created_at):
    try:
        created = datetime.fromisoformat(created_at)
        created = created.replace(tzinfo=created.tzinfo or timezone.utc)
    except (TypeError, ValueError):
        created = datetime.now(timezone.utc)
    until = created + LIFETIME
    if campaign.ends_at:
        try:
            end = datetime.fromisoformat(campaign.ends_at)
            until = min(until, end.replace(tzinfo=end.tzinfo or timezone.utc))
        except ValueError:
            pass
    return iso(until)


def caption(conn, clip, campaign, account):
    from . import loop
    from .post import paid_text

    rules = loop._extra_rules(conn, campaign)
    campaign = loop.with_rules(conn, campaign, account.platform)
    exact = exactcaption.get(conn, clip.id)
    text, tags, title = loop._post_text(conn, clip, campaign, account.platform, account.niche, exact)
    full, post_title = paid_text(account.platform, text, tags, exact, campaign, rules, clip=clip)
    return full, post_title


def fingerprint(conn, clip, campaign, account):
    from . import loop

    path = Path(clip.path)
    stat = path.stat()
    rules = loop._extra_rules(conn, campaign)
    brief = campaign.to_dict()
    for key in ("fetched_at", "status", "score", "budget_spent", "intake_open", "creator_max_reached", "cr_held", "can_submit"):
        brief.pop(key, None)
    scores = brief.pop("score_factors", {}) or {}
    for key in ("inputs", "caption_guidance", "on_screen_text"):
        if key in scores:
            brief[key] = scores[key]
    value = [
        clip.id, str(path.resolve()), stat.st_size, stat.st_mtime_ns,
        account.id, account.platform, account.handle, getattr(account, "channel_id", None),
        str(getattr(account, "profile_dir", "")), caption(conn, clip, campaign, account),
        exactcaption.get(conn, clip.id), brief, rules,
    ]
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def file_sha256(path):
    with Path(path).open("rb") as video:
        return hashlib.file_digest(video, "sha256").hexdigest()


def allowed(conn, clip, campaign, account, now, *, verify_file=False):
    from . import loop

    if policy.clip_manual_reason(conn, campaign, loop._extra_rules(conn, campaign), platform=account.platform):
        return False
    pasted = policy.pasted_campaign(campaign)
    if pasted and loop.campaign_over(campaign, now, conn):
        return False
    if pasted and (campaign.status != "joined" or loop.campaign_block(conn, campaign, now)):
        return False
    if pasted and verify_file:
        from . import handcampaign

        if not handcampaign.has_brief_evidence(campaign, loop._stored_evidence(clip), loop._extra_rules(conn, campaign)):
            return False
    row = review(conn, clip.id)
    if row is None:
        return not pasted and policy.mode(conn, campaign.source) == policy.AUTO
    if (row["state"] != "approved" or row["account_id"] != account.id
            or row["expires_at"] <= iso(now) or not db.clip_reserved_for(conn, clip.id, account.id)):
        return False
    try:
        return (row["fingerprint"] == fingerprint(conn, clip, campaign, account)
                and (not verify_file or row["file_sha256"] == file_sha256(clip.path)))
    except OSError:
        return False


def needs_review(conn, campaign, platform):
    """Does a person decide or post for this campaign on this platform? Then its clips belong in Ready for you."""
    from . import loop

    return policy.mode(conn, campaign.source) == policy.ASK or bool(
        policy.clip_manual_reason(conn, campaign, loop._extra_rules(conn, campaign), platform=platform))


def count(conn, account, now):
    return conn.execute(
        "SELECT COUNT(*) FROM clip_reviews r JOIN clips c ON c.id=r.clip_id "
        "WHERE r.account_id=? AND c.status='ready' AND r.expires_at>? "
        "AND (r.state IN ('waiting','approved') OR (r.state='skipped' AND r.skipped_at>?))",
        (account, iso(now), iso(now - UNDO_WINDOW)),
    ).fetchone()[0]


def prepare(conn, cfg, now):
    """Move checked clips into the review list. Expired and excess files stay eligible for cleanup."""
    from . import loop

    active = cfg.active_accounts()
    platforms = {account.platform for account in active}
    ready = conn.execute(
        "SELECT c.id, c.campaign_id, c.created_at, r.expires_at, r.state, r.skipped_at "
        "FROM clips c LEFT JOIN clip_reviews r ON r.clip_id=c.id WHERE c.status='ready'"
    ).fetchall()
    if not ready:
        if db.kv_get(conn, "approval_notice") == "1":
            db.kv_set(conn, "approval_notice", "0")
        return
    candidates = {}
    for item in ready:
        camp = db.get_campaign(conn, item["campaign_id"])
        if not camp or (item["expires_at"] is None and not any(needs_review(conn, camp, p) for p in platforms)):
            continue
        until = item["expires_at"] or expiry(camp, item["created_at"])
        skipped_over = item["skipped_at"] and item["skipped_at"] <= iso(now - UNDO_WINDOW)
        over = until <= iso(now) or skipped_over or loop.campaign_over(camp, now, conn)
        if over and item["state"] is None and policy.mode(conn, camp.source) != policy.ASK:
            continue  # never offered, and the bot decides here: it stays as it is, like any clip of a stopped campaign
        if over:
            with conn:
                conn.execute("UPDATE clips SET status='excluded' WHERE id=? AND status='ready'", (item["id"],))
                conn.execute("UPDATE clip_reviews SET state='expired', note=? WHERE clip_id=?",
                             ("This clip expired.", item["id"]))
        elif item["state"] == "approved":
            row = review(conn, item["id"])
            acct = cfg.account(row["account_id"])
            clip = db.get_clip(conn, item["id"])
            if acct and clip and not allowed(conn, clip, camp, acct, now):
                with conn:
                    conn.execute(
                        "UPDATE clip_reviews SET state='waiting', fingerprint=NULL, file_sha256=NULL, note=? "
                        "WHERE clip_id=? AND state='approved' AND fingerprint=?",
                        ("The clip, account or campaign changed. Approve it again.", clip.id, row["fingerprint"]),
                    )
        elif item["state"] is None:
            candidates[item["id"]] = until

    for acct in active:
        free = LIMIT - count(conn, acct.id, now)
        if free <= 0 or not candidates:
            continue
        scanned, _ = loop.scan_clips(conn, acct, now, active_platforms=platforms, mark=False,
                                     hold_stopped=False, review_candidates=True)
        for _, clip, campaign in scanned:
            if clip.id not in candidates:
                continue
            text, tags, title = loop._post_text(conn, clip, campaign, acct.platform, acct.niche)
            campaign_problems, clip_problems = loop.last_check(conn, acct, clip, campaign, text, tags, title)
            if clip_problems or [why for why in campaign_problems if why != "must_use_provided_sound"]:
                continue
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if count(conn, acct.id, now) >= LIMIT:
                    break
                if not conn.execute("SELECT 1 FROM clips WHERE id=? AND status='ready'", (clip.id,)).fetchone():
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO clip_reviews(clip_id,account_id,expires_at) VALUES(?,?,?)",
                    (clip.id, acct.id, candidates[clip.id]),
                )
            candidates.pop(clip.id, None)
            free -= 1
            if not free:
                break

    visible = conn.execute(
        "SELECT COUNT(*) FROM clip_reviews r JOIN clips c ON c.id=r.clip_id "
        "WHERE c.status='ready' AND r.state='waiting' AND r.expires_at>?", (iso(now),)
    ).fetchone()[0]
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        notified = db.kv_get(conn, "approval_notice") == "1"
        if bool(visible) != notified:
            db.kv_set(conn, "approval_notice", "1" if visible else "0", commit=False)
    if visible and not notified:
        log_event(cfg, "approval", "info", "Clips are ready for you.", notify_owner=True)


def _campaign_page(campaign):
    if policy.pasted_campaign(campaign):
        from .handcampaign import page_url
        try:
            return page_url(policy.source_key(campaign.source), campaign.url)
        except ValueError:
            return ""
    parts = urlsplit(campaign.url)
    if (parts.scheme == "https" and parts.netloc.lower() in MARKETPLACE_HOSTS.get(policy.source_key(campaign.source), set())
            and parts.path.startswith("/campaigns/")):
        return campaign.url
    return ""


def _context(conn, cfg, clip_id):
    row = review(conn, clip_id)
    clip = db.get_clip(conn, clip_id)
    camp = db.get_campaign(conn, clip.campaign_id) if clip else None
    acct = cfg.account(row["account_id"]) if row else None
    if row is None or clip is None or camp is None or acct is None:
        raise ValueError("This clip or its account is no longer available.")
    return row, clip, camp, acct


def _card(conn, cfg, now, row):
    from . import loop, requirements
    from .post import pacing

    entry = row
    try:
        row, clip, camp, acct = _context(conn, cfg, row["clip_id"])
    except ValueError:
        return None
    post = conn.execute(
        "SELECT id, status, post_url, posted_at, verified_public FROM posts WHERE clip_id=? AND account_id=? "
        "AND status IN ('published','pending','unknown','lost') ORDER BY id DESC LIMIT 1", (clip.id, acct.id)
    ).fetchone()
    state, note = row["state"], entry["note"]
    recorded = bool(row["post_url"])
    if post and post["status"] == "published":
        state = "posted"
    elif post and post["status"] in {"unknown", "lost"}:
        state, note = "unknown", "Check the account for this post."
    elif post:
        state = "posting"
    elif row["expires_at"] <= iso(now) or (
        row["skipped_at"] and row["skipped_at"] <= iso(now - UNDO_WINDOW)
    ):
        state, note = "expired", "This clip expired."
    elif entry["clip_status"] != "ready" and state in {"waiting", "approved"}:
        state, note = "expired", "This clip is no longer eligible."
    text, title = caption(conn, clip, camp, acct)
    rules_txt = loop._extra_rules(conn, camp)
    ny_info = requirements.needs_you_instructions(camp, rules_txt, platform=acct.platform)
    manual_why = policy.clip_manual_reason(conn, camp, rules_txt, platform=acct.platform)
    manual = bool(manual_why)
    if ny_info["flag"] and not note:
        note = ny_info["flag"]
    wait_until = None
    revision = ""
    if state in {"waiting", "approved"}:
        try:
            revision = fingerprint(conn, clip, camp, acct)
        except OSError:
            state, note = "expired", "The clip file is missing."
    if state == "approved" and (revision != row["fingerprint"] or not db.clip_reserved_for(conn, clip.id, acct.id)):
        state, note = "waiting", "The clip, account or campaign changed. Approve it again."
    elif state == "approved":
        # review-list uses the bridge's in-memory copy, where pacing can initialize a plan safely.
        note = loop._machine_skip(conn, cfg, now) or loop.account_ready(conn, cfg, acct, now) or ""
        slot, _ = pacing.explain_next_slot(conn, cfg, acct.id, now)
        if slot and loop._aware(slot) > now:
            wait_until = iso(loop._aware(slot))
    cpm = camp.platform_rates_usd.get(acct.platform)
    if cpm is None:
        cpm = camp.cpm_by_platform.get(acct.platform)
    hand_in = {}
    if policy.pasted_campaign(camp):
        recorded = bool(post and post["status"] == "published" and post["post_url"] and post["verified_public"])
        handed_in = bool(post and conn.execute(
            "SELECT 1 FROM submissions WHERE post_id=? AND campaign_id=? "
            f"AND status IN {db.HANDED_IN_SQL}",
            (post["id"], camp.id),
        ).fetchone())
        hand_in = {"handed_in": handed_in, "hand_in_required": bool(
            recorded and not handed_in and _campaign_page(camp)
        )}
        if hand_in["hand_in_required"]:
            wmin = submit_window.window_minutes(camp.source)
            deadline = submit_window.hand_in_deadline(post, camp.source)
            secs_left = submit_window.hand_in_seconds_left(post, camp.source, now)
            expired_window = bool(deadline is not None and now > deadline)
            hand_in["hand_in_window_minutes"] = wmin
            hand_in["hand_in_deadline_at"] = iso(deadline) if deadline is not None else None
            hand_in["hand_in_seconds_left"] = secs_left
            hand_in["hand_in_expired"] = expired_window
            if expired_window and wmin:
                note = f"The {wmin}-minute hand-in window has passed."
            else:
                note = "Copy the public post link and hand it in on the campaign page."
    return {
        **hand_in, "id": clip.id, "state": state, "revision": revision, "note": note, "wait_until": wait_until,
        "video": clip.path if state in {"waiting", "approved"} else None,
        "caption": text, "title": title, "account": acct.handle or acct.id, "platform": acct.platform,
        "campaign": camp.title or camp.id, "marketplace": camp.source, "cpm": cpm, "min_views": camp.min_views,
        "max_payout": camp.max_payout_per_clip,
        "expires_at": row["expires_at"], "manual": manual, "recorded": recorded,
        "needs_you": ny_info["flag"] or None,
        "manual_steps": ny_info["steps"] if ny_info["flag"] else [],
        "upload_url": UPLOAD_URLS.get(acct.platform) if manual else None,
        "campaign_url": _campaign_page(camp) if manual or hand_in.get("hand_in_required") else None,
        "post_url": post["post_url"] if post else None, "posted_at": post["posted_at"] if post else None,
    }


def listing(conn, cfg, now):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='clip_reviews'").fetchone():
        return {"clips": [], "count": 0}
    active, history = [], []
    rows = conn.execute(
        "SELECT r.*, c.status AS clip_status FROM clip_reviews r JOIN clips c ON c.id=r.clip_id "
        "WHERE r.expires_at > ? OR EXISTS ("
        "SELECT 1 FROM campaigns h JOIN posts p ON p.clip_id=r.clip_id AND p.account_id=r.account_id "
        "WHERE h.id=c.campaign_id AND h.source IN ('promotefun','tryshoot','clipping') "
        "AND p.status='published' AND p.verified_public=1 AND p.post_url!='' "
        "AND NOT EXISTS (SELECT 1 FROM submissions s "
        f"WHERE s.post_id=p.id AND s.campaign_id=h.id AND s.status IN {db.HANDED_IN_SQL})) "
        "ORDER BY c.created_at DESC, r.clip_id",
        (iso(now - timedelta(days=1)),),
    )
    for row in rows:
        card = _card(conn, cfg, now, row)
        if card is None:
            continue
        if card["state"] in {"waiting", "approved", "posting"} or card.get("hand_in_required"):
            active.append(card)
        elif len(history) < 10:
            history.append(card)
    return {"clips": active + history, "count": sum(card["state"] == "waiting" for card in active)}


def _open(conn, cfg, now, clip_id):
    from . import loop

    row, clip, campaign, account = _context(conn, cfg, clip_id)
    status = conn.execute("SELECT status FROM clips WHERE id=?", (clip_id,)).fetchone()["status"]
    if (row["expires_at"] <= iso(now) or loop.campaign_over(campaign, now, conn) or status != "ready"
            or (policy.pasted_campaign(campaign) and campaign.status != "joined")):
        raise ValueError("This clip is no longer available.")
    return row, clip, campaign, account


def _checked_revision(conn, cfg, now, clip_id, revision):
    from . import loop, requirements

    row, clip, camp, acct = _open(conn, cfg, now, clip_id)
    if row["state"] not in {"waiting", "approved"} or not acct.active:
        raise ValueError("This clip is no longer available for approval.")
    if not db.clip_reserved_for(conn, clip.id, acct.id):
        raise ValueError("This clip is reserved for a different account.")
    current = fingerprint(conn, clip, camp, acct)
    if current != revision:
        raise ValueError("The clip, caption, account or campaign changed. Review it again.")
    brief = loop.with_rules(conn, camp, acct.platform)
    rules = loop._extra_rules(conn, brief)
    text, tags, title = loop._post_text(conn, clip, brief, acct.platform, acct.niche)
    full, _ = caption(conn, clip, camp, acct)
    campaign_problems, clip_problems = loop.last_check(conn, acct, clip, brief, text, tags, title)
    if policy.clip_manual_reason(conn, brief, rules, platform=acct.platform):
        # A person posts this clip in the phone app, where the campaign's sound can be attached.
        campaign_problems = [why for why in campaign_problems if why != "must_use_provided_sound"]
    problems = [
        loop.campaign_block(conn, camp, now),
        loop.campaign_paused(conn, camp, now),
        loop._exact_posting_problem(conn, brief, acct.platform, exactcaption.get(conn, clip.id)),
        disclosure.posting_problem(full, brief, acct.platform, rules),
        requirements.hook_text_problem(str(loop._stored_evidence(clip).get("hook_overlay_text") or ""), brief, rules),
        *campaign_problems, *clip_problems,
    ]
    if problem := next((why for why in problems if why), None):
        raise ValueError(problem)
    return row, clip, camp, acct


def approve(conn, cfg, now, clip_id, revision):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        _, clip, camp, acct = _checked_revision(conn, cfg, now, clip_id, revision)
        from . import loop
        rules_txt = loop._extra_rules(conn, camp)
        if reason := policy.clip_manual_reason(conn, camp, rules_txt, platform=acct.platform):
            raise ValueError(reason)
        conn.execute(
            "UPDATE clip_reviews SET state='approved', fingerprint=?, file_sha256=?, note='' WHERE clip_id=?",
            (revision, file_sha256(clip.path), clip.id),
        )
    return {"state": "approved"}


def skip_or_undo(conn, cfg, now, clip_id, undo):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row, _, _, _ = _open(conn, cfg, now, clip_id)
        if undo and (row["state"] != "skipped" or row["skipped_at"] <= iso(now - UNDO_WINDOW)):
            raise ValueError("This clip was not skipped.")
        if not undo and row["state"] not in {"waiting", "approved", "skipped"}:
            raise ValueError("This clip can no longer be skipped.")
        state = "waiting" if undo else "skipped"
        conn.execute(
            "UPDATE clip_reviews SET state=?, fingerprint=NULL, file_sha256=NULL, note=?, skipped_at=? WHERE clip_id=?",
            (state, "" if undo else "Clip skipped.", None if undo else row["skipped_at"] or iso(now), clip_id),
        )
    return {"state": state}


def manual_post(conn, cfg, now, clip_id, revision):
    _, clip, camp, acct = _checked_revision(conn, cfg, now, clip_id, revision)
    from . import loop, requirements
    rules_txt = loop._extra_rules(conn, camp)
    if not policy.clip_manual_reason(conn, camp, rules_txt, platform=acct.platform) or acct.platform not in UPLOAD_URLS:
        raise ValueError("This clip uses the Post and hand in button.")
    text, title = caption(conn, clip, camp, acct)
    ny_info = requirements.needs_you_instructions(camp, rules_txt, platform=acct.platform)
    return {
        "caption": text,
        "title": title,
        "video": clip.path,
        "upload_url": UPLOAD_URLS[acct.platform],
        "needs_you": ny_info["flag"] or None,
        "manual_steps": ny_info["steps"],
        "official_sounds": ny_info["official_sounds"],
        "required_comment": ny_info["required_comment"],
    }


def _post_identity(account, url):
    from .submit.sync_cr import normalize_post_key

    parts = urlsplit(url.strip())
    if parts.scheme != "https" or parts.netloc.lower() not in SOCIAL_HOSTS.get(account.platform, set()):
        raise ValueError("Paste a public post link for this platform.")
    key = normalize_post_key(account.platform, url)
    if key is None or key[0] != account.platform:
        raise ValueError("Paste the link to the video you posted.")
    platform, video_id = key
    handle = None
    if platform == "tiktok":
        match = re.fullmatch(r"/@([\w.]+)/video/(\d+)/?", parts.path)
        if not match:
            raise ValueError("Paste the full TikTok video link.")
        handle = match[1]
        canonical = f"https://www.tiktok.com/@{handle}/video/{video_id}"
    elif platform == "instagram":
        match = re.fullmatch(r"/(?:(?P<handle>[\w.]+)/)?(?P<kind>reel|reels|p)/[\w-]+/?", parts.path)
        if not match:
            raise ValueError("Paste the link to the Instagram post.")
        handle = match["handle"]
        kind = "p" if match["kind"] == "p" else "reel"
        canonical = f"https://www.instagram.com/{kind}/{video_id}/"
    else:
        if not re.fullmatch(r"[\w-]{11}", video_id, re.ASCII):
            raise ValueError("Paste the link to the video you posted.")
        canonical = f"https://www.youtube.com/shorts/{video_id}"
    if handle and handle.casefold() != account.handle.lstrip("@").casefold():
        raise ValueError("This post link belongs to a different account.")
    return key, canonical


def manual_record(conn, cfg, now, clip_id, revision, url):
    from . import post, submit

    row, _, camp, acct = _context(conn, cfg, clip_id)
    page = _campaign_page(camp)
    if not page:
        raise ValueError("The official campaign page is unavailable.")
    key, canonical = _post_identity(acct, url)
    if row["post_url"] == canonical:
        return _manual_record_result(conn, camp, clip_id, canonical, page)
    _checked_revision(conn, cfg, now, clip_id, revision)
    expected_author = ""
    if acct.platform == "instagram":
        expected_author = db.kv_get(conn, db.instagram_identity_key(acct.id, acct.handle)) or ""
    elif acct.platform == "tiktok":
        expected_author = acct.handle.lstrip("@")
    public, reason = post.public_check_detail(canonical, expected_author=expected_author)
    if reason == "different post author":
        raise ValueError("This post belongs to a different account.")
    if not public:
        raise ValueError("The post is not publicly visible yet. Try again when it opens signed out.")

    if acct.platform == "youtube":
        import httpx

        try:
            result = httpx.get("https://www.youtube.com/oembed", params={"url": canonical, "format": "json"}, timeout=8)
            author = urlsplit(result.json().get("author_url", "")).path.strip("/").split("/") if result.is_success else []
        except (httpx.HTTPError, ValueError):
            author = []
        expected = getattr(acct, "channel_id", "")
        if ((len(author) == 2 and author[0] == "channel" and expected and author[1] != expected)
                or (author and author[0].startswith("@") and acct.handle and
                    author[0].lstrip("@").casefold() != acct.handle.lstrip("@").casefold())):
            raise ValueError("This post belongs to a different YouTube account.")

    with submit._submission_claim(cfg, key), conn:
        conn.execute("BEGIN IMMEDIATE")
        _, clip, camp, acct = _checked_revision(conn, cfg, now, clip_id, revision)
        if submit._matching_posts(conn, canonical, key):
            raise ValueError("This post link is already recorded.")
        sha_key = f"posted_sha:{acct.platform}:{file_sha256(clip.path)}"
        if db.kv_get(conn, sha_key):
            raise ValueError("This clip file was already posted on this platform.")
        conn.execute(
            "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,post_id,verified_public,posted_at) "
            "VALUES(?,?,?,?,'published',?,?,1,?)",
            (clip.id, acct.id, acct.platform, f"{clip.id}:{acct.id}", canonical, key[1], iso(now)),
        )
        db.kv_set(conn, sha_key, acct.id, commit=False)
        db.kv_set(conn, f"{post.HANDED_PREFIX}{clip.id}:{acct.id}",
                  json.dumps(caption(conn, clip, camp, acct)), commit=False)
        conn.execute("UPDATE clips SET status='posted' WHERE id=?", (clip.id,))
        conn.execute("UPDATE clip_reviews SET state='posted', post_url=?, posted_at=? WHERE clip_id=?",
                     (canonical, iso(now), clip.id))
    return _manual_record_result(conn, camp, clip_id, canonical, page)


def _manual_record_result(conn, campaign, clip_id, url, page):
    result = {"state": "posted", "post_url": url, "campaign_url": page}
    if policy.pasted_campaign(campaign):
        recorded = conn.execute(
            "SELECT 1 FROM submissions s JOIN posts p ON p.id=s.post_id "
            "WHERE p.clip_id=? AND p.post_url=? AND s.campaign_id=? "
            f"AND s.status IN {db.HANDED_IN_SQL}",
            (clip_id, url, campaign.id),
        ).fetchone()
        result["hand_in_required"] = recorded is None
    return result
