"""Clips we post for no campaign and no pay, from footage whose licence allows it.

A clip like this has no campaign row, so the paid clip scan never sees it and the submit stage never sends it anywhere.
Its caption is posted word for word, because the credit, link and licence lines in it are what the licence asks for.
It still passes every check of the account (pace, caps, stops) and of the clip (visible layer, look-alike, repeated
hook, caption rules). `add` stores one; `pick` answers whether an account may post one now."""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from . import db
from .config import Account, Config, log_event
from .types import Campaign, ClipRecord

CAMPAIGN_ID = "unpaid"  # never a row in `campaigns`
STATUS = "unpaid"  # clips.status while waiting: not "ready", which is for paid clips
KEY_PREFIX = "unpaid_clip:"


def campaign(platform: str = "") -> Campaign:
    """Stand-in for the checks that want a campaign. Never stored."""
    return Campaign(id=CAMPAIGN_ID, source=CAMPAIGN_ID, url="", kind="music", platforms=[platform] if platform else [])


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _file_posted(conn: sqlite3.Connection, acct: Account, clip: ClipRecord, sha: str) -> bool:
    """The very same file is (or may be) live on this platform, whatever clip id or account it went out under."""
    from . import loop

    marks = ",".join("?" * len(loop.CLIP_BLOCKING_STATUSES))
    if conn.execute(f"SELECT 1 FROM posts p JOIN clips c ON c.id=p.clip_id WHERE c.campaign_id=? AND c.source_sha256=? "
                    f"AND p.platform=? AND p.status IN ({marks}) LIMIT 1",
                    (CAMPAIGN_ID, sha, acct.platform, *loop.CLIP_BLOCKING_STATUSES)).fetchone():
        return True
    # the poster's own notes, made at the share click; a try that then failed for certain does not count
    by = db.kv_get(conn, f"posted_sha:{acct.platform}:{sha}")
    if not by or by != acct.id:
        return bool(by)
    key = db.kv_get(conn, f"posted_sha_by:{acct.platform}:{sha}")
    if key:
        row = conn.execute("SELECT status FROM posts WHERE idempotency_key=?", (key,)).fetchone()
        return row is None or row["status"] in loop.CLIP_BLOCKING_STATUSES
    return conn.execute("SELECT 1 FROM posts WHERE clip_id=? LIMIT 1", (clip.id,)).fetchone() is None


def posted_files(conn: sqlite3.Connection, platform: str) -> dict[str, int | None]:
    """sha256 -> size (None when the file is gone) of the unpaid files that are, or may be, live on this platform."""
    from . import loop

    marks = ",".join("?" * len(loop.CLIP_BLOCKING_STATUSES))
    out: dict[str, int | None] = {}
    for r in conn.execute(f"SELECT c.source_sha256, c.path FROM posts p JOIN clips c ON c.id=p.clip_id WHERE c.campaign_id=? "
                          f"AND p.platform=? AND p.status IN ({marks})", (CAMPAIGN_ID, platform, *loop.CLIP_BLOCKING_STATUSES)):
        path = Path(str(r["path"] or ""))
        out[str(r["source_sha256"] or "")] = path.stat().st_size if path.is_file() else None
    return out


def same_file(path: Path, posted: dict[str, int | None]) -> bool:
    """The file is one of `posted`. It is read only when a size fits, because every slot looks at every paid clip."""
    sizes = set(posted.values())
    return bool(posted) and (None in sizes or path.stat().st_size in sizes) and _sha256(path) in posted


def entry(conn: sqlite3.Connection, clip_id: str) -> dict[str, Any] | None:
    try:
        d = json.loads(db.kv_get(conn, f"{KEY_PREFIX}{clip_id}") or "null")
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def text(conn: sqlite3.Connection, clip_id: str) -> tuple[str, list[str], str]:
    """(caption with its hashtags, hashtags, title) as stored: nothing is rewritten."""
    from .post.captions import clean_tags

    e = entry(conn, clip_id) or {}
    tags = clean_tags(list(e.get("hashtags") or []))
    caption = str(e.get("caption") or "").strip()
    return caption + ("\n\n" + " ".join(tags) if tags else ""), tags, str(e.get("title") or "")


