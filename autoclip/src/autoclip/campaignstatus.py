"""Is a Content Rewards campaign accepting submissions? One stored reading per campaign.

A reading is taken from the campaign's PUBLIC detail page, signed out, with no bot browser profile: the page data
status ("active", "paused", ...) and the visible "Status:" line ("Accepting clips", "Not accepting ..."). The campaign
is accepting only when the data status is "active" AND the Status line starts with "Accepting". Anything else is not
accepting, with a short reason built only from those two visible values. Response bodies are never logged or stored.

Stored in the bot's own database: kv `cstatus:<campaign_id>` = JSON {"accepting", "reason", "ts"}.

Seam (every caller looks `read_public` up at call time as `campaignstatus.read_public(...)`, so one monkeypatch
replaces the network read everywhere):
    classify(data_status, status_line, pre_approval=False) -> (accepting, reason)     pure
    read_public(campaign) -> Reading                              the only network read; raises on failure
    record(conn, campaign_id, reading, cfg=None) -> bool          store; True when this is a new pause
    latest(conn, campaign_id) -> Reading | None
    note_unreachable(conn, campaign_id, now) / unreachable_recently(conn, campaign_id, now) -> bool
        a failed read from the posting pass is remembered for UNREACHABLE_RETRY_MINUTES; record() clears it
    limited_reads(attempts=1, timeout_s=10.0)                      context: reads made inside use at most that effort
"""

from __future__ import annotations

import html as _html
import inspect
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from . import db

CAMPAIGN_STATUS_FRESH_MIN = 60  # a reading this young (minutes) needs no new look before posting
CAMPAIGN_STATUS_STALE_H = 6  # an unreadable page: the last reading counts only while younger than this (hours)

KEY_PREFIX = "cstatus:"
MIN_PAYOUT_PREFIX = "minpay:"
UNKNOWN_KEY_PREFIX = "cstatus-unknown:"  # set once the owner was told "status unknown" for a campaign; cleared by record()
UNREACHABLE_KEY_PREFIX = "cstatus-unreachable:"  # value: ISO time of the failed read from the posting pass; cleared by record()
UNREACHABLE_RETRY_MINUTES = 15  # after a failed read the posting pass does not try the network again for this long
POSTING_READ_ATTEMPTS = 1  # a read made right before posting: one attempt ...
POSTING_READ_TIMEOUT_S = 10.0  # ... and at most this long
REASON_MAX = 200
UNKNOWN_REASON = "status unknown"
DRAFT_REASON = "needs draft approval"  # reason of a campaign that wants a draft approved by the brand before posting
PAUSED_REF = "campaign paused: "  # start of the expired submission row the submit step writes on a paused finding
_STATUS_VALUE_MAX = 80


@dataclass
class Reading:
    accepting: bool
    reason: str
    ts: datetime  # timezone-aware UTC
    min_payout_usd: dict[str, float] | None = field(default=None, compare=False)  # AD20, None: not read


def aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _one_line(s: Any, limit: int = _STATUS_VALUE_MAX) -> str:
    return " ".join(str(s or "").split())[:limit]


def classify(data_status: str | None, status_line: str | None, pre_approval: bool = False) -> tuple[bool, str]:
    """(accepting, reason). Accepting iff data_status is exactly "active" (no trimming, no case folding; any padded
    variant, non-string or None is not active) and the status line, trimmed, starts with "Accepting" (case-insensitive;
    a leading "Status:" label is ignored) and `pre_approval` is not exactly True. A campaign that would otherwise accept
    but needs a draft approved first is not accepting with the reason DRAFT_REASON. The reason (at most 200
    characters) is built only from those values."""
    line = _one_line(status_line)
    line = re.sub(r"^status\s*:\s*", "", line, flags=re.I)
    exact = data_status if isinstance(data_status, str) else None
    ds = _one_line(data_status)
    accepting = exact == "active" and line.lower().startswith("accepting")
    if accepting:
        if pre_approval is True:
            return False, DRAFT_REASON
        return True, "accepting"
    reason = f"page status: {ds or 'missing'}; Status line: {line or 'missing'}"
    return False, reason[:REASON_MAX]


# ---- the one network read ---------------------------------------------------------------------------------------

_client: Any = None
_client_tripped_at: float = 0.0
_TRIP_COOLDOWN_S = 900.0


@contextmanager
def use_client(client: Any) -> Iterator[None]:
    """Make read_public use this (polite) client for a while, e.g. the scout run's own client."""
    global _client
    prev = _client
    _client = client
    try:
        yield
    finally:
        _client = prev


def _shared_client() -> Any:
    global _client, _client_tripped_at
    from .scout.http import PoliteClient

    if _client is not None and getattr(_client, "tripped", None):
        if not _client_tripped_at:
            _client_tripped_at = time.monotonic()
        if time.monotonic() - _client_tripped_at < _TRIP_COOLDOWN_S:
            return _client  # the site asked us to stop: keep refusing for a while
        _client, _client_tripped_at = None, 0.0
    if _client is None:
        _client = PoliteClient()
    return _client


