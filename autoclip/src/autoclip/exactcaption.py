"""Exact captions for paid clips (docs/INVARIANTS.md, EC1 to EC5, EC7): a caption and title checked by hand, stored for one
clip and published character for character. Kept in `kv`, which every database has had from the start, so old databases
and restored backups need no migration. A stored caption that no longer fits its campaign holds the clip; the bot's own
caption never takes its place."""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from dataclasses import replace
from typing import Iterator

from . import compliance, db, disclosure, unpaid
from .config import BANNED_HASHTAGS
from .types import Campaign, ClipRecord

KEY_PREFIX = "exact_caption:"
CHANGED = "the exact caption changed since this post was checked"  # tried again later, a fault of nobody
TOLD_PREFIX = "exact_caption_refused"  # kv prefix of the reasons the owner was already told, per clip


def get(conn: sqlite3.Connection, clip_id: str) -> tuple[str, str] | None:
    """(caption, title) as stored, or None."""
    raw = db.kv_get(conn, f"{KEY_PREFIX}{clip_id}")
    if raw is None:
        return None
    caption, title = json.loads(raw)
    return caption, title


def _text_problem(campaign: Campaign, caption: str) -> str | None:
    """What stops this caption for this campaign as both are now, or None. Checked at `set` and again before the post."""
    missing = compliance.missing_required(campaign, caption)
    if missing:
        return "; ".join(missing)
    missing_lines = [line for line in disclosure.mandatory_caption_lines(campaign) if not disclosure.has_sentence(caption, line)]
    if missing_lines:
        return f"missing mandatory caption sentence: {missing_lines[0]}"
    banned = sorted({t.lower() for t in re.findall(r"#\w+", caption)} & BANNED_HASHTAGS)
    if banned:
        return f"banned hashtag {', '.join(banned)}"
    return bracket_problem(campaign.platforms, caption)


def bracket_problem(platforms: list[str] | None, caption: str) -> str | None:
    """The text goes out as typed, so only what the site itself refuses counts: YouTube takes no < and >."""
    if (not platforms or "youtube" in platforms) and re.search(r"[<>]", caption):
        return "YouTube does not take < or > in the text"
    return None


def problem(conn: sqlite3.Connection, clip_id: str, campaign: Campaign) -> str | None:
    """Why the stored exact caption of this clip may not go out now; None when it may, or when there is none."""
    return pair_problem(campaign, get(conn, clip_id))


def pair_problem(campaign: Campaign, stored: tuple[str, str] | None) -> str | None:
    """`problem` for a pair already read."""
    return _text_problem(campaign, stored[0]) if stored else None


@contextmanager
def _one_step(conn: sqlite3.Connection) -> Iterator[None]:
    """One write transaction around a check and the write it allows: a post that starts in between is seen (R14)."""
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if own:
            conn.rollback()
        raise
    conn.commit()


def _open_clip(conn: sqlite3.Connection, clip_id: str) -> ClipRecord:
    """The clip, when no post of it is, or may be, live. Otherwise its text must stay: a later look for the post needs it."""
    from . import loop

    clip = db.get_clip(conn, clip_id)
    if clip is None:
        raise ValueError(f"no clip {clip_id!r}")
    status = conn.execute("SELECT status FROM clips WHERE id=?", (clip_id,)).fetchone()["status"]
    live = (*loop.CLIP_BLOCKING_STATUSES, "submitted")
    marks = ",".join("?" * len(live))
    if status in ("posting", "posted") or conn.execute(
            f"SELECT 1 FROM posts WHERE clip_id=? AND status IN ({marks}) LIMIT 1",
            (clip_id, *live)).fetchone():
        raise ValueError(f"clip {clip_id} is already posted, or a post of it is under way")
    return clip