def add(conn: sqlite3.Connection, cfg: Config, clip_id: str, file: Path, account_id: str, caption: str,
        hashtags: list[str], title: str, *, sha256: str, licence: str, layers: list[dict[str, Any]], duration_s: float,
        phash: str = "", before_paid: bool = False) -> ClipRecord:
    """Copy the file into the clips folder and store it for one account. `licence` is the licence line that has to be in
    the caption. `before_paid` puts it ahead of the account's paid clips; otherwise it fills a slot no paid clip can."""
    acct = cfg.account(account_id)
    if acct is None:
        raise ValueError(f"no account {account_id!r}")
    if not licence.strip() or licence.strip() not in caption:
        raise ValueError("the caption must carry the licence line")
    if db.get_clip(conn, clip_id) is not None:
        raise ValueError(f"clip {clip_id} exists")
    if _sha256(Path(file)) != sha256:
        raise ValueError("the file is not the one that was checked (sha256 differs)")
    target = Path(cfg.clips_dir) / CAMPAIGN_ID / f"{clip_id}.mp4"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(file, target)
    target.with_suffix(".evidence.json").write_text(
        json.dumps({"layers": layers, "licence": licence}, ensure_ascii=False, indent=1), encoding="utf-8")
    clip = ClipRecord(id=clip_id, campaign_id=CAMPAIGN_ID, source_sha256=sha256, path=str(target), duration_s=duration_s,
                      best_platform=acct.platform, phash=phash, caption_text=caption, hashtags=list(hashtags), title=title)
    db.kv_set(conn, f"{KEY_PREFIX}{clip_id}", json.dumps(
        {"account": account_id, "caption": caption, "hashtags": list(hashtags), "title": title, "sha256": sha256,
         "before_paid": before_paid}, ensure_ascii=False))
    db.save_clip(conn, clip, status=STATUS)
    return clip


def set_text(conn: sqlite3.Connection, clip_id: str, caption: str, title: str) -> None:
    """Replace the caption and title of a stored clip that is not posted, or raise ValueError and change nothing.
    The licence line stays in the caption. The first text is kept, so `clear_text` brings it back."""
    from . import exactcaption

    with exactcaption._one_step(conn):
        clip = exactcaption._open_clip(conn, clip_id)
        e = entry(conn, clip_id)
        if clip.campaign_id != CAMPAIGN_ID or e is None:
            raise ValueError(f"clip {clip_id} is not one of your own clips")
        caption, title = exactcaption.checked(campaign(clip.best_platform or ""), caption, title)
        try:
            licence = str(json.loads(Path(clip.path).with_suffix(".evidence.json").read_text(encoding="utf-8")).get("licence") or "").strip()
        except (OSError, ValueError, AttributeError):
            licence = ""
        if licence and licence not in caption:
            raise ValueError(f"the caption must keep this line: {licence}")
        first = e.get("first") or {k: e.get(k) for k in ("caption", "hashtags", "title")}
        _put_text(conn, clip_id, {**e, "caption": caption, "hashtags": [], "title": title, "first": first})


def clear_text(conn: sqlite3.Connection, clip_id: str) -> None:
    """Bring back the text the clip was added with. ValueError once a post is, or may be, live."""
    from . import exactcaption

    with exactcaption._one_step(conn):
        e = entry(conn, clip_id)
        exactcaption._open_clip(conn, clip_id)
        if e is None or not e.get("first"):
            return
        _put_text(conn, clip_id, {**{k: v for k, v in e.items() if k != "first"}, **e["first"]})


def _put_text(conn: sqlite3.Connection, clip_id: str, e: dict[str, Any]) -> None:
    from . import exactcaption

    exact = f"{exactcaption.KEY_PREFIX}{clip_id}"  # an edited text goes out character for character, title included
    if e.get("first"):
        conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)", (exact, json.dumps([e["caption"], e["title"]])))
    else:
        conn.execute("DELETE FROM kv WHERE key=?", (exact,))
    conn.executemany("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)", (
        (f"{KEY_PREFIX}{clip_id}", json.dumps(e, ensure_ascii=False)), (f"unpaid_refused:{clip_id}", "[]")))
    row = conn.execute("SELECT json FROM clips WHERE id=?", (clip_id,)).fetchone()
    body = {**json.loads(row["json"] or "{}"), "caption_text": e.get("caption") or "",
            "hashtags": list(e.get("hashtags") or []), "title": e.get("title") or ""}
    conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(body, sort_keys=True), clip_id))