def visible_status_line(page_html: str) -> str | None:
    """The value of the page's visible "Status:" line (for example "Accepting clips"), or None. Scripts and styles
    are dropped, tags removed; the line may sit inside a sentence ("... Status: Accepting clips.")."""
    text = re.sub(r"<(script|style)\b.*?</\1\s*>", " ", page_html or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = " ".join(_html.unescape(text).split())
    m = re.search(r"\bStatus\s*:\s*([^.\n]{0,120})", text, re.I)
    if not m:
        return None
    value = m.group(1).strip()
    return value or None


_read_limits: ContextVar[tuple[int, float] | None] = ContextVar("cstatus_read_limits", default=None)


@contextmanager
def limited_reads(attempts: int = POSTING_READ_ATTEMPTS, timeout_s: float = POSTING_READ_TIMEOUT_S) -> Iterator[None]:
    """Reads made inside this block (the posting pass) make at most `attempts` network attempts and wait at most
    `timeout_s` per attempt. Outside it (the scout's scheduled reads) the client keeps its own retries and timeout."""
    token = _read_limits.set((max(1, int(attempts)), float(timeout_s)))
    try:
        yield
    finally:
        _read_limits.reset(token)


def _fetch(client: Any, url: str) -> str:
    limits = _read_limits.get()
    if limits is None:
        return client.get_text(url)
    attempts, timeout_s = limits
    try:
        params = inspect.signature(client.get_text).parameters
    except (TypeError, ValueError):
        params = {}
    if "retries" in params and "timeout" in params:
        return client.get_text(url, retries=attempts - 1, timeout=timeout_s)
    return client.get_text(url)  # a client that cannot take limits is called as before


def read_public(campaign: Any) -> Reading:
    """Read the public detail page of a Content Rewards campaign (no login, no bot profile) and classify it.
    Raises on a network failure, a blocked request or a page without the detail payload. Inside `limited_reads()`
    the request uses one attempt and a short timeout."""
    from .scout import contentrewards as cr

    page = _fetch(_shared_client(), cr.campaign_url(str(campaign.id)))
    detail = cr.parse_detail(page)
    if not isinstance(detail, dict):
        raise ValueError("campaign page has no detail payload")
    status = detail.get("status")
    accepting, reason = classify(status if isinstance(status, str) else None, visible_status_line(page),
                                 pre_approval=cr.parse_pre_approval(detail, str(campaign.id), page))
    return Reading(accepting, reason, datetime.now(timezone.utc), _min_payouts(detail))


def _min_payouts(detail: dict[str, Any]) -> dict[str, float]:
    """AD20: the smallest payment per platform the campaign page states, in dollars."""
    cfg = detail.get("configuration")
    rows = cfg.get("payoutModel") if isinstance(cfg, dict) else None
    out: dict[str, float] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not row.get("platform"):
            continue
        cents = row.get("minPayout")
        if isinstance(cents, (int, float)) and not isinstance(cents, bool) and 0 <= cents < 1e9:
            out[str(row["platform"]).strip().lower()] = round(cents / 100.0, 2)
    return out


def stated_min_payout(conn: sqlite3.Connection, campaign_id: str) -> dict[str, float]:
    """The smallest payments kept from the last page reading, {} when none. Never raises."""
    try:
        d = json.loads(db.kv_get(conn, f"{MIN_PAYOUT_PREFIX}{campaign_id}") or "{}")
        return {str(k): float(v) for k, v in d.items()}
    except Exception:  # noqa: BLE001
        return {}


# ---- storage ----------------------------------------------------------------------------------------------------

def latest(conn: sqlite3.Connection, campaign_id: str) -> Reading | None:
    raw = db.kv_get(conn, f"{KEY_PREFIX}{campaign_id}")
    if not raw:
        return None
    try:
        d = json.loads(raw)
        ts = aware(datetime.fromisoformat(str(d["ts"]).replace("Z", "+00:00")))
        return Reading(bool(d["accepting"]), str(d.get("reason") or "")[:REASON_MAX], ts)
    except (ValueError, KeyError, TypeError):
        return None


def note_unreachable(conn: sqlite3.Connection, campaign_id: str, now: datetime) -> None:
    """Remember that the posting pass failed to read this campaign's public page at `now` (kv cstatus-unreachable:<id>)."""
    db.kv_set(conn, f"{UNREACHABLE_KEY_PREFIX}{campaign_id}", aware(now).isoformat(timespec="seconds"))


def unreachable_recently(conn: sqlite3.Connection, campaign_id: str, now: datetime) -> bool:
    """True iff a failed read is noted for this campaign less than UNREACHABLE_RETRY_MINUTES before `now`. A note from
    the future (the clock moved back), an unreadable value or no note is not recent. Never raises."""
    try:
        raw = db.kv_get(conn, f"{UNREACHABLE_KEY_PREFIX}{campaign_id}")
        if not raw:
            return False
        at = aware(datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00")))
        gap = aware(now) - at
        return timedelta(0) <= gap < timedelta(minutes=UNREACHABLE_RETRY_MINUTES)
    except Exception:  # noqa: BLE001
        return False


def record(conn: sqlite3.Connection, campaign_id: str, reading: Reading, cfg: Any = None, stage: str = "loop") -> bool:
    """Store the reading (kv cstatus:<id>). Returns True when it is a new pause: not accepting after an accepting
    reading or after no reading at all. With `cfg` that transition logs ONE warning event "campaign paused" with the
    campaign id and reason and notifies the owner once; a later reading that is accepting ends the hold (and clears
    the join-time paused flag), so the next pause is a new transition."""
    prev = latest(conn, campaign_id)
    ts = aware(reading.ts)
    conn.execute("DELETE FROM kv WHERE key=?", (f"{UNKNOWN_KEY_PREFIX}{campaign_id}",))  # a successful read ends an unknown episode
    conn.execute("DELETE FROM kv WHERE key=?", (f"{UNREACHABLE_KEY_PREFIX}{campaign_id}",))  # and an unreachable spell
    conn.commit()
    db.kv_set(conn, f"{KEY_PREFIX}{campaign_id}", json.dumps(
        {"accepting": bool(reading.accepting), "reason": str(reading.reason or "")[:REASON_MAX],
         "ts": ts.isoformat(timespec="seconds")}))
    if reading.min_payout_usd is not None:
        db.kv_set(conn, f"{MIN_PAYOUT_PREFIX}{campaign_id}", json.dumps(reading.min_payout_usd, sort_keys=True))
    if reading.accepting:
        # a join-time flag older than this reading is cleared by it
        flag = db.kv_get(conn, f"paused:{campaign_id}")
        if flag is not None:
            try:
                flag_at = aware(datetime.fromisoformat(str(json.loads(flag)["ts"]).replace("Z", "+00:00")))
            except (ValueError, KeyError, TypeError):
                flag_at = None
            if flag_at is None or flag_at <= ts:
                conn.execute("DELETE FROM kv WHERE key=?", (f"paused:{campaign_id}",))
                conn.commit()
        return False
    transition = prev is None or prev.accepting
    if transition and cfg is not None:
        try:
            from .config import log_event

            log_event(cfg, stage, "warning", "campaign paused", campaign_id=campaign_id,
                      reason=str(reading.reason or "")[:REASON_MAX],
                      detail=f"{campaign_id}: {str(reading.reason or '')[:120]}", notify_owner=True)
        except Exception:  # noqa: BLE001  logging never breaks the caller
            pass
    return transition


def age(reading: Reading, now: datetime) -> timedelta:
    """How old a reading is at `now` (never negative)."""
    return max(timedelta(0), aware(now) - aware(reading.ts))


def is_fresh(reading: Reading | None, now: datetime) -> bool:
    return reading is not None and age(reading, now) <= timedelta(minutes=CAMPAIGN_STATUS_FRESH_MIN)


def is_stale(reading: Reading | None, now: datetime) -> bool:
    return reading is None or age(reading, now) >= timedelta(hours=CAMPAIGN_STATUS_STALE_H)


def refresh_joined(conn: sqlite3.Connection, cfg: Any, now: datetime | None = None, skip: set[str] | None = None,
                   client: Any = None) -> dict[str, int]:
    """Re-read the public page of every joined, not ended Content Rewards campaign (even when it is gone from the
    listings and the sitemap, and even when its last reading was not accepting) and record each reading. A failed
    read is logged (no body) and leaves the stored reading as it was. Returns counts: read, failed."""
    from .config import log_event

    now = now or datetime.now(timezone.utc)
    counts = {"read": 0, "failed": 0}
    rows = conn.execute("SELECT id FROM campaigns WHERE status='joined' AND source='contentrewards' ORDER BY id").fetchall()
    ctx = use_client(client) if client is not None else _nullctx()
    with ctx:
        for r in rows:
            cid = r["id"]
            if skip and cid in skip:
                continue
            camp = db.get_campaign(conn, cid)
            if camp is None or _ended(camp, now):
                continue
            if skip is not None:
                skip.add(cid)  # one read per campaign per run, whether it worked or not
            try:
                reading = read_public(camp)  # module global: a monkeypatched read_public is what runs
            except Exception as e:  # noqa: BLE001
                counts["failed"] += 1
                log_event(cfg, "scout", "warn", "campaign status read failed", campaign_id=cid, error=type(e).__name__)
                if getattr(client, "tripped", None):
                    break
                continue
            record(conn, cid, reading, cfg=cfg, stage="scout")
            counts["read"] += 1
    return counts


@contextmanager
def _nullctx() -> Iterator[None]:
    yield


def _ended(camp: Any, now: datetime) -> bool:
    if not getattr(camp, "ends_at", None):
        return False
    try:
        return aware(datetime.fromisoformat(str(camp.ends_at).replace("Z", "+00:00"))) <= aware(now)
    except ValueError:
        return False