def set(conn: sqlite3.Connection, clip_id: str, caption: str, title: str, *, platform: str = "") -> None:  # noqa: A001  (name fixed by the contract)
    """Store the exact caption and title of a paid clip, or raise ValueError with the reason and change nothing."""
    with _one_step(conn):
        _store(conn, clip_id, caption, title, platform=platform)
        _cancel_approval(conn, clip_id)


def checked(campaign: Campaign, caption: str, title: str) -> tuple[str, str]:
    """The caption and title as they would be stored, or ValueError with the reason."""
    from .post import captions

    caption = (caption or "").replace("\r\n", "\n").strip()
    title = (title or "").strip()
    if not caption or not title:
        raise ValueError("the caption is empty" if not caption else "the title is empty")
    if len(caption) > captions.IG_CAPTION_MAX:
        raise ValueError(f"the caption has {len(caption)} characters, at most {captions.IG_CAPTION_MAX} are allowed")
    if len(title) > captions.YT_TITLE_MAX:
        raise ValueError(f"the title has {len(title)} characters, at most {captions.YT_TITLE_MAX} are allowed")
    # the sites' text boxes drop or replace these, so they could not arrive as written
    if any(unicodedata.category(ch) in ("Cc", "Cs", "Zl", "Zp") and ch != "\n" for ch in caption):
        raise ValueError("the caption holds a control character (a tab, for example)")
    if re.search(r"[<>]", title) or any(unicodedata.category(ch) in ("Cc", "Cs", "Zl", "Zp") for ch in title):
        raise ValueError("the title holds a character YouTube does not take (< or >, a line break or a control character)")
    why = _text_problem(campaign, caption)
    if why:
        raise ValueError(why)
    return caption, title


def _store(conn: sqlite3.Connection, clip_id: str, caption: str, title: str, *, platform: str = "") -> None:
    from . import loop

    clip = _open_clip(conn, clip_id)
    if clip.campaign_id == unpaid.CAMPAIGN_ID:
        raise ValueError(f"clip {clip_id} is unpaid: its caption was fixed when it was added")
    campaign = db.get_campaign(conn, clip.campaign_id)
    if campaign is None:
        raise ValueError(f"clip {clip_id} has no campaign to check the caption against")
    campaign = loop.with_rules(conn, campaign, platform)
    caption, title = checked(campaign, caption, title)
    if platform and disclosure.paid(campaign):
        if reason := disclosure.posting_problem(caption, campaign, platform, loop._extra_rules(conn, campaign)):
            raise ValueError(reason)
    conn.executemany("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)", (
        (f"{TOLD_PREFIX}:{clip_id}", "[]"), (f"{KEY_PREFIX}{clip_id}", json.dumps([caption, title]))))


def _cancel_approval(conn: sqlite3.Connection, clip_id: str) -> None:
    from .approvals import review

    row = review(conn, clip_id)
    if row and row["state"] == "approved":
        conn.execute(
            "UPDATE clip_reviews SET state='waiting', fingerprint=NULL, file_sha256=NULL, note=? WHERE clip_id=?",
            ("Caption changed. Approve this clip again.", clip_id),
        )


def clear(conn: sqlite3.Connection, clip_id: str) -> None:
    """Remove the exact caption: the clip gets the bot's caption again. ValueError once a post is, or may be, live."""
    with _one_step(conn):
        if get(conn, clip_id) is None:
            return
        if db.get_clip(conn, clip_id) is not None:
            _open_clip(conn, clip_id)
        conn.execute("DELETE FROM kv WHERE key IN (?, ?)", (f"{KEY_PREFIX}{clip_id}", f"{TOLD_PREFIX}:{clip_id}"))


def as_posted(conn: sqlite3.Connection, clip: ClipRecord | None) -> ClipRecord | None:
    """The clip with the text its post carries, for the checks at submission. Unchanged without an exact caption."""
    stored = get(conn, clip.id) if clip is not None else None
    return replace(clip, caption_text=stored[0], hashtags=[], title=stored[1]) if stored else clip