def _refusal(conn: sqlite3.Connection, acct: Account, clip: ClipRecord, e: dict[str, Any]) -> str | None:
    from . import exactcaption, loop
    from .post import captions

    path = Path(clip.path)
    if not path.is_file():
        return "file missing"
    if int(db.kv_get(conn, f"post_attempts:{clip.id}:{acct.id}", "0") or 0) >= loop.MAX_FAILS:
        return "attempts used"
    marks = ",".join("?" * len(loop.CLIP_BLOCKING_STATUSES))
    if conn.execute(f"SELECT 1 FROM posts WHERE clip_id=? AND (posted_at IS NOT NULL OR status IN ({marks})) LIMIT 1",
                    (clip.id, *loop.CLIP_BLOCKING_STATUSES)).fetchone():
        return "already posted"
    if _file_posted(conn, acct, clip, str(e.get("sha256") or "")):
        return "the same file is already posted"
    if loop.originality_layers(clip) < 1:
        return "no information-adding layer"
    if clip.phash and any(loop._hamming(clip.phash, h) <= loop.PHASH_MAX_DISTANCE
                          for h, _sha, _segs in loop._posted_phashes(conn, acct.platform)):
        return "looks like a clip already posted"
    if loop._is_hook_repeat(clip, campaign(acct.platform), loop._posted_hooks(conn, acct.id)):
        return "hook already posted"
    caption, tags, title = text(conn, clip.id)
    typed = captions.youtube_description if acct.platform == "youtube" else captions.build_caption
    if not e.get("first") and typed(caption, tags) != caption:  # YouTube takes no < and >, so a link written as <https://...> would lose them
        return "the poster would change the caption"
    if e.get("first") and (why := exactcaption.bracket_problem([acct.platform], caption)):
        return why
    if acct.platform == "youtube" and not e.get("first") and not captions.youtube_title(caption):
        return "the first caption line gives no title"
    broken = loop.last_check(conn, acct, clip, campaign(acct.platform), caption, tags, title, watermark_ok=False)
    if any(broken):
        return "compliance: " + "; ".join(broken[0] + broken[1])
    if _sha256(path) != e.get("sha256"):
        return "file changed"
    return None


def fits(platform: str, caption: str, tags: list[str], *, first: bool = False) -> bool:
    """The poster would type this text on this platform as it stands, and YouTube gets a title from it."""
    from .post import captions

    if first:  # a text typed by hand goes out as it is
        from . import exactcaption

        return exactcaption.bracket_problem([platform], caption) is None
    typed = captions.youtube_description if platform == "youtube" else captions.build_caption
    return typed(caption, tags) == caption and (platform != "youtube" or bool(captions.youtube_title(caption)))


def fitted(platform: str, text: str) -> str | None:
    """`text` as the poster would type it, or None when nothing usable is left."""
    from .post import captions

    typed = captions.youtube_description if platform == "youtube" else captions.build_caption
    for _ in range(4):
        if text and fits(platform, text, []):
            return text
        text = typed(text, []).strip()
    return None


def pick(conn: sqlite3.Connection, acct: Account, *, before_paid: bool, clip_id: str | None = None,
         refused: dict[str, str] | None = None) -> tuple[ClipRecord, Campaign] | None:
    """The oldest unpaid clip stored for this account that passes every clip check, the last one before posting
    included, or None. A refused clip steps aside for the next one; `refused` collects why. Changes nothing."""
    for r in conn.execute("SELECT id FROM clips WHERE campaign_id=? AND status IN (?, 'ready') ORDER BY created_at, id",
                          (CAMPAIGN_ID, STATUS)).fetchall():
        e = entry(conn, r["id"])
        if e is None or e.get("account") != acct.id or bool(e.get("before_paid")) != before_paid or clip_id not in (None, r["id"]):
            continue
        if not db.clip_reserved_for(conn, r["id"], acct.id) or db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{r['id']}") is not None:
            continue
        clip = db.get_clip(conn, r["id"])
        if clip is None:
            continue
        why = _refusal(conn, acct, clip, e)
        if why is None:
            return clip, campaign(acct.platform)
        if refused is not None:
            refused[clip.id] = why
    return None


def report(conn: sqlite3.Connection, cfg: Config, acct: Account, refused: dict[str, str], *,
           key: str = "unpaid_refused", what: str = "unpaid clip") -> None:
    """Tell the owner once per clip and reason that a stored clip is not going out."""
    for cid, why in refused.items():
        told = json.loads(db.kv_get(conn, f"{key}:{cid}") or "[]")
        if why not in told:
            db.kv_set(conn, f"{key}:{cid}", json.dumps([*told, why], ensure_ascii=False))
            log_event(cfg, "post", "warn", f"{what} not posted", account_id=acct.id, clip_id=cid, reason=why,
                      notify_owner=True, detail=f"{what} {cid} for {acct.id} is not posted: {why}")
