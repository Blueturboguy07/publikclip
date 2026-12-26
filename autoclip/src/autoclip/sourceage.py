"""The "only clip videos uploaded in the last N days" rule: the upload date of a source video and the check on it.

Dates are read once per video with yt-dlp (metadata only) and kept in kv `upload_date:<youtube id>`. A date that cannot
be read counts as not allowed (the clip is held, never dropped), so the rule fails closed."""
from __future__ import annotations

import logging
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import db

log = logging.getLogger("autoclip.sourceage")
RETRY_AFTER = timedelta(hours=1)  # a date that could not be read is asked for again after this long
_FILE_ID = re.compile(r"^youtube_([A-Za-z0-9_-]{11})(?:\.|_|$)", re.I)


def video_id(path_or_url: str) -> str | None:
    """The YouTube id of a source file (youtube_<id>.mp4) or of a video link, None for anything else."""
    m = _FILE_ID.match(Path(path_or_url or "").name)
    if m:
        return m.group(1)
    from .research.rank import youtube_id

    return youtube_id(path_or_url) if "://" in (path_or_url or "") else None


def _read_date(vid: str) -> str | None:
    import yt_dlp  # lazy: tests and status reads never need it

    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True, "socket_timeout": 20}) as y:
        info = y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False, process=False) or {}
    return str(info.get("upload_date") or "") or None


def upload_date(conn: sqlite3.Connection, path_or_url: str, *, lookup: bool = True,
                read: Callable[[str], str | None] | None = None, now: datetime | None = None) -> date | None:
    vid = video_id(path_or_url)
    if not vid:
        return None
    raw = db.kv_get(conn, f"upload_date:{vid}")
    now = now or datetime.now(timezone.utc)
    failed = db.kv_time(conn, f"upload_date_failed:{vid}") if raw is None and lookup else None
    if raw is None and lookup and (failed is None or now - failed > RETRY_AFTER):
        try:
            raw = (read or _read_date)(vid)
        except Exception as e:  # noqa: BLE001  (private, removed, network: unknown date)
            log.warning("upload date of %s not read: %s", vid, type(e).__name__)
        try:
            if raw:
                db.kv_set(conn, f"upload_date:{vid}", raw)
            else:
                db.kv_set(conn, f"upload_date_failed:{vid}", now.isoformat(timespec="seconds"))
        except sqlite3.OperationalError:  # a read-only connection (status page): the answer still counts, unsaved
            pass
    try:
        return datetime.strptime(raw or "", "%Y%m%d").date()
    except ValueError:
        return None


def verdict(conn: sqlite3.Connection, path_or_url: str, max_days: int | None, now: datetime, *, lookup: bool = True,
            read: Callable[[str], str | None] | None = None) -> str:
    """"ok" (no rule, or young enough), "old", or "unknown" (the rule exists and the upload date could not be read)."""
    if max_days is None:
        return "ok"
    d = upload_date(conn, path_or_url, lookup=lookup, read=read, now=now)
    if d is None:
        return "unknown"
    return "ok" if (now.astimezone(timezone.utc).date() - d).days <= max_days else "old"
