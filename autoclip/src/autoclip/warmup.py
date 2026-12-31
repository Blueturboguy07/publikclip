"""Warm-up lane (docs/INVARIANTS.md, PS4 to PS9): clips of very famous people that grow a new account.

Sources come only from the reviewed list `$AUTOCLIP_HOME/warmup_sources.yaml`, one item per moment:

  - person: Pebblo
    accounts: [yt_pebblo]
    url: https://www.youtube.com/watch?v=...
    start: 312          # seconds, optional: without a moment the pipeline picks its own from the whole video
    end: 355
    permission_url: https://...
    permission_quote: "..."
    why: ...
    post_by: 2027-01-15 # optional: last day it may be posted (a permission that covers recent uploads only)
    title: "..."        # optional: the title line, else the pipeline writes it
    skip: too weak      # optional: any text parks the item

The order of the list is the order of posting. A Creative Commons item is posted with a credit line in its description.
An item goes through the normal download, clip pipeline and posters. Its clips have no campaign (clips.campaign_id is
''), so no campaign query ever sees them, and one row each in `warmups`, which is also the permission record.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from . import compliance, db, fetch, niche as nichemod, sourceage
from .config import Account, Config, iso, log_event
from .post import pacing, schedule, youtube
from .post.captions import YT_TITLE_MAX
from .types import Campaign, ClipRecord, Source

STAGE = "warmup"
SOURCE = "warmup"  # Campaign.source of the stand-in campaign; no submitter exists for it
LIST_NAME = "warmup_sources.yaml"
CONTEXT_S = 1.0  # footage kept on each side of a reviewed moment: the clip can never show what was not reviewed
_PIPELINE_TALK = re.compile(r"\bS\d{1,2}\b|\bspeaker[ _]?\d|\btranscript\b", re.I)  # words of the pipeline, not of the clip
OPEN_MOMENT_S = 60.0  # length assumed when an item names only one end of its moment
BLOCK_CHECK_DAYS = 30
CONFIRM_MIN = 60  # a post that never was public: Studio may still be processing it for this long
NOT_PUBLIC_H = 24  # and after this long any clear "not playable" answer counts, whatever YouTube calls it
NOT_DUE = "not published, no warm-up may go out now:"
SLOW_CHECKS_WAIT_H, SLOW_CHECKS_MAX = 6, 3  # Studio's checks not done in time: the clip waits, and is given up after this many
SLOW_ACCOUNT_WAIT_H = 1  # the account's other warm-ups wait too: each upload keeps the browser busy for many minutes
WARMUP_PLATFORMS = frozenset({"youtube", "tiktok", "instagram"})
NO_COPYRIGHT_CHECK = "warm-ups are only supported on youtube, tiktok and instagram, not {}"
SOURCE_KEY = "warmup:source:"  # kv, + item key: sha256 of the footage its clips are made from
HOST_REFUSAL_WAIT_MIN = 60  # after the video host turned a download away: no warm-up download for this long
DOWNLOAD_DAYS_MAX = 3  # an ordinary download failure counts once per item and day: an outage must not use up the list
REFUSED_MAX = 4  # a video the host answered 403 this often is given up; "not a bot" and 429 are about us, not the video
ACTED_KEY = "warmup:acted:"  # kv, + post id: its claim or refusal was acted on
CLAIMED_KEY = "warmup:claimed:"  # kv, + video key: a warm-up of the video got a claim; set with the stop, never cleared
HIDDEN_H = 24  # a warm-up that was public and then answers private or offline for this long counts as blocked
_HOST_REFUSED = re.compile(r"not a bot|HTTP Error (403|429)|too many requests", re.I)
_NO_EVIDENCE = {"", "fair use", "everyone clips them", "everyone does it", "todo", "tbd", "none", "null", "n/a", "unknown"}
Span = tuple[float, float]


@dataclass(frozen=True)
class Item:
    person: str
    accounts: tuple[str, ...]
    url: str  # canonical: one spelling per video
    start: float | None
    end: float | None
    permission_url: str
    permission_quote: str
    why: str
    post_by: date | None = None
    title: str = ""
    commercial_music: bool | None = None

    @property
    def key(self) -> str:
        return hashlib.sha1(f"{self.url}|{self.start}|{self.end}".encode()).hexdigest()[:16]

    @property
    def label(self) -> str:
        return f"{self.person}: {self.url}" + ("" if self.start is None else f" at {self.start:g}-{self.end:g} s")


# ---- the reviewed list ------------------------------------------------------------------------------------

def _is_web(url: str) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.hostname)


def _missing(person: str, url: str, permission_url: str, permission_quote: str) -> str | None:
    """The part of the record PS8 asks for that is not there, or None."""
    if not person.strip():
        return "no person"
    if not _is_web(url):
        return "no usable source url"
    if not _is_web(permission_url):
        return "no permission evidence: permission_url is missing or not a link"
    if re.sub(r"[^a-z/ ]", "", permission_quote.lower()).strip() in _NO_EVIDENCE:
        return "no permission evidence: permission_quote is missing or only a note"
    return None


def _item(d: Any) -> Item:
    """One list entry as an Item. Raises ValueError with the reason when it may not be used."""
    from .research.rank import canonical_url, youtube_id

    if not isinstance(d, dict):
        raise ValueError("not a mapping")
    text = lambda k: str(d.get(k) or "").strip()  # noqa: E731
    person, url = text("person"), text("url")
    if missing := _missing(person, url, text("permission_url"), text("permission_quote")):
        raise ValueError(missing)
    if text("skip"):
        raise ValueError(f"parked: {text('skip')}")
    post_by = d.get("post_by") or None
    if post_by is not None:
        try:
            post_by = date.fromisoformat(str(post_by)[:10])
        except ValueError:
            raise ValueError("post_by must be a date") from None
    host = (urlparse(url).hostname or "").lower()
    if (host == "youtu.be" or host.endswith("youtube.com")) and not youtube_id(url):
        raise ValueError("url is not a single video")
    raw = d.get("accounts")
    if raw is not None and not (isinstance(raw, list) and all(isinstance(a, str) for a in raw)):
        raise ValueError("accounts must be a list of account ids, like [yt_pebblo]")
    accounts = tuple(a.strip() for a in raw or [] if a.strip())
    if not accounts:
        raise ValueError("no accounts")
    try:
        start, end = (None if d.get(k) in (None, "") else float(d[k]) for k in ("start", "end"))
    except (TypeError, ValueError):
        raise ValueError("start and end must be seconds") from None
    if start is None and end is not None:
        start = max(0.0, end - OPEN_MOMENT_S)
    elif start is not None and end is None:
        end = start + OPEN_MOMENT_S
    if start is not None and end is not None and not 0 <= start < end < float("inf"):
        raise ValueError("start must be before end")
    cm_raw = d.get("commercial_music")
    ncm_raw = d.get("no_commercial_music")
    if cm_raw is not None and not isinstance(cm_raw, bool):
        raise ValueError("commercial_music must be true or false")
    if ncm_raw is not None and not isinstance(ncm_raw, bool):
        raise ValueError("no_commercial_music must be true or false")
    if cm_raw is not None and ncm_raw is not None and cm_raw == ncm_raw:
        raise ValueError("commercial_music and no_commercial_music conflict")
    commercial_music: bool | None = cm_raw if cm_raw is not None else (None if ncm_raw is None else (not ncm_raw))
    return Item(person, accounts, canonical_url(url), start, end, text("permission_url"), text("permission_quote"),
                text("why"), post_by, text("title"), commercial_music)


def load_items(cfg: Config, now: datetime | None = None) -> tuple[list[Item], list[str]]:
    """(usable items in list order, one "item: reason" line per skipped entry). A missing file is an empty list."""
    path = Path(cfg.home) / LIST_NAME
    if not path.is_file():
        return [], []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as e:
        return [], [f"{LIST_NAME} cannot be read: {type(e).__name__}"]
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), None)
    if not isinstance(data, list):
        return [], [f"{LIST_NAME} is not a list"] if data is not None else []
    today = pacing._to_local_naive(now or datetime.now(timezone.utc), pacing.zone(cfg)).date()
    items: list[Item] = []
    skipped: list[str] = []
    for i, d in enumerate(data, 1):
        try:
            item = _item(d)
            if item.post_by is not None and item.post_by < today:
                raise ValueError(f"its post_by date {item.post_by} has passed")
            items.append(item)
        except Exception as e:  # noqa: BLE001  one bad entry never hides the others
            person = d.get("person") if isinstance(d, dict) else None
            skipped.append(f"item {i} ({person or 'no name'}): {e if isinstance(e, ValueError) else repr(e)}")
    return items, skipped


def _norm(s: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _one_creator(acct: Account) -> bool:
    return bool(acct.only_creator or acct.only_campaigns)


def _channel(conn: sqlite3.Connection, url: str) -> str | None:
    """The name of the channel a video is on, once it was looked up (note_channel)."""
    return db.kv_get(conn, f"warmup:channel:{url}")


def note_channel(conn: sqlite3.Connection, url: str) -> str:
    from .research.extract import default_extractor

    info = default_extractor().detail(url)
    name = str(info.get("channel") or info.get("uploader") or "").strip()
    if not name:
        raise RuntimeError("cannot read which channel the video is on")
    # Ready clips can predate the first successful channel lookup.
    first_lookup = not _channel(conn, url)
    db.kv_set(conn, f"warmup:channel:{url}", name, commit=False)
    if first_lookup:
        for row in conn.execute(
                "SELECT w.clip_id, w.permission_quote FROM warmups w JOIN clips c ON c.id=w.clip_id "
                "WHERE w.source_url=? AND c.status='ready'", (url,)):
            if _is_cc(row["permission_quote"]) and (clip := db.get_clip(conn, row["clip_id"])) is not None:
                _store_credit(conn, clip, _credit(conn, url, row["permission_quote"]))
    cats = [str(c).strip().lower() for c in (info.get("categories") or [])]
    has_music = bool(info.get("track") or info.get("artist") or info.get("album") or "music" in cats)
    db.kv_set(conn, f"warmup:music_meta:{_video_key(url)}", "1" if has_music else "0")
    return name


def _is_cc(permission_quote: str) -> bool:
    low = (permission_quote or "").lower()
    return "creative commons" in low or bool(re.search(r"\bcc[- ]?by\b", low))


def cc_credit_for(conn: sqlite3.Connection, clip_id: Any) -> str:
    """The required CC BY credit line for a Creative Commons warm-up clip, or '' if not CC BY."""
    row = row_of(conn, clip_id)
    if row is None or not _is_cc(row["permission_quote"]):
        return ""
    return _credit(conn, row["source_url"], row["permission_quote"])


def _store_credit(conn: sqlite3.Connection, clip: ClipRecord, credit: str) -> None:
    if credit and credit not in (clip.caption_text or ""):
        clip.caption_text = f"{clip.caption_text or clip.title or ''}\n\n{credit}".strip()
        conn.execute(
            "UPDATE clips SET json=json_set(json, '$.caption_text', ?) WHERE id=? AND json_valid(json)",
            (clip.caption_text, clip.id),
        )


def cc_credit_problem(conn: sqlite3.Connection, clip_id: Any, caption: str) -> str | None:
    """Why the caption cannot be used for this warm-up's source licence."""
    row = row_of(conn, clip_id)
    if row is None or not _is_cc(row["permission_quote"]):
        return None
    credit = _credit(conn, row["source_url"], row["permission_quote"])
    if not credit:
        return "Creative Commons credit line cannot be built because the source channel is unknown"
    if credit not in (caption or ""):
        return "warm-up clip is missing its Creative Commons credit line"


_MUSIC_LAYER_ROLES = frozenset({"music", "bg_music", "track_card", "soundtrack"})


def _music_signal(data: dict[str, Any], what: str) -> str | None:
    """Why this stored clip data says that the clip carries music, or None."""
    from . import clip as clipmod

    breakdown = data.get("score_breakdown")
    for part in (data, breakdown if isinstance(breakdown, dict) else {}):
        if str(part.get("mode") or "").strip().lower() == "music":
            return f"{what} records music mode"
        if part.get("is_music_clip") is True:
            return f"{what} is marked as a music clip"
    if clipmod.track_label_of(data):
        return f"{what} carries a music track label"
    if (data.get("commercial_music") is True or data.get("has_music") is True
            or any(data.get(key) for key in ("bg_music", "music_track", "soundtrack"))):
        return f"{what} reports music in the clip"
    layers = data.get("layers")
    for layer in layers if isinstance(layers, list) else []:
        if isinstance(layer, dict) and str(layer.get("role") or "").strip().lower() in _MUSIC_LAYER_ROLES:
            return f"{what} includes a music layer"
    return None


def no_commercial_music_problem(conn: sqlite3.Connection, clip: ClipRecord | None, item: Item | None,
                                row: sqlite3.Row) -> str | None:
    """Why a warm-up clip cannot be cleared as carrying no commercial music, or None (WU3).

    Refuses whenever unsure: requires explicit commercial_music: false on the reviewed warmup_sources.yaml item,
    no music signals in clip metadata or .evidence.json, and no music track/category in cached source metadata.
    """
    from . import clip as clipmod

    if item is None:
        return "item is not on the reviewed warmup_sources.yaml list"
    if item.commercial_music is True:
        return "reviewed item is marked as carrying commercial music"
    if item.commercial_music is not False:
        return "commercial music is not confirmed absent; set commercial_music: false in warmup_sources.yaml after checking"
    if clip is None:
        return "clip record is missing"
    saved = conn.execute("SELECT json FROM clips WHERE id=?", (clip.id,)).fetchone()
    try:
        # ClipRecord drops keys it does not know, so the music marks are read from the stored record itself.
        raw = json.loads((saved["json"] if saved else None) or "{}")
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        return "clip record cannot be read to verify audio"
    if clipmod.is_music_clip({}, clip.caption_text):
        return "clip is marked as a music clip"
    if why := _music_signal(raw, "clip"):
        return why
    ev: dict[str, Any] = {}
    if clip.path:
        ev_path = Path(clip.path).with_suffix(".evidence.json")
        if ev_path.is_file():
            try:
                loaded = json.loads(ev_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    ev = loaded
            except (OSError, ValueError):
                return "clip evidence file cannot be read to verify audio"
    if why := _music_signal(ev, "clip evidence"):
        return why
    if db.kv_get(conn, f"warmup:music_meta:{_video_key(row['source_url'])}") == "1":
        return "source video metadata lists a music track or Music category"
    return None


def fallback_copyright_problem(conn: sqlite3.Connection, cfg: Config, clip_id: Any) -> str | None:
    """Why a warm-up may not publish when a platform upload page offers no copyright check result, or None (WU3)."""
    row = row_of(conn, clip_id)
    if row is None:
        return "clip has no warm-up permission record"
    if why := _missing(row["person"], row["source_url"], row["permission_url"], row["permission_quote"]):
        return why
    if _is_cc(row["permission_quote"]) and not _credit(conn, row["source_url"], row["permission_quote"]):
        return "Creative Commons credit line cannot be built because the source channel is unknown"
    clip = db.get_clip(conn, clip_id)
    items, _skipped = load_items(cfg)
    try:
        spans = _spans(row)
    except (ValueError, TypeError):
        return "warm-up moment record is damaged"
    item = _reviewed_item(row, row["account_id"], items, spans)
    return no_commercial_music_problem(conn, clip, item, row)


def _credit(conn: sqlite3.Connection, url: str, permission_quote: str) -> str:
    """The attribution CC BY asks for (channel, link, licence, that it was edited); "" while the channel is unknown.
    YouTube's Creative Commons licence is CC BY 3.0."""
    channel = _channel(conn, url)
    if not channel:
        return ""
    # Keep the channel name readable without turning parts of it into banned hashtags.
    name = re.sub(r"#\w+", lambda tag: tag[0][1:] if nichemod.warmup_never(tag[0]) else tag[0], channel)
    return (f"Credit: {name}. Source video: {url}\nLicence: Creative Commons Attribution (CC BY 3.0), "
            "https://creativecommons.org/licenses/by/3.0/\nEdited: cut, reframed, captions and text added.")


def account_problem(conn: sqlite3.Connection, acct: Account, item: Item) -> str | None:
    """Why this account may not post a warm-up of this item, or None (PS9). An account pinned to campaigns
    (`only_campaigns`) belongs to one creator: the person's name must be in its id, handle, niche or campaign titles.
    Such an account also needs the video to be on the creator's own channel, once the channel is known."""
    if acct.platform not in WARMUP_PLATFORMS:
        return NO_COPYRIGHT_CHECK.format(acct.platform)
    if acct.id not in item.accounts:
        return "not listed for this account"
    who = _norm(item.person)
    if acct.only_creator and who != _norm(acct.only_creator):
        return f"account only takes {acct.only_creator}, not {item.person}"
    if acct.only_campaigns and not acct.only_creator:
        titles = [r["json"] and json.loads(r["json"]).get("title") for r in conn.execute("SELECT id, json FROM campaigns")
                  if nichemod.account_allows_campaign(acct, r["id"])]
        if not who or not any(who in _norm(t) for t in (acct.id, acct.handle, acct.niche, *titles)):
            return f"account is limited to one creator, not {item.person}"
    channel = _channel(conn, item.url)
    if _one_creator(acct) and channel is not None and _norm(channel) != who:
        return f"video is on the channel {channel}, not {item.person}'s own"
    return None


# ---- stored warm-ups ----------------------------------------------------------------------------------------

def row_of(conn: sqlite3.Connection, clip_id: Any) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM warmups WHERE clip_id=?", (clip_id,)).fetchone()


def _campaign(conn: sqlite3.Connection, person: str, url: str, quote: str, acct: Account | None) -> Campaign:
    """The stand-in the clip pipeline and the caption builder need. It is never saved and has no id: PS5."""
    name = re.sub(r"\(.*?\)", "", person).strip() or person  # "Markiplier (with Ethan Nestor)"
    tag = re.sub(r"[^0-9A-Za-z_]", "", unicodedata.normalize("NFKD", name))
    lane = nichemod.account_lane(acct.niche if acct else "")
    return Campaign(id="", source=SOURCE, url=url, title=person, kind="clipping",
                    platforms=[acct.platform] if acct else [], source_footage_urls=[url],
                    required_tags=[tag] if tag else [], score_factors={"niche": lane, "credit": _credit(conn, url, quote) if _is_cc(quote) else ""})


def campaign_for(conn: sqlite3.Connection, clip_id: Any, acct: Account | None) -> Campaign | None:
    """The stand-in campaign of a warm-up clip, or None when the clip is not a warm-up."""
    row = row_of(conn, clip_id)
    return None if row is None else _campaign(conn, row["person"], row["source_url"], row["permission_quote"], acct)


def _overlap(a: list[Span], b: list[Span]) -> float:
    return sum(max(0.0, min(a1, b1) - max(a0, b0)) for a0, a1 in a for b0, b1 in b)


def _shows(spans: list[Span], start: float, end: float) -> bool:
    """At least half of what the clip shows is the reviewed moment. One rule for rendering and for posting."""
    return _overlap(spans, [(start, end)]) >= 0.5 * sum(b - a for a, b in spans) > 0


def _spans(row: sqlite3.Row) -> list[Span]:
    return [(float(a), float(b)) for a, b in json.loads(row["moment_json"])]


def _reviewed_item(row: sqlite3.Row, account_id: str, items: list[Item], spans: list[Span]) -> Item | None:
    return next((it for it in items if account_id in it.accounts
                 and it.url == row["source_url"] and _norm(it.person) == _norm(row["person"])
                 and it.permission_url == row["permission_url"] and it.permission_quote == row["permission_quote"]
                 and (it.start is None or _shows(spans, it.start, it.end))), None)


def source_problem(conn: sqlite3.Connection, cfg: Config, acct: Account, clip_id: Any) -> str | None:
    """Why the warm-up cannot use its saved permission and reviewed moment."""
    row = row_of(conn, clip_id)
    if row is None or row["account_id"] != acct.id:
        return "warm-up clip has no permission record for this account"
    if why := _missing(row["person"], row["source_url"], row["permission_url"], row["permission_quote"]):
        return why
    try:
        spans = _spans(row)
    except (ValueError, TypeError):
        return "warm-up moment record is damaged"
    items, _ = load_items(cfg)
    item = _reviewed_item(row, acct.id, items, spans)
    if item is None:
        return "warm-up source and permission are no longer on the reviewed list for this account"
    if why := account_problem(conn, acct, item):
        return why
    if _one_creator(acct) and _channel(conn, row["source_url"]) is None:
        return "the video's channel was never checked"
    return None


def _spans_or_all(row: sqlite3.Row) -> list[Span]:
    """The moment of another clip. A record that cannot be read may cover the whole video."""
    try:
        return _spans(row)
    except (ValueError, TypeError):
        return [(0.0, float("inf"))]


def _damage(conn: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    """Why the stored record of a waiting warm-up cannot be used at all, or None."""
    try:
        spans = _spans(row)
    except (ValueError, TypeError):
        spans = []
    if not spans or not all(0 <= a < b < float("inf") for a, b in spans):
        return "its stored moment is damaged"
    if not _is_web(row["source_url"] or ""):
        return "its stored source url is not a usable link"
    r = conn.execute("SELECT json FROM clips WHERE id=?", (row["clip_id"],)).fetchone()
    return None if r is None or _clip_json(r["json"]) else "its stored clip data is damaged"


def damaged(conn: sqlite3.Connection, account_id: str) -> list[str]:
    """One "clip: reason" line per waiting warm-up of the account that is skipped because its record is damaged."""
    return [f"{row['clip_id']}: {why}" for row in _waiting(conn, account_id) if (why := _damage(conn, row))]


def _waiting(conn: sqlite3.Connection, account_id: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT w.* FROM warmups w JOIN clips c ON c.id=w.clip_id WHERE w.account_id=? "
                        "AND c.status='ready' AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.clip_id=w.clip_id "
                        "AND p.posted_at IS NOT NULL) ORDER BY w.clip_id", (account_id,)).fetchall()


def _tell_damaged(conn: sqlite3.Connection, cfg: Config, account_id: str, clip_id: str, why: str, now: datetime) -> None:
    """Tell the owner about a warm-up that is skipped because of a fault in its record, once a day."""
    key, day = f"warmup:damaged:{clip_id}", _day(cfg, now)
    if db.kv_get(conn, key) != day:
        db.kv_set(conn, key, day)
        log_event(cfg, STAGE, "warn", "a warm-up clip is skipped", account_id=account_id, clip_id=clip_id,
                  detail=f"{account_id}: {clip_id}: {why}", notify_owner=True)


def _clip_json(text: Any) -> dict[str, Any]:
    """The json of another clip, {} when it cannot be read."""
    try:
        d = json.loads(text or "{}")
    except (ValueError, TypeError):
        return {}
    return d if isinstance(d, dict) else {}


def _video_key(url_or_path: Any) -> str:
    """One name per video: the YouTube id of a link or of a downloaded file (youtube_<id>.mp4), else the link itself."""
    from .research.rank import canonical_url

    s = str(url_or_path or "")
    try:
        return sourceage.video_id(s) or (canonical_url(s) if "://" in s else "")
    except ValueError:
        return s  # not a link: equal only to itself


_PAID_SQL = ("SELECT c.id, c.path, c.json, w.source_url warmup_url, o.video_url, s.path source_path FROM posts p JOIN clips c ON c.id=p.clip_id "
             "LEFT JOIN warmups w ON w.clip_id=c.id LEFT JOIN source_origin o ON o.sha256=c.source_sha256 "
             "LEFT JOIN sources s ON s.sha256=c.source_sha256 ")


def _videos(r: sqlite3.Row) -> set[str]:
    """Every video a posted clip (_PAID_SQL) is said to come from: its warm-up row, the research lane's source_origin, the
    file it was downloaded to, and the evidence file beside the clip. Footage from a campaign's own link has only the file."""
    named = [r["warmup_url"], r["video_url"], r["source_path"]]
    try:
        ev = json.loads(Path(r["path"] or "").with_suffix(".evidence.json").read_text(encoding="utf-8"))
        named += [ev.get("source_origin_url"), ev.get("source_path")]
    except (OSError, ValueError, AttributeError):
        pass  # deleted some hours after the post
    return {k for k in map(_video_key, named) if k}


def _taken(conn: sqlite3.Connection, url: str, spans: list[Span], *, posted_only: bool = False, but: str = "",
           idle: frozenset[str] = frozenset()) -> bool:
    """True when part of this moment is used already, on any account and platform (PS7): by a warm-up or a paid clip that
    was posted (or may have been), or, unless `posted_only`, by a warm-up clip that is waiting to be. A waiting clip of an
    account in `idle` (see `_idle`) or with a damaged moment reserves nothing."""
    from .loop import CLIP_BLOCKING_STATUSES

    marks = ",".join("?" * len(CLIP_BLOCKING_STATUSES))
    for r in conn.execute(
            f"SELECT w.*, c.status, EXISTS (SELECT 1 FROM posts p WHERE p.clip_id=w.clip_id AND p.status IN ({marks})) used "
            "FROM warmups w LEFT JOIN clips c ON c.id=w.clip_id WHERE w.source_url=? AND w.clip_id!=?",
            (*CLIP_BLOCKING_STATUSES, url, but)).fetchall():
        waits = not r["used"] and r["status"] == "ready"
        if not r["used"] and (posted_only or r["status"] not in ("ready", "posting", "posted")):
            continue
        if waits and (r["account_id"] in idle or _damage(conn, r)):
            continue
        if _overlap(_spans_or_all(r), spans) > 0:
            return True
    video = _video_key(url)
    for r in conn.execute(f"{_PAID_SQL} WHERE w.clip_id IS NULL AND p.status IN ({marks})", CLIP_BLOCKING_STATUSES).fetchall():
        if video not in _videos(r):
            continue
        cut = [(float(s["start"]), float(s["end"])) for s in _clip_json(r["json"]).get("segments") or []]
        if not cut or _overlap(cut, spans) > 0:  # a clip that does not say what it shows may show this
            return True
    return False


def _claimed_videos(conn: sqlite3.Connection) -> set[str]:
    """The videos that no further warm-up may show: a warm-up of theirs got a claim, strike, block or match (PSR12).
    `allow` does not lift it. The stored posts are read too: the version before the marks left only those."""
    keys = {r["key"].removeprefix(CLAIMED_KEY)
            for r in conn.execute("SELECT key FROM kv WHERE key LIKE ?", (f"{CLAIMED_KEY}%",))}
    for r in conn.execute(
            "SELECT w.source_url, p.error, k.key seen FROM posts p JOIN warmups w ON w.clip_id=p.clip_id "
            "LEFT JOIN kv k ON k.key='warmup:block_seen:'||p.id "
            "WHERE p.status!='pending' AND (k.key IS NOT NULL OR COALESCE(p.error,'')!='')"):
        error = (r["error"] or "").removeprefix("step failed: ")
        if r["seen"] or (not error.startswith(NOT_DUE) and stored_verdict(error)):
            keys.add(_video_key(r["source_url"]))
    return keys


def _claim_mark(conn: sqlite3.Connection, clip_id: Any) -> tuple[str, ...]:
    """The kv mark that uses up the video of this warm-up, for `stop` to set."""
    row = row_of(conn, clip_id)
    return (f"{CLAIMED_KEY}{_video_key(row['source_url'])}",) if row is not None else ()


def _same_picture(conn: sqlite3.Connection, clip: ClipRecord, row: sqlite3.Row) -> bool:
    """The clip looks like one already posted on any account: a re-upload of the same moment under another url. Other
    moments of the same video may look alike and are fine."""
    from .loop import CLIP_BLOCKING_STATUSES, PHASH_MAX_DISTANCE, _hamming

    marks = ",".join("?" * len(CLIP_BLOCKING_STATUSES))
    video = _video_key(row["source_url"])
    for r in conn.execute(f"{_PAID_SQL} WHERE p.clip_id!=? AND p.status IN ({marks})", (clip.id, *CLIP_BLOCKING_STATUSES)).fetchall():
        if video in _videos(r):
            continue  # same video: _taken compares the moments themselves
        if _hamming(clip.phash, _clip_json(r["json"]).get("phash") or "") <= PHASH_MAX_DISTANCE:
            return True
    return False


def ready(conn: sqlite3.Connection, cfg: Config, acct: Account, mark: bool = False,
          now: datetime | None = None) -> tuple[list[tuple[ClipRecord, Campaign]], str]:
    """The warm-ups of `_ready`. A fault in them is a reason why there are none, never an error: the account's paid posts
    and all other accounts go on. With `mark` (the real posting pass) the owner is told, once a day for one fault."""
    try:
        if mark:
            for line in damaged(conn, acct.id):
                _tell_damaged(conn, cfg, acct.id, *line.split(": ", 1), now or datetime.now(timezone.utc))
        found, why = _ready(conn, cfg, acct, mark, now)
        return [(clip, camp) for clip, camp, _item in found], why
    except Exception as e:  # noqa: BLE001
        why = f"warm-ups failed: {type(e).__name__}: {e}"[:200]
        if mark:
            seen = f"{(now or datetime.now(timezone.utc)).date()} {why}"
            if db.kv_get(conn, f"warmup:fault:{acct.id}") != seen:
                db.kv_set(conn, f"warmup:fault:{acct.id}", seen)
                log_event(cfg, STAGE, "error", "warm-ups of an account failed", account_id=acct.id, detail=f"{acct.id}: {why}",
                          notify_owner=True)
        return [], why


def _ready(conn: sqlite3.Connection, cfg: Config, acct: Account, mark: bool = False,
           now: datetime | None = None) -> tuple[list[tuple[ClipRecord, Campaign, Item]], str]:
    """(warm-ups this account may post, in list order; why the others or all are missing). With `now` (posting, not
    counting stock) an account on hold has none, and a second moment of a video it already used that day is held too. With `mark` a clip that can never be posted is excluded with
    its reason; without it nothing changes."""
    from . import loop
    from .clip import effective_clip_score

    if acct.platform not in WARMUP_PLATFORMS:
        return [], NO_COPYRIGHT_CHECK.format(acct.platform)
    why_stopped = stopped(conn, acct.id)
    if why_stopped:
        return [], f"warm-ups stopped: {why_stopped}"
    hold = db.kv_get(conn, f"warmup:hold:{acct.id}")
    if hold and now is not None:
        return [], f"warm-ups held by the owner: {hold}"
    wait = db.kv_time(conn, f"warmup:slow_wait:{acct.id}") if now is not None else None
    if wait is not None and wait > now:
        return [], f"warm-ups wait until {iso(wait)}, Studio's checks were slow"
    if now is not None and conn.execute(
            "SELECT 1 FROM warmups w JOIN clips c ON c.id=w.clip_id WHERE w.account_id=? AND c.status='posting' "
            "AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.clip_id=c.id AND p.status IN ('published','unknown','lost'))",
            (acct.id,)).fetchone():
        return [], "a warm-up upload was interrupted, it is looked at first"  # Studio may have reported a claim on it
    items, skipped = load_items(cfg, now)
    if mark:
        _note_skipped(conn, cfg, skipped)
    used_today = _used_on(conn, cfg, acct, pacing._to_local_naive(now, pacing.zone(cfg)).date()) if now is not None else set()
    order: dict[str, int] = {}
    held: list[str] = []
    broken: list[tuple[str, Exception]] = []
    out: list[tuple[ClipRecord, Campaign, Item]] = []
    hooks = loop._posted_hooks(conn, acct.id)
    claimed = _claimed_videos(conn)
    for row in _waiting(conn, acct.id):
        if why := _damage(conn, row):  # this clip alone is skipped; `ready` tells the owner
            held.append(f"{row['clip_id']} {why}")
            continue
        try:
            clip = db.get_clip(conn, row["clip_id"])
            if clip is None:
                continue
            if mark:
                _clean_tags(conn, clip)
            spans = _spans(row)  # the reviewer can still withdraw an item after it was rendered
            item = _reviewed_item(row, acct.id, items, spans)
            camp = _campaign(conn, row["person"], row["source_url"], row["permission_quote"], acct)
            problem = _missing(row["person"], row["source_url"], row["permission_url"], row["permission_quote"])
            if problem is None and clip.campaign_id:
                problem = f"has the campaign {clip.campaign_id}, a warm-up has none"
            if problem is None:
                problem = account_problem(conn, acct, item) if item else "no longer on the reviewed list"
            if problem is None and _one_creator(acct) and _channel(conn, row["source_url"]) is None:
                problem = "the video's channel was never checked"
            if problem is None:
                problem = cc_credit_problem(conn, clip.id, clip.caption_text)
            if problem is None:
                from . import disclosure as adtext

                if (adtext.holds_tag(clip.caption_text or "") or adtext.holds_tag(clip.title or "")
                        or any(adtext.holds_tag(str(t)) for t in (clip.hashtags or []))):
                    problem = "warm-up clip carries a paid ad label"
            if problem is None and row["source_url"] in used_today:
                problem = "another moment of the same video was posted today"
            never = ""
            if problem is None and not Path(clip.path).exists():
                problem = "file missing"
            if problem is None and now is not None and (t := db.kv_time(conn, f"warmup:slow_wait:{clip.id}")) is not None and t > now:
                problem = f"waits until {iso(t)}, Studio's checks were slow"
            if problem is None and int(db.kv_get(conn, f"post_attempts:{clip.id}:{acct.id}", "0") or 0) >= loop.MAX_FAILS:
                problem = f"already tried {loop.MAX_FAILS} times"
            if problem is None:
                if _video_key(row["source_url"]) in claimed:
                    never = "a warm-up of this video got a copyright claim"
                elif _taken(conn, row["source_url"], spans, posted_only=True, but=clip.id):
                    never = "moment already used"
                elif _same_picture(conn, clip, row):
                    never = "moment already used (looks like a posted clip)"
                elif loop.originality_layers(clip) < 1:
                    never = "no information-adding layer"
                else:
                    caption, tags, title = loop.build_caption(clip, camp, acct.platform, acct.niche)
                    if credit := camp.score_factors["credit"]:
                        from . import exactcaption
                        from .post import handed_text

                        exact = exactcaption.get(conn, clip.id)
                        handed, _ = handed_text(acct.platform, caption, tags, exact, keep_exact=(credit,))
                        if credit not in handed:
                            held.append(f"{clip.id} warm-up clip is missing its Creative Commons credit line")
                            continue
                    never = "; ".join(compliance.check_clip_and_caption_compliance(
                        camp, clip, {"caption": caption, "hashtags": tags, "title": title}, acct.platform))
                if never and mark:
                    loop._exclude_clip(conn, clip.id, f"warm-up: {never}")
                problem = never or ("hook already posted" if loop._is_hook_repeat(clip, camp, hooks) else None)
            if item is None and mark:
                moments = [it for it in items if it.url == row["source_url"]]
                still_listed = any(it.start is None or _shows(spans, it.start, it.end) for it in moments)
                overlaps = any(it.start is not None and _overlap(spans, [(it.start, it.end)]) > 0 for it in moments)
                if not still_listed and overlaps:
                    loop._exclude_clip(conn, clip.id, "warm-up: the reviewed moment was changed")
            if problem:
                held.append(f"{clip.id} {problem}")
            else:
                out.append((clip, camp, item))
                order[clip.id] = items.index(item)
        except Exception as e:  # noqa: BLE001  one clip that cannot be judged hides no other
            broken.append((row["clip_id"], e))
            held.append(f"{row['clip_id']} cannot be judged: {type(e).__name__}: {e}"[:200])
    # an upload that broke off goes first: what Studio said about it is not known
    broke_off = {r["clip_id"] for r in conn.execute(
        "SELECT clip_id FROM posts WHERE account_id=? AND status='failed_safe' AND error IN ('in_progress','orphaned pending post recovered')",
        (acct.id,))}
    out.sort(key=lambda cc: (cc[0].id not in broke_off, order[cc[0].id], -effective_clip_score(cc[0].score, cc[0].duration_s)))
    def tell() -> None:
        for cid, e in broken if mark else ():
            _tell_damaged(conn, cfg, acct.id, cid, f"it cannot be judged: {type(e).__name__}: {e}"[:200], now or datetime.now(timezone.utc))

    if out:
        tell()
        return out, ""
    reason = "no warm-up clip is ready" + (f" (held: {'; '.join(held[:3])})" if held else "")
    refused = [why for it in items if acct.id in it.accounts and (why := account_problem(conn, acct, it))]
    usable = [it for it in items if account_problem(conn, acct, it) is None and _open(conn, it)]
    tell()  # after the two lines above: a fault of the whole account raises there and is reported once, not per clip
    return [], reason + (f", {len(usable)} list item(s) still to render" if usable else ", nothing left to render on the list") + (
        f", {len(refused)} item(s) refused: {refused[0]}" if refused else "") + (
        f", {len(skipped)} item(s) skipped: {skipped[0]}" if skipped else "")


# ---- making warm-ups ------------------------------------------------------------------------------------------

def _used_on(conn: sqlite3.Connection, cfg: Config, acct: Account, day: date) -> set[str]:
    """The videos the account posted a warm-up of on that day."""
    tz = pacing.zone(cfg)
    return {r["source_url"] for r in conn.execute(
        "SELECT w.source_url, p.posted_at FROM posts p JOIN warmups w ON w.clip_id=p.clip_id WHERE p.account_id=? "
        "AND p.posted_at IS NOT NULL AND p.status IN ('published','unknown','lost')", (acct.id,))
        if (t := pacing._parse_ts(r["posted_at"], tz)) is not None and t.date() == day}


def _slots(conn: sqlite3.Connection, cfg: Config, acct: Account, now: datetime) -> list[tuple[date, int]]:
    """Positive warm-up capacity for today and tomorrow, or the two days after a finished today."""
    start = pacing.schedule_start(acct)
    if start is None or not acct.active or acct.platform not in WARMUP_PLATFORMS:
        return []
    tz = pacing.zone(cfg)
    floor = pacing._to_local_naive(now, tz)
    today = floor.date()
    account_gap = timedelta(minutes=pacing.account_gap_minutes(acct))
    machine_gap = timedelta(minutes=cfg.min_gap_between_posts_min)
    for account_id, gap in ((acct.id, account_gap), (None, machine_gap)):
        times = pacing._post_times(conn, account_id, tz)
        if times:
            floor = max(floor, times[-1] + gap)

    def target(day: date, after: datetime) -> tuple[int, datetime]:
        warmups = schedule.day_targets(start, day)[schedule.WARMUP]
        limit = pacing._scheduled_day_limit(conn, cfg, acct, day)
        done = pacing.day_kinds(conn, acct.id, day, tz)
        wanted = min(warmups - done.count(schedule.WARMUP), limit - len(done))
        count = 0
        for opens, closes in pacing._day_windows(acct, day):
            slot = max(after, opens)
            while count < wanted and slot < closes:
                count += 1
                after = slot + max(account_gap, machine_gap)
                slot = after
        return count, after

    left, floor = target(today, floor)
    stock_slots = [(today, left)] if left else []
    for offset in range(1, 2 if left else 3):
        day = today + timedelta(days=offset)
        count, floor = target(day, floor)
        if count:
            stock_slots.append((day, count))
    return stock_slots


def needed(conn: sqlite3.Connection, cfg: Config, acct: Account, now: datetime) -> int:
    """Warm-up slots still open in the next 2 days."""
    return sum(n for _day, n in _slots(conn, cfg, acct, now))


Stock = tuple[str, "date | None", "datetime | None"]  # (video, last day it may be posted, local time it waits for)


def _filled(slots: list[tuple[date, int]], stock: list[Stock], used_today: set[str], today: date, acct: Account) -> int:
    """How many of the slots the stock fills: each clip once, one clip of a video a day, only on days it may go out."""
    left, filled = list(stock), 0
    for day, n in slots:
        closes = max((end for _start, end in pacing._day_windows(acct, day)), default=None)
        seen = set(used_today) if day == today else set()
        for _ in range(n):
            fits = [s for s in left if s[0] not in seen and (s[1] is None or s[1] >= day)
                    and (s[2] is None or (closes is not None and s[2] < closes))]
            if not fits:
                break
            videos = Counter(s[0] for s in left)  # what expires first goes first, then the video with most clips left
            pick = min(fits, key=lambda s: (s[1] or date.max, -videos[s[0]]))
            left.remove(pick)
            seen.add(pick[0])
            filled += 1
    return filled


def _stock(conn: sqlite3.Connection, cfg: Config, acct: Account) -> list[Stock]:
    tz = pacing.zone(cfg)
    out: list[Stock] = []
    for clip, camp, item in _ready(conn, cfg, acct)[0]:
        wait = db.kv_time(conn, f"warmup:slow_wait:{clip.id}")
        out.append((camp.url, item.post_by, pacing._to_local_naive(wait, tz) if wait is not None else None))
    return out


def _helps(conn: sqlite3.Connection, cfg: Config, acct: Account, item: Item, now: datetime) -> bool:
    """One more clip of this item would fill a slot that is empty now."""
    slots, stock = _slots(conn, cfg, acct, now), _stock(conn, cfg, acct)
    today = pacing._to_local_naive(now, pacing.zone(cfg)).date()
    used = _used_on(conn, cfg, acct, today)
    return _filled(slots, [*stock, (item.url, item.post_by, None)], used, today, acct) > _filled(slots, stock, used, today, acct)


def _idle(conn: sqlite3.Connection, cfg: Config, now: datetime) -> frozenset[str]:
    """The accounts that can post no warm-up now because they are on hold, stopped or blocked: they reserve no moment."""
    local = pacing._to_local_naive(now, pacing.zone(cfg))
    return frozenset(a.id for a in cfg.accounts if stopped(conn, a.id) or db.kv_get(conn, f"warmup:hold:{a.id}")
                     or ((until := pacing.block_state(conn, cfg, a.id)[0]) is not None and until > local))


def hand_over(conn: sqlite3.Connection, cfg: Config, now: datetime) -> None:
    """Give each waiting clip of an account that cannot post now to the account that is listed for its moment, can post
    and has the most empty slots. A clip that no such account could post stays where it is."""
    idle = _idle(conn, cfg, now)
    rows = [row for aid in sorted(idle) for row in _waiting(conn, aid) if _damage(conn, row) is None]
    if not rows:
        return
    items = load_items(cfg, now)[0]
    for row in rows:
        spans, url = _spans(row), row["source_url"]
        if _taken(conn, url, spans, but=row["clip_id"], idle=idle):
            continue  # posted, or another account that can post has a clip of it
        fits = [it for it in items if it.url == url and (it.start is None or _shows(spans, it.start, it.end))]
        takers = []
        for i, acct in enumerate(cfg.active_accounts()):
            try:
                if acct.id not in idle and any(account_problem(conn, acct, it) is None and _helps(conn, cfg, acct, it, now) for it in fits):
                    takers.append((-_shortfall(conn, cfg, acct, now)[1], i, acct))
            except Exception:  # noqa: BLE001  a fault in this account's warm-ups, the posting pass tells the owner
                continue
        for _missing_n, _i, acct in sorted(takers, key=lambda t: t[:2]):
            conn.execute("UPDATE warmups SET account_id=? WHERE clip_id=?", (acct.id, row["clip_id"]))
            try:
                taken_over = any(clip.id == row["clip_id"] for clip, _camp, _item in _ready(conn, cfg, acct)[0])
            except Exception:  # noqa: BLE001
                taken_over = False
            if taken_over:
                conn.commit()
                log_event(cfg, STAGE, "info", "warm-up handed to another account", clip_id=row["clip_id"], account_id=acct.id,
                          was=row["account_id"])
                break
            conn.rollback()


def _shortfall(conn: sqlite3.Connection, cfg: Config, acct: Account, now: datetime) -> tuple[int, int]:
    """(slots of the next 2 days that ready warm-ups fill, slots that stay empty)."""
    slots = _slots(conn, cfg, acct, now)
    need = sum(n for _day, n in slots)
    if not need or stopped(conn, acct.id):
        return 0, 0
    today = pacing._to_local_naive(now, pacing.zone(cfg)).date()
    have = _filled(slots, _stock(conn, cfg, acct), _used_on(conn, cfg, acct, today), today, acct)
    return have, need - have


def _day(cfg: Config, t: datetime) -> str:
    return pacing._to_local_naive(t, pacing.zone(cfg)).date().isoformat()


class _CutFailed(RuntimeError):
    """The footage is there, the moment could not be cut out of it."""


def _download_days(conn: sqlite3.Connection, item: Item) -> list[str]:
    """The days on which a download of the item failed."""
    return json.loads(db.kv_get(conn, f"warmup:download_days:{item.key}") or "[]")


def _open(conn: sqlite3.Connection, item: Item, idle: frozenset[str] = frozenset()) -> bool:
    """The item has not been rendered or given up yet, its video had no claim and its moment is free (`idle`: see
    `_taken`)."""
    from .loop import MAX_FAILS

    if db.kv_get(conn, f"warmup:done:{item.key}") is not None or _video_key(item.url) in _claimed_videos(conn):
        return False
    if int(db.kv_get(conn, f"fail:warmup:{item.key}", "0") or 0) >= MAX_FAILS:
        return False
    if int(db.kv_get(conn, f"warmup:refused:{item.key}", "0") or 0) >= REFUSED_MAX:
        return False
    if len(_download_days(conn, item)) >= DOWNLOAD_DAYS_MAX:
        return False
    return item.start is None or not _taken(conn, item.url, [(item.start, item.end)], idle=idle)


def _note_skipped(conn: sqlite3.Connection, cfg: Config, skipped: list[str]) -> None:
    text = json.dumps(skipped)
    if text != db.kv_get(conn, "warmup:skipped", "[]"):  # one line per change of the list, not per tick
        db.kv_set(conn, "warmup:skipped", text)
        if skipped:
            broken = [s for s in skipped if "): parked: " not in s and "): its post_by date " not in s]  # not on purpose
            log_event(cfg, STAGE, "warn", "warm-up items skipped", items=skipped[:20], notify_owner=bool(broken),
                      **({"detail": f"{LIST_NAME}: {'; '.join(broken[:5])}"} if broken else {}))


def pick_job(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> tuple[Account, Item] | None:
    """The next warm-up to render, for the account with the fewest ready, or None when every account has its next 2 days.
    An item the video host refused, or that failed in any way today, goes behind every other item, on all accounts.
    An account that cannot post now comes after all others, so it never renders a shared moment first."""
    from . import loop

    now = now or datetime.now(timezone.utc)
    hand_over(conn, cfg, now)
    idle = _idle(conn, cfg, now)
    short = []
    for acct in cfg.active_accounts():
        try:
            have, missing = _shortfall(conn, cfg, acct, now)
        except Exception as e:  # noqa: BLE001  the other accounts still get theirs; the posting pass tells the owner
            log_event(cfg, STAGE, "error", "warm-ups of an account failed", account_id=acct.id, error=repr(e)[:200])
            continue
        if missing:
            short.append((have, acct.id, acct))
    if not short:
        return None
    if cfg.paused or loop._lane_muted(conn, cfg, "render", now):
        return None
    wait = db.kv_time(conn, "warmup:host_wait")
    if wait is not None and wait > now:
        return None  # paid work goes on meanwhile
    items, skipped = load_items(cfg, now)
    _note_skipped(conn, cfg, skipped)
    refused: list[tuple[bool, datetime, Account, Item]] = []  # (failed today, when, account, item)
    for _have, aid, acct in sorted(short, key=lambda s: (s[1] in idle, *s[:2])):
        waiting = False
        try:
            useful = [it for it in items if account_problem(conn, acct, it) is None 
                      and _open(conn, it, frozenset() if aid in idle else idle) and _helps(conn, cfg, acct, it, now)]
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "error", "warm-ups of an account failed", account_id=aid, error=repr(e)[:200])
            continue
        for item in useful:
            waiting = True
            retry = db.kv_time(conn, f"warmup:retry:{item.key}")
            if retry is not None and retry > now:
                continue
            last = db.kv_time(conn, f"warmup:refused_at:{item.key}")
            failed = db.kv_time(conn, f"warmup:failed_at:{item.key}")
            if failed is not None and _day(cfg, failed) == _day(cfg, now):  # one of an earlier day is forgotten
                last = max(filter(None, (last, failed)))
            if last is None:
                return acct, item
            refused.append((_day(cfg, last) == _day(cfg, now), last, acct, item))  # a refusal of today is a failure too
        if not waiting:
            notify_shortage(conn, cfg, acct, f"none are left on {LIST_NAME}", now)
    # what failed today last, then an account that can post now first, then the one refused longest ago
    return min(refused, key=lambda r: (r[0], r[2].id in idle, r[1]))[2:] if refused else None


def _fetch(cfg: Config, item: Item) -> tuple[Path, float]:
    """(footage file, its offset in the source video in seconds). Only the reviewed moment, with some context, is kept."""
    folder = Path(cfg.sources_dir) / STAGE
    offset = 0.0 if item.start is None else max(0.0, item.start - CONTEXT_S)
    out = folder / f"{item.key}.mp4"
    if out.is_file():
        return out, offset  # a run that failed later on left it here
    raw = folder / f"{item.key}_download"
    raw.mkdir(parents=True, exist_ok=True)
    files = fetch.default_downloader(item.url, raw, 1)
    if not files:
        raise RuntimeError("the url gave no video file")
    if item.start is None:
        shutil.move(str(files[0]), str(out))
    else:
        part = folder / f"{item.key}.part.mp4"
        try:
            cp = subprocess.run(
                [shutil.which("ffmpeg") or "ffmpeg", "-y", "-v", "error", "-ss", f"{offset:.3f}", "-i", str(files[0]),
                 "-t", f"{item.end + CONTEXT_S - offset:.3f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                 "-c:a", "aac", "-b:a", "192k", str(part)],
                stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace", timeout=1800)
        except (OSError, subprocess.SubprocessError) as e:
            raise _CutFailed(f"could not cut the moment: {type(e).__name__}") from e
        if cp.returncode != 0 or not part.is_file():
            raise _CutFailed(f"could not cut the moment: {(cp.stderr or '').strip()[-200:]}")
        part.replace(out)
    shutil.rmtree(raw, ignore_errors=True)
    return out, offset


def _failed(conn: sqlite3.Connection, cfg: Config, item: Item, why: str, now: datetime) -> str:
    from .loop import MAX_FAILS, RETRY_AFTER_FAIL_MIN

    if why.startswith("download:") and _HOST_REFUSED.search(why):  # says nothing about the item: it is not used up
        db.kv_set(conn, "warmup:host_wait", iso(now + timedelta(minutes=HOST_REFUSAL_WAIT_MIN)))
        db.kv_set(conn, f"warmup:refused_at:{item.key}", iso(now))  # after the pause every other item comes first
        n = db.kv_incr(conn, f"warmup:refused:{item.key}") if "HTTP Error 403" in why and "not a bot" not in why else 0
        given_up = n >= REFUSED_MAX
        detail = (f"Warm-up download for {item.person} was refused {n} times and given up: {item.label}."
                  if given_up else
                  f"The video host refused a warm-up download for {item.person}, so warm-up downloads stopped for {HOST_REFUSAL_WAIT_MIN} minutes to wait.")
        log_event(cfg, STAGE, "warn", "video host refuses downloads, warm-ups wait", item=item.label, why=why[:300],
                  minutes=HOST_REFUSAL_WAIT_MIN, notify_owner=True, detail=detail)
        if given_up:
            shutil.rmtree(Path(cfg.sources_dir) / STAGE / f"{item.key}_download", ignore_errors=True)
            return f"warm-up {item.person}: given up, the video host refused it {n} times"
        return f"warm-up {item.person}: waiting, the video host refuses downloads"
    db.kv_set(conn, f"warmup:retry:{item.key}", iso(now + timedelta(minutes=RETRY_AFTER_FAIL_MIN)))
    db.kv_set(conn, f"warmup:failed_at:{item.key}", iso(now))
    if why.startswith("download:"):
        days = sorted({*_download_days(conn, item), _day(cfg, now)})
        db.kv_set(conn, f"warmup:download_days:{item.key}", json.dumps(days))
        n, most = len(days), DOWNLOAD_DAYS_MAX
    else:
        n, most = db.kv_incr(conn, f"fail:warmup:{item.key}"), MAX_FAILS
    if n >= most:
        (Path(cfg.sources_dir) / STAGE / f"{item.key}.mp4").unlink(missing_ok=True)
        shutil.rmtree(Path(cfg.sources_dir) / STAGE / f"{item.key}_download", ignore_errors=True)
    log_event(cfg, STAGE, "error", "warm-up failed", item=item.label, why=why[:300], attempt=n, notify_owner=n >= most)
    return f"warm-up {item.person}: failed, {why[:120]}"


def _set_title(conn: sqlite3.Connection, rec: ClipRecord, item: Item) -> bool:
    """Give the clip the reviewer's title, or its on-screen hook when the pipeline's line is a summary too long for a
    title or names a voice ("S0 grills S1"). False when no usable line exists."""
    from . import loop

    line = loop._hook_of(rec, _campaign(conn, item.person, item.url, "", None))
    want = item.title or line
    if not item.title and (_PIPELINE_TALK.search(want) or len(want) > YT_TITLE_MAX):
        want = str(loop._stored_evidence(rec).get("hook_overlay_text") or "").strip()
    if not want or _PIPELINE_TALK.search(want):
        return False
    if want != line:
        rec.title, rec.caption_text = want, (rec.caption_text or "").replace(line, want, 1) or want
        conn.execute("UPDATE clips SET json=? WHERE id=?", (rec.to_json(), rec.id))
        conn.commit()
    return True


def _clean_tags(conn: sqlite3.Connection, rec: ClipRecord) -> None:
    """Take #gameplay and #esports out of a warm-up's stored hashtags and caption, also of a clip stored with them."""
    tags = [t for t in rec.hashtags if not nichemod.warmup_never(t)]
    text = nichemod.drop_warmup_never_tags(rec.caption_text or "")
    if tags != rec.hashtags or text != (rec.caption_text or ""):
        rec.hashtags, rec.caption_text = tags, text
        conn.execute("UPDATE clips SET json=? WHERE id=?", (rec.to_json(), rec.id))
        conn.commit()


def run_job(conn: sqlite3.Connection, cfg: Config, acct: Account, item: Item, now: datetime | None = None) -> str:
    """Download and clip one item through the normal pipeline and store the usable clips as warm-ups."""
    from . import loop
    from .clip import effective_clip_score

    now = now or datetime.now(timezone.utc)
    log_event(cfg, STAGE, "info", "warm-up start", item=item.label, account_id=acct.id)
    # a run that died after the clip stage saved its clips: go on with them, the footage may be gone already
    recs = [ClipRecord.from_json(r["json"]) for r in conn.execute(
        "SELECT json FROM clips WHERE source_sha256=? AND campaign_id='' AND status='ready' "
        "AND id NOT IN (SELECT clip_id FROM warmups)", (db.kv_get(conn, f"{SOURCE_KEY}{item.key}") or "",))]
    if recs:
        return _keep(conn, cfg, acct, item, recs, float(db.kv_get(conn, f"warmup:offset:{item.key}", "0") or 0), now)
    # every entry of this moment counts: the clip may be handed to an account of another entry
    listed = {aid for it in [item, *load_items(cfg, now)[0]] if it.key == item.key for aid in it.accounts}
    try:
        if _channel(conn, item.url) is None and (
                _is_cc(item.permission_quote) or any(_one_creator(a) for a in cfg.accounts if a.id in listed)):
            note_channel(conn, item.url)
            if why := account_problem(conn, acct, item):
                log_event(cfg, STAGE, "warn", "warm-up item refused", item=item.label, account_id=acct.id, why=why)
                return f"warm-up {item.person}: refused, {why}"
        path, offset = _fetch(cfg, item)
    except _CutFailed as e:
        return _failed(conn, cfg, item, f"cut: {e}", now)
    except Exception as e:  # noqa: BLE001  one bad source never stops the lane, nor the paid fetch lane
        return _failed(conn, cfg, item, f"download: {type(e).__name__}: {e}", now)
    src = Source("", str(path), fetch.sha256_file(path))
    db.save_source(conn, src)
    db.kv_set(conn, f"warmup:offset:{item.key}", offset)
    db.kv_set(conn, f"{SOURCE_KEY}{item.key}", src.sha256)  # before any clip exists: its clips are known to be warm-ups
    loop.STAGE_EXC.pop("clip", None)
    # the pin of a one-creator account names campaigns; it was checked by person above
    ok, recs = loop.call_stage(cfg, "clip", "autoclip.clip", "run", conn, cfg, src, _campaign(conn, item.person, item.url, item.permission_quote, acct),
                               target_accounts=[dataclasses.replace(acct, only_campaigns=())])
    if not ok:
        exc = loop.STAGE_EXC.get("clip")
        if exc is None or not loop._is_verdict(exc):
            return _failed(conn, cfg, item, f"clip: {loop.STAGE_ERRORS.get('clip') or 'failed'}", now)
        if conn.execute("SELECT campaign_id FROM sources WHERE sha256=?", (src.sha256,)).fetchone()["campaign_id"] == "":
            db.kv_set(conn, f"nospeech:{src.sha256}", "1")  # lets the janitor drop the footage's work folder
        log_event(cfg, STAGE, "warn", "warm-up source gives no usable clip", item=item.label, why=str(exc)[:300])
        recs = []
    return _keep(conn, cfg, acct, item, recs or [], offset, now)


def _keep(conn: sqlite3.Connection, cfg: Config, acct: Account, item: Item, recs: list[ClipRecord], offset: float,
          now: datetime) -> str:
    """Store the usable clips of an item as warm-ups, exclude the others, and mark the item done."""
    from . import loop
    from .clip import effective_clip_score

    kept, idle = 0, _idle(conn, cfg, now)
    moment = None if item.start is None else [(item.start, item.end)]
    for rec in sorted(recs, key=lambda r: -effective_clip_score(r.score, r.duration_s)):
        db.save_clip(conn, rec)  # no-op when the clip stage already wrote it
        owner = conn.execute("SELECT campaign_id FROM clips WHERE id=?", (rec.id,)).fetchone()["campaign_id"]
        if owner:  # the same footage was clipped for a campaign: that clip stays as it is
            log_event(cfg, STAGE, "warn", "warm-up clip left out, it belongs to a campaign", clip_id=rec.id, campaign_id=owner)
            continue
        spans = [(float(s["start"]) + offset, float(s["end"]) + offset) for s in rec.segments or []]
        spans = spans or moment or [(0.0, 1e9)]
        if moment and not _shows(spans, item.start, item.end):
            loop._exclude_clip(conn, rec.id, "warm-up: not the reviewed moment")
            continue
        if _taken(conn, item.url, spans, but=rec.id, idle=frozenset() if acct.id in idle else idle) or (moment and kept):
            loop._exclude_clip(conn, rec.id, "warm-up: moment already used")
            continue
        if loop.originality_layers(rec) < 1:  # never posted (see ready), so it must not count as stock
            loop._exclude_clip(conn, rec.id, "warm-up: no information-adding layer")
            continue
        if not _set_title(conn, rec, item):
            loop._exclude_clip(conn, rec.id, "warm-up: it has no usable title line, add a title to the list item")
            continue
        _clean_tags(conn, rec)
        target, most = acct, _shortfall(conn, cfg, acct, now)[1]
        for other in cfg.active_accounts():  # several moments of one video: share them out by need
            try:
                missing = _shortfall(conn, cfg, other, now)[1] if (
                    other.platform == acct.platform and other.id not in idle and account_problem(conn, other, item) is None) else 0
            except Exception:  # noqa: BLE001  a fault in the other account's warm-ups: this clip stays here
                continue
            if missing > most:
                target, most = other, missing
        if _is_cc(item.permission_quote):
            _store_credit(conn, rec, _credit(conn, item.url, item.permission_quote))
        conn.execute("INSERT OR IGNORE INTO warmups(clip_id,account_id,item_key,person,source_url,moment_json,"
                     "permission_url,permission_quote,why,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (rec.id, target.id, item.key, item.person, item.url, json.dumps(spans), item.permission_url,
                      item.permission_quote, item.why, iso()))
        conn.commit()
        kept += 1
    db.kv_set(conn, f"warmup:done:{item.key}", kept)
    keep_ed = bool(getattr(cfg, "keep_editable", True))
    clips_cfg = (getattr(cfg, "settings", None) or {}).get("clips")
    if isinstance(clips_cfg, dict) and "keep_editable" in clips_cfg and keep_ed is True:
        v = clips_cfg["keep_editable"]
        keep_ed = v if isinstance(v, bool) else str(v).strip().lower() not in ("0", "false", "no", "off")
    keep_src = keep_ed and kept > 0 and any(getattr(r, "job_id", None) for r in recs)
    if not keep_src:
        (Path(cfg.sources_dir) / STAGE / f"{item.key}.mp4").unlink(missing_ok=True)
    log_event(cfg, STAGE, "info" if kept else "warn", "warm-up rendered", item=item.label, clips=kept, notify_owner=not kept)
    loop.run_janitor(conn, cfg, force=True)
    return f"warm-up {item.person}: {kept} clip(s)"


# ---- after a post: copyright stops ------------------------------------------------------------------------------

def stopped(conn: sqlite3.Connection, account_id: str) -> str | None:
    """Why warm-ups are stopped on this account, or None. Only the owner lifts it (`autoclip warmups --allow`)."""
    return db.kv_get(conn, f"warmup:stop:{account_id}") or None


def stop(conn: sqlite3.Connection, cfg: Config, account_id: str, why: str, strike: bool = False,
         marks: tuple[str, ...] = ()) -> None:
    """Stop warm-ups on the account and tell the owner. Paid posts go on, except after a strike: that is also the normal
    stop of the whole account. Everything is one transaction, with what the caller wrote before it and the kv
    `marks` that say the claim or block was acted on: after a process that dies here it is found again."""
    if strike:
        db.record_event(conn, account_id, "action_block", f"copyright strike: {why[:200]}", commit=False)
    if not stopped(conn, account_id):
        db.kv_set(conn, f"warmup:stop:{account_id}", f"{why[:200]} ({iso()})", commit=False)
        log_event(cfg, STAGE, "error", "warm-ups stopped on an account", account_id=account_id, detail=f"{account_id}: {why[:200]}",
                  notify_owner=True)
    for key in marks:
        db.kv_set(conn, key, iso(), commit=False)
    conn.commit()


def hold(conn: sqlite3.Connection, account_id: str, why: str) -> None:
    """Post none of the account's warm-ups until `allow`. It reserves no moment meanwhile: a clip that another account may
    post goes to that one (`hand_over`). Rendering for it goes on, after all accounts that can post."""
    db.kv_set(conn, f"warmup:hold:{account_id}", why[:200])


def allow(conn: sqlite3.Connection, account_id: str) -> None:
    db.kv_set(conn, f"warmup:hold:{account_id}", "")
    db.kv_set(conn, f"warmup:stop:{account_id}", "")


def stored_verdict(text: str | None) -> str:
    """'claim' or 'strike' when a stored warm-up error or note reports a copyright issue on any platform, else ''."""
    from .post import instagram, tiktok

    for fn in (youtube.stored_verdict, tiktok.stored_verdict, instagram.stored_verdict):
        if v := fn(text):
            return v
    return ""


def _refused_checks_prefix(text: str) -> bool:
    from .post import instagram, tiktok

    return text.startswith((youtube.REFUSED_CHECKS, tiktok.REFUSED_CHECKS, instagram.REFUSED_CHECKS))


def _checks_slow_prefix(text: str) -> bool:
    from .post import instagram, tiktok

    return text.startswith((youtube.CHECKS_SLOW, tiktok.CHECKS_SLOW, instagram.CHECKS_SLOW))


def _refused_no_check_prefix(text: str) -> bool:
    from .post import instagram, tiktok

    return text.startswith((tiktok.REFUSED_NO_CHECK, instagram.REFUSED_NO_CHECK))


def notify_shortage(conn: sqlite3.Connection, cfg: Config, acct: Account, why: str, now: datetime) -> None:
    """Tell the owner once per day in one plain sentence when an account needs warm-ups and none can go out (WU5)."""
    day = _day(cfg, now)
    key = f"warmup:short_notice:{acct.id}"
    if db.kv_get(conn, key) == day or db.kv_get(conn, f"warmup:short:{acct.id}") == day:
        return
    claimed = conn.execute(
        "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value "
        "WHERE kv.value < excluded.value",
        (key, day),
    ).rowcount
    conn.commit()
    if not claimed:
        return
    clean_why = " ".join((why or "none are ready").split()).rstrip(".")
    sentence = f"Account {acct.id} ({acct.platform}) needs warm-up clips today, but none are available: {clean_why}."
    log_event(cfg, STAGE, "warn", "account needs warm-ups and none are available", account_id=acct.id,
              platform=acct.platform, reason=clean_why[:200], detail=sentence, notify_owner=True)


def not_due(conn: sqlite3.Connection, cfg: Config, acct: Account, now: datetime | None = None, *,
            clip_id: str | None = None) -> str | None:
    """Why no warm-up of this account may go out right now, or None. Asked again right before the Publish click."""
    now = now or datetime.now(timezone.utc)
    if acct.platform not in WARMUP_PLATFORMS:
        return NO_COPYRIGHT_CHECK.format(acct.platform)
    if why := stopped(conn, acct.id):
        return f"stopped: {why}"
    if why := db.kv_get(conn, f"warmup:hold:{acct.id}"):
        return f"held by the owner: {why}"
    if cfg.paused:
        return "PAUSE file present"
    local = pacing._to_local_naive(now, pacing.zone(cfg))
    until, _half = pacing.block_state(conn, cfg, acct.id)
    if until is not None and until > local:
        return f"account stopped until {until:%Y-%m-%d %H:%M}"
    if not any(start <= local < end for start, end in pacing._day_windows(acct, local.date())):
        return f"outside the active hours {acct.active_hours}"
    at = now if now.tzinfo else pacing._from_naive(now, pacing.zone(cfg))
    marks = ",".join("?" * len(pacing.COUNTED_STATUSES))
    gap = pacing.account_gap_minutes(acct)  # the post being made is still 'pending' and does not count
    if any(at - t < timedelta(minutes=gap) for r in conn.execute(
            f"SELECT posted_at FROM posts WHERE account_id=? AND status IN ({marks})",
            (acct.id, *pacing.COUNTED_STATUSES)) if (t := pacing._parse_utc(r["posted_at"]))):
        return f"the account's last post is less than {gap:g} minutes ago"
    plat_gap = float(getattr(cfg, "min_gap_between_posts_min", 15.0) or 0.0)
    if any(at - t <= timedelta(0) or at - t < timedelta(minutes=plat_gap) for r in conn.execute(
            f"SELECT posted_at FROM posts WHERE platform=? AND account_id!=? AND status IN ({marks})",
            (acct.platform, acct.id, *pacing.COUNTED_STATUSES)) if (t := pacing._parse_utc(r["posted_at"]))):
        return (f"another {acct.platform} account posted less than {plat_gap:g} minutes ago" if plat_gap
                else f"another {acct.platform} account already posted at this time")
    st = pacing.schedule_state(conn, cfg, acct, now)
    if st is None or schedule.WARMUP not in st["open"]:
        return "the schedule has no warm-up slot left today"
    if clip_id:
        row = row_of(conn, clip_id)
        if row is not None:
            try:
                spans = _spans(row)
            except (ValueError, TypeError):
                return "warm-up moment record is damaged"
            if _taken(conn, row["source_url"], spans, posted_only=True, but=clip_id):
                return "another account already posted this moment"
            clip = db.get_clip(conn, clip_id)
            if clip is not None and _same_picture(conn, clip, row):
                return "another account already posted a look-alike of this moment"
    return None


def after_failed(conn: sqlite3.Connection, cfg: Config, account_id: str, clip_id: str, post_id: Any, error: str | None,
                 now: datetime) -> bool:
    """React to a warm-up that was held back before Publish. True when the error is such a verdict on the clip: it is no
    fault of the poster, so it never counts for self-heal and never makes the account's paid posts wait. The clip must be
    'ready' again. Also run for a verdict that was stored before the loop could react (recover_orphaned_posting_clips)."""
    from . import loop

    text = (error or "").removeprefix("step failed: ")
    if text.startswith(NOT_DUE):  # first: its reason may quote the claim that stopped the account, that is no new one
        return True
    verdict = stored_verdict(text)
    if verdict:
        loop._exclude_clip(conn, clip_id, f"warm-up: {loop._one_line(text)}", commit=False)
        stop(conn, cfg, account_id, f"warm-up post {post_id}: {loop._one_line(text)}", strike=verdict == "strike",
             marks=(f"{ACTED_KEY}{post_id}", *_claim_mark(conn, clip_id)))
    elif _refused_checks_prefix(text):
        loop._exclude_clip(conn, clip_id, f"warm-up: {loop._one_line(text)}", commit=False)
        log_event(cfg, STAGE, "warn", "warm-up refused by platform checks", account_id=account_id, clip_id=clip_id,
                  detail=f"Warm-up clip {clip_id} for {account_id} was held back because the platform's copyright check was not clean.",
                  reason=text[:200], notify_owner=True)
        db.kv_set(conn, f"{ACTED_KEY}{post_id}", iso(now))
    elif _refused_no_check_prefix(text):
        loop._exclude_clip(conn, clip_id, f"warm-up: {loop._one_line(text)}", commit=False)
        log_event(cfg, STAGE, "warn", "warm-up held back without a platform copyright check", account_id=account_id, clip_id=clip_id,
                  detail=f"Warm-up clip {clip_id} for {account_id} was held back because the upload page offered no copyright check and the clip was not cleared as free of commercial music.",
                  reason=text[:200], notify_owner=True)
        db.kv_set(conn, f"{ACTED_KEY}{post_id}", iso(now))
    elif _checks_slow_prefix(text):
        n = db.kv_incr(conn, f"warmup:slow:{clip_id}")
        db.kv_set(conn, f"warmup:slow_wait:{clip_id}", iso(now + timedelta(hours=SLOW_CHECKS_WAIT_H)))
        db.kv_set(conn, f"warmup:slow_wait:{account_id}", iso(now + timedelta(hours=SLOW_ACCOUNT_WAIT_H)))
        if n >= SLOW_CHECKS_MAX:
            loop._exclude_clip(conn, clip_id, f"warm-up: platform checks did not finish in {n} tries")
        log_event(cfg, STAGE, "warn", "warm-up waits, platform checks were slow", account_id=account_id, clip_id=clip_id,
                  attempt=n, detail=text[:200], notify_owner=n >= SLOW_CHECKS_MAX)
    else:
        return False
    return True


def after_published(conn: sqlite3.Connection, cfg: Config, account_id: str, post_id: Any, notes: list[str]) -> None:
    """Stop warm-ups when a warm-up went out although the platform reported a claim."""
    found = sorted(((v, n) for n in notes if (v := stored_verdict(n))), key=lambda f: f[0] != "strike")
    if found:
        verdict, notice = found[0]  # a strike in any of them counts
        post = conn.execute("SELECT clip_id FROM posts WHERE id=?", (post_id,)).fetchone()
        stop(conn, cfg, account_id, f"warm-up post {post_id}: {' '.join(notice.split())[:200]}", strike=verdict == "strike",
             marks=(f"{ACTED_KEY}{post_id}", *_claim_mark(conn, post and post["clip_id"])))


def act_on_stored(conn: sqlite3.Connection, cfg: Config, now: datetime) -> None:
    """Act on verdicts the poster stored that nobody acted on, because the process died in between. Runs at the start and
    in every pass before posting. Each verdict counts once: after `allow` an old claim must not stop the account again."""
    for r in conn.execute(
            "SELECT p.id, p.account_id, p.clip_id, p.status, p.error FROM posts p WHERE COALESCE(p.error,'')!='' "
            f"AND p.status!='pending' AND NOT {db.NOT_WARMUP} AND NOT EXISTS (SELECT 1 FROM kv WHERE key='{ACTED_KEY}'||p.id) ORDER BY p.id").fetchall():
        if r["status"] != "failed_safe":
            after_published(conn, cfg, r["account_id"], r["id"], [r["error"]])
        elif not (r["error"].removeprefix("step failed: ").startswith(NOT_DUE) or _checks_slow_prefix(r["error"].removeprefix("step failed: "))):  # those only wait
            after_failed(conn, cfg, r["account_id"], r["clip_id"], r["id"], r["error"], now)


_SITE_REFUSAL_RE = re.compile(
    r"bot check|http (?:401|403|429)|site refused|empty|unreadable|not readable|login wall|redirected to login|"
    r"consent wall|no hydration|hydration script missing|video detail missing|captcha|challenge",
    re.I,
)


def _is_site_refusal(reason: str) -> bool:
    """True when a logged-out check received a bot check, HTTP refusal, or empty/unreadable answer (WU7)."""
    return bool(_SITE_REFUSAL_RE.search(reason or ""))


def _says_hidden(reason: str, platform: str = "youtube") -> bool:
    """A clear logged-out answer that the video does not play. Never a bot check, refusal, network error or empty page."""
    if _is_site_refusal(reason):
        return False
    if platform == "youtube":
        return reason.startswith("playabilityStatus") and "bot check" not in reason
    low = (reason or "").lower()
    return ("http 404" in low or "private" in low or "removed" in low
            or "item not found" in low or "statuscode" in low)


def _blocked(verified: bool, age: timedelta, hidden: timedelta, reason: str, platform: str = "youtube") -> bool:
    """The logged-out answer means a block. `age` since the post, `hidden` since the first such answer in a row."""
    if not _says_hidden(reason, platform):
        return False
    if platform == "youtube" and reason in ("playabilityStatus UNPLAYABLE", "playabilityStatus ERROR"):
        return verified or age >= timedelta(minutes=CONFIRM_MIN)
    if platform != "youtube" and "http 404" in (reason or "").lower():
        return verified or age >= timedelta(minutes=CONFIRM_MIN)
    return hidden >= timedelta(hours=HIDDEN_H) if verified else age >= timedelta(hours=NOT_PUBLIC_H)  # private, age-restricted, offline


def check_blocks(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None, unconfirmed_only: bool = False) -> list[str]:
    """Look at recent warm-ups logged out across supported platforms. One that does not play (blocked, struck, private or
    removed) stops warm-ups on its account. A bot check, refusal or empty answer stops checks for that platform, tells
    the owner once per day in one plain sentence, and waits without evading or falsely blaming the video (WU7)."""
    from . import post as postmod

    now = now or datetime.now(timezone.utc)
    hit: list[str] = []
    refused_platforms: set[str] = set()
    plat_marks = ",".join("?" * len(WARMUP_PLATFORMS))
    for r in conn.execute(
            f"SELECT p.id, p.account_id, p.platform, p.clip_id, p.post_url, p.posted_at, p.error, COALESCE(p.verified_public,0) ok "
            f"FROM posts p WHERE NOT {db.NOT_WARMUP} AND p.platform IN ({plat_marks}) AND p.status='published' AND p.posted_at > ? ORDER BY p.id",
            (*sorted(WARMUP_PLATFORMS), iso(now - timedelta(days=BLOCK_CHECK_DAYS)))).fetchall():
        platform = str(r["platform"] or "youtube").lower()
        if platform in refused_platforms:
            continue
        seen = f"warmup:block_seen:{r['id']}"  # reported once: after `--allow` an old block must not stop the account again
        hidden_key = f"warmup:hidden_since:{r['id']}"
        since = db.kv_time(conn, hidden_key)
        if stopped(conn, r["account_id"]) or (unconfirmed_only and r["ok"] and since is None) or db.kv_get(conn, seen):
            continue
        try:
            ok, reason = postmod.public_check_detail(r["post_url"], stop_on_refusal=True)
        except Exception as e:  # noqa: BLE001  one bad link never ends the look at the others
            log_event(cfg, STAGE, "warn", "a warm-up post could not be checked", post_id=r["id"], account_id=r["account_id"], error=repr(e)[:200])
            continue
        if ok:
            if since is not None:
                db.kv_set(conn, hidden_key, "")
            if not r["ok"]:
                kept = r["error"] if (youtube.copyright_notice(r["error"]) or stored_verdict(r["error"])) else None  # act_on_stored still has to read it
                conn.execute("UPDATE posts SET verified_public=1, error=? WHERE id=?", (kept, r["id"]))
                conn.commit()
            continue
        if _is_site_refusal(reason):
            refused_platforms.add(platform)
            day = _day(cfg, now)
            told_key = f"warmup:check_refused:{platform}"
            notify = db.kv_get(conn, told_key) != day
            if notify:
                db.kv_set(conn, told_key, day)
            names = {"youtube": "YouTube", "tiktok": "TikTok", "instagram": "Instagram"}
            site = names.get(platform, platform)
            log_event(cfg, STAGE, "warn", "public warm-up check stopped on site refusal or empty answer",
                      platform=platform, account_id=r["account_id"], post_id=r["id"], reason=reason[:200],
                      detail=f"{site} refused or returned an empty answer during a public warm-up check ({reason[:80]}), so checks stopped to wait.",
                      notify_owner=notify)
            continue
        posted = pacing._parse_utc(r["posted_at"])  # instants, not wall times: a clock change adds or takes no hour
        at = now if now.tzinfo else pacing._from_naive(now, pacing.zone(cfg))
        age = at - posted if posted else timedelta(0)
        if since is None and _says_hidden(reason, platform):
            since = now
            db.kv_set(conn, hidden_key, iso(now))
        if _blocked(bool(r["ok"]), age, now - since if since is not None else timedelta(0), reason, platform):
            how = "no longer plays" if r["ok"] else "never became public"
            stop(conn, cfg, r["account_id"], f"warm-up post {r['id']} {how} ({reason}: copyright block, strike or removal): {r['post_url']}",
                 marks=(seen, *_claim_mark(conn, r["clip_id"])))
            hit.append(r["account_id"])
    return hit


# ---- status --------------------------------------------------------------------------------------------------------

def status(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> dict[str, Any]:
    """Stock, need and stops per scheduled account, and the skipped list items. Changes nothing."""
    now = now or datetime.now(timezone.utc)
    items, skipped = load_items(cfg)
    accounts = []
    for a in cfg.accounts:
        st = pacing.schedule_state(conn, cfg, a, now)
        if st is not None:
            clips, why = ready(conn, cfg, a)
            accounts.append({"account": a.id, **st, "warmups_ready": len(clips), "warmups_needed": needed(conn, cfg, a, now),
                             "reason": why, "stopped": stopped(conn, a.id), "held": db.kv_get(conn, f"warmup:hold:{a.id}") or None,
                             "damaged": damaged(conn, a.id),
                             "clips": [{"clip": c.id, "title": c.title, "path": c.path} for c, _camp in clips]})
    return {"accounts": accounts, "items": len(items), "skipped": skipped}
