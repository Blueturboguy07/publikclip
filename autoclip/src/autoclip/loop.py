"""The autonomous loop (SPEC section 7).

Schedule: scout every 6 h, one heavy fetch/clip job at a time on a background worker,
post and submit whenever pacing allows, track every 6 h, daily digest file.
Every stage runs inside its own try/except; a stage module that is missing logs an error
and the loop carries on. A PAUSE file stops posting and submitting only.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import importlib
import dataclasses
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import traceback
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from typing import Any, Callable, Iterator

from . import approval_policy, approvals
from . import briefjudge, campaignreads, campaignstatus, captioncheck, clip as clipmod, clipsterbrief, compliance, connections, db, disclosure, exactcaption, fairrules, handcampaign, janitor, joinpolicy, memberrules, niche as nichemod, campaignlogo, requirements, rulelinks, selfupdate, sourceage, submit as submitmod, unpaid, warmup
from .post import browser as post_browser, pacing, schedule, youtube
from .fetch import sha256_file
from .submit import clipster as clipstermod, session_keepalive, vyro as vyromod, window as submit_window
from .config import BANNED_HASHTAGS, Account, Config, iso, load_viral_seeds, log_event
from .types import LIVE_CAMPAIGN_STATUSES, Campaign, ClipRecord, Source

STAGE = "loop"
# Status vocabulary (autoclip.types): campaigns open|gated|picked|joined|done, clips ready|excluded|posting|posted|failed.
LIVE_CAMPAIGN = LIVE_CAMPAIGN_STATUSES
SUBMIT_WINDOW_MIN = 30  # Content Rewards: a post must be submitted within 30 minutes of going live
MAX_FAILS = 3
RETRY_AFTER_FAIL_MIN = 30
FETCH_RETRY_H = 12  # a campaign whose fetch reached MAX_FAILS is tried once more this long after its last failure
CONNECT_REFUSED = "account not connected on Content Rewards"  # start of the expired row's ref when the site refused the account
SUBMIT_RETRY_MIN = 1  # inside the 30 min window a post that is not public yet / not accepted yet is retried every minute
SUBMIT_LATE_RETRY_MIN = 30  # a source with a window over 30 min: from then on one try per half hour, not per minute
SUBMIT_GAP_MIN = 5  # after a submit that really used the marketplace, wait before opening it again (human pace)
RECHECK_EARLY_MIN = 30  # unknown posts are re-read from the profile every 30 min for their first 6 h ...
RECHECK_EARLY_H = 6
RECHECK_LATER_H = 6  # ... then every 6 h
UNKNOWN_LOST_AFTER_H = 24  # still not found after 24 h: status 'lost' (stops blocking the account, owner is told)
ORPHAN_POSTING_MIN_AGE_MIN = 30  # clips stuck in 'posting' with no published/unknown/lost post older than this recover
_ORPHAN_POSTING_KEEP_STATUSES = ("published", "unknown", "lost")
HASHTAG_CAPS = {"instagram": 5, "youtube": 15, "tiktok": 5}  # required tags win over these; going over is logged


# ---- lazy stage calls ---------------------------------------------------------------

STAGE_ERRORS: dict[str, str] = {}  # stage name -> repr of the last exception call_stage swallowed for it
STAGE_EXC: dict[str, BaseException] = {}  # stage name -> the last exception object call_stage swallowed for it
# call_stage failures that selfheal captures by themselves. join and submit know their lane only from the call site
# (the campaign or post source), which the call site hands over with _capture_as, so a failure is counted once.
_SELFHEAL_STAGES = {"scout": "scout", "clip": "render", "fetch": "fetch", "track": "track", "join": "join",
                    "submit": "submit"}
_CAPTURE_AS: dict[str, tuple[dict[str, Any], Callable[[], bool] | None]] = {}  # stage -> (context, gate) of the call in flight


@contextmanager
def _capture_as(stage: str, context: dict[str, Any], gate: Callable[[], bool] | None = None) -> Iterator[None]:
    """While a call_stage for `stage` runs, a raised exception is captured with this context (so the lane is the
    source specific one) and only when `gate()` allows it. call_stage is the single place that counts the failure."""
    _CAPTURE_AS[stage] = (context, gate)
    try:
        yield
    finally:
        _CAPTURE_AS.pop(stage, None)


def _sh_capture(cfg: Config, stage: str, exc: BaseException | None = None, *, conn: sqlite3.Connection | None = None,
                **kw: Any) -> None:
    """Best-effort self-heal capture (autoclip.selfheal). Never raises, never changes the caller's failure path."""
    try:
        from . import selfheal

        own = conn is None
        c = conn if conn is not None else db.connect(cfg)
        try:
            selfheal.capture(c, cfg, stage, exc, **kw)
        finally:
            if own:
                c.close()
    except Exception:  # noqa: BLE001
        pass


def _sh_success(conn: sqlite3.Connection, lane: str) -> None:
    try:
        from . import selfheal

        selfheal.record_success(conn, lane)
    except Exception:  # noqa: BLE001
        pass


def _lane_muted(conn: sqlite3.Connection, cfg: Config, lane: str, now: datetime | None = None,
                note: bool = True) -> str | None:
    """Signature that mutes `lane` (the loop then skips that lane's work), or None. Only ever makes the loop do less.
    With `note` False it only reads: no skip log line, no throttle stamp."""
    try:
        from . import selfheal

        sig = selfheal.lane_muted(conn, lane, cfg)
        if sig and note:
            selfheal.skip_note(cfg, conn, lane, sig, now)
        return sig
    except Exception:  # noqa: BLE001
        return None


_VERDICT_NAMES = ("SourceVerdict", "NoSpeech", "NoUsableClip")


def _is_verdict(exc: BaseException) -> bool:
    """A stage failure that is a verdict about the input (clip.NoSpeech, clip.NoUsableClip), not a fault: never
    captured by self-heal."""
    return any(c.__name__ in _VERDICT_NAMES for c in type(exc).__mro__)


def _has_verdict(conn: sqlite3.Connection, sha256: str) -> bool:
    """The source was judged unclippable (no speech, or no clip passed the profile rules)."""
    return (db.kv_get(conn, f"nospeech:{sha256}") is not None or db.kv_get(conn, f"noclip:{sha256}") is not None)


def call_stage(cfg: Config, stage: str, module: str, func: str, *args: Any, **kwargs: Any) -> tuple[bool, Any]:
    """Import `module.func` lazily and call it. Returns (ok, result); never raises. The text of a swallowed
    exception is kept in STAGE_ERRORS[stage] so a caller that retries can say what went wrong last."""
    try:
        fn = getattr(importlib.import_module(module), func)
    except (ImportError, AttributeError) as e:
        STAGE_ERRORS[stage] = repr(e)
        log_event(cfg, STAGE, "error", f"stage {stage} unavailable: {module}.{func}", error=repr(e))
        return False, None
    try:
        return True, fn(*args, **kwargs)
    except Exception as e:  # noqa: BLE001  (a stage must never kill the loop)
        STAGE_ERRORS[stage] = repr(e)
        STAGE_EXC[stage] = e
        log_event(cfg, STAGE, "error", f"stage {stage} raised", error=repr(e), tb=traceback.format_exc(limit=6))
        if stage in _SELFHEAL_STAGES and not _is_verdict(e):
            ctx, gate = _CAPTURE_AS.get(stage, ({}, None))
            try:
                allowed = gate() if gate is not None else True
            except Exception:  # noqa: BLE001
                allowed = True
            if allowed:
                _sh_capture(cfg, _SELFHEAL_STAGES[stage], e, context=ctx or None)
        return False, None


def run_sync(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run `fn` on a fresh plain thread and wait. The patchright sync API refuses to run inside an asyncio loop;
    a new thread never has one, whatever the caller is running under. Exceptions are re-raised in the caller."""
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["result"] = fn(*args, **kwargs)
        except BaseException as e:  # noqa: BLE001
            box["error"] = e

    t = threading.Thread(target=target, name="autoclip-sync", daemon=False)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box.get("result")


def call_stage_sync(cfg: Config, stage: str, module: str, func: str, *args: Any, with_conn: bool = False) -> tuple[bool, Any]:
    """call_stage on a plain thread. with_conn opens a connection inside that thread (sqlite connections are
    thread bound) and passes `(conn, cfg, *args)`; otherwise the stage gets `(cfg, *args)`."""
    def work() -> tuple[bool, Any]:
        if with_conn:
            c = db.connect(cfg)
            try:
                return call_stage(cfg, stage, module, func, c, cfg, *args)
            finally:
                c.close()
        return call_stage(cfg, stage, module, func, cfg, *args)

    return run_sync(work)


# ---- single instance lock -----------------------------------------------------------------

class LoopLock:
    def __init__(self, path: Path):
        self.path = path
        self.fh: Any = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt

                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            self.fh = None
            return False
        return True

    def release(self) -> None:
        if self.fh:
            try:
                if os.name == "nt":
                    import msvcrt

                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:  # a helper started while we held it has a copy of the file: closing ours alone leaves it locked
                    import fcntl

                    fcntl.flock(self.fh, fcntl.LOCK_UN)
            except OSError:
                pass
            self.fh.close()
            self.fh = None


# ---- schedule helpers ------------------------------------------------------------------

def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.astimezone()


def due(conn: sqlite3.Connection, key: str, every_h: float, now: datetime) -> bool:
    last = db.kv_time(conn, f"last:{key}")
    return last is None or now - _aware(last) >= timedelta(hours=every_h)


def mark_ran(conn: sqlite3.Connection, key: str, ok: bool, every_h: float, now: datetime) -> None:
    """Record a run. A failed run is retried after RETRY_AFTER_FAIL_MIN, not a full interval."""
    t = now if ok else now - timedelta(hours=every_h) + timedelta(minutes=RETRY_AFTER_FAIL_MIN)
    db.kv_set(conn, f"last:{key}", iso(t))


# ---- storage: janitor sweeps and the disk guard ------------------------------------------------------

JANITOR_LAST = "janitor:last"
DISK_NOTIFIED = "disk:notified"  # set while an owner notice for the current low-disk episode is out


def run_janitor(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None, force: bool = False) -> dict[str, Any] | None:
    """Sweep finished data at most every janitor_every_min (kv janitor:last), or right now with `force`.
    Logs one `janitor` event when anything was deleted or failed. Never raises. Returns the sweep result, or None when
    it was not due."""
    try:
        now = now or datetime.now(timezone.utc)
        if not force:
            last = db.kv_time(conn, JANITOR_LAST)
            every = timedelta(minutes=janitor._num(cfg, "janitor_every_min", 30.0))
            if last is not None and now - _aware(last) < every:
                return None
        res = janitor.sweep(conn, cfg, now)
        db.kv_set(conn, JANITOR_LAST, iso(now))
        if res["deleted"] or res["errors"]:
            log_event(cfg, STAGE, "warn" if res["errors"] else "info", "janitor", deleted=len(res["deleted"]),
                      freed_bytes=res["freed_bytes"], errors=len(res["errors"]),
                      first_error=(res["errors"][0] if res["errors"] else None))
        return res
    except Exception as e:  # noqa: BLE001  (cleanup never stops the loop)
        log_event(cfg, STAGE, "error", "janitor crashed", error=repr(e))
        return None


def disk_guard(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> bool:
    """True when fetch and clip work may run. When the disk is low: sweep, tell the owner once per low episode, and
    return False. Logs `disk ok` once when space is back."""
    try:
        if janitor.disk_ok(conn, cfg):
            if db.kv_get(conn, DISK_NOTIFIED) is not None:
                conn.execute("DELETE FROM kv WHERE key=?", (DISK_NOTIFIED,))
                conn.commit()
                log_event(cfg, STAGE, "info", "disk ok", free_gb=round(janitor.free_gb(cfg), 1))
            return True
        run_janitor(conn, cfg, now, force=True)  # maybe the sweep frees enough
        if janitor.disk_ok(conn, cfg):
            if db.kv_get(conn, DISK_NOTIFIED) is not None:
                conn.execute("DELETE FROM kv WHERE key=?", (DISK_NOTIFIED,))
                conn.commit()
                log_event(cfg, STAGE, "info", "disk ok", free_gb=round(janitor.free_gb(cfg), 1))
            return True
        if db.kv_get(conn, DISK_NOTIFIED) is None:
            db.kv_set(conn, DISK_NOTIFIED, iso(now or datetime.now(timezone.utc)))
            free = janitor.free_gb(cfg)
            log_event(cfg, STAGE, "warn",
                      f"disk low: {free:.1f} GB free on {janitor.drive_name(cfg)}; "
                      "downloads and clipping paused until space frees",
                      notify_owner=True, free_gb=round(free, 1))
        return False
    except Exception as e:  # noqa: BLE001  (a broken probe must not stop the loop)
        log_event(cfg, STAGE, "error", "disk guard crashed", error=repr(e))
        return True


# ---- heavy work: join, fetch, then clip; one job at a time -----------------------------------------

def unpostable_ready_count(conn: sqlite3.Connection, now: datetime | None = None) -> int:
    """Ready clips belonging to permanently refused or paused campaigns (excluded from the clip buffer and status ready count)."""
    now = now or datetime.now(timezone.utc)
    total = 0
    for r in conn.execute("SELECT campaign_id, COUNT(*) n FROM clips WHERE status='ready' GROUP BY campaign_id"):
        camp = db.get_campaign(conn, r["campaign_id"]) if r["campaign_id"] else None
        if camp is not None and (_permanently_refused(campaign_block(conn, camp, now))
                                 or campaign_paused(conn, camp, now) is not None):
            total += int(r["n"])
    return total


def _ready_clip_count(conn: sqlite3.Connection, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    total = 0
    reviews = conn.execute("SELECT 1 FROM sqlite_master WHERE name='clip_reviews'").fetchone()
    for row in conn.execute(
        "SELECT campaign_id, COUNT(*) n FROM clips WHERE status='ready' "
        "AND id NOT IN (SELECT clip_id FROM warmups) "
        + ("AND id NOT IN (SELECT clip_id FROM clip_reviews) " if reviews else "") + "GROUP BY campaign_id"
    ):
        camp = db.get_campaign(conn, row["campaign_id"]) if row["campaign_id"] else None
        if camp and (approval_policy.mode(conn, camp.source) == approval_policy.ASK
                     or _permanently_refused(campaign_block(conn, camp, now))
                     or campaign_paused(conn, camp, now) is not None):
            continue
        total += row["n"]
    return total


def per_account_ready_target(cfg: Config, accounts: list[Account] | None = None) -> int:
    """Per-account ready clip target so every active account has dedicated demand instead of one niche hogging a global buffer."""
    active = cfg.active_accounts() if accounts is None else [a for a in accounts if getattr(a, "active", True)]
    buf = max(1, int(getattr(cfg, "clip_buffer", 8) or 1))
    share = buf // max(1, len(active))
    return min(buf, max(4, share))


def account_ready_counts(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime | None = None,
    accounts: list[Account] | None = None,
) -> dict[str, int]:
    """Count eligible ready clips specifically for each active account (platform, niche, only_campaigns, accepting status,
    and non-sound-blocked campaigns via scan_clips without mutating DB state)."""
    now = now or datetime.now(timezone.utc)
    active = cfg.active_accounts() if accounts is None else [a for a in accounts if getattr(a, "active", True)]
    plats = {a.platform for a in active}
    counts: dict[str, int] = {}
    for acct in active:
        cands, _stats = scan_clips(conn, acct, now, active_platforms=plats, mark=False, hold_stopped=False)
        counts[acct.id] = len(cands)
    return counts


def most_starved_accounts(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime | None = None,
    accounts: list[Account] | None = None,
    counts: dict[str, int] | None = None,
) -> list[tuple[Account, int]]:
    """Active accounts ordered from most starved (ready_count == 0 first, then lowest ready_count, tie-broken by account id)."""
    now = now or datetime.now(timezone.utc)
    active = cfg.active_accounts() if accounts is None else [a for a in accounts if getattr(a, "active", True)]
    ready_counts = account_ready_counts(conn, cfg, now, active) if counts is None else counts
    pairs = [(acct, int(ready_counts.get(acct.id, 0))) for acct in active]
    pairs.sort(key=lambda pair: (0 if pair[1] == 0 else 1, pair[1], pair[0].id))
    return pairs


def _clip_target_accounts(
    conn: sqlite3.Connection,
    cfg: Config,
    campaign: Campaign,
    now: datetime | None = None,
) -> list[Account]:
    """Active accounts connected to `campaign`, ordered from most starved to best stocked."""
    ordered = [acct for acct, _n in most_starved_accounts(conn, cfg, now)]
    return nichemod.lane_accounts(ordered, campaign)


STARVED_ACCOUNT_MIN_RESERVE = 4  # dedicated ready-clip reserve per starved account even when global buffer is full
STARVED_HORIZON_H = 12.0


def _account_in_warmup(cfg: Config, acct: Account, now: datetime) -> bool:
    local_day = _aware_utc(now).astimezone(pacing.zone(cfg)).date()
    if acct.schedule_start is not None:
        return local_day < acct.schedule_start
    if acct.created_at is None:
        return False
    age_days = (local_day - acct.created_at).days
    return age_days < pacing._no_post_days(acct)


def _account_is_blocked(conn: sqlite3.Connection, cfg: Config, acct: Account, now: datetime) -> bool:
    block_hours = float(getattr(cfg, "block_hours", 48.0) or 48.0)
    stop_end, _ = db.block_windows(conn, acct.id, block_hours)
    return stop_end is not None and _aware_utc(stop_end) > _aware_utc(now)


def _account_slot_due_within(
    conn: sqlite3.Connection,
    cfg: Config,
    acct: Account,
    now: datetime,
    horizon_h: float = STARVED_HORIZON_H,
) -> tuple[bool, datetime | None]:
    if _account_in_warmup(cfg, acct, now) or _account_is_blocked(conn, cfg, acct, now):
        return False, None
    slot, reason = pacing.explain_next_slot(conn, cfg, acct.id, now)
    if slot is None:
        return False, None
    low_reason = (reason or "").lower()
    if "blocked" in low_reason or "inactive" in low_reason:
        return False, None
    if acct.schedule_start is not None:
        slot_day = _aware_utc(slot).astimezone(pacing.zone(cfg)).date()
        if not schedule.day_targets(acct.schedule_start, slot_day)["paid"]:
            return False, None  # a warm-up day: the slot does not need a paid clip
    slot_utc = _aware_utc(slot)
    now_utc = _aware_utc(now)
    return (slot_utc - now_utc).total_seconds() <= float(horizon_h) * 3600.0, slot_utc


def starved_active_accounts(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime | None = None,
    *,
    ready_counts: dict[str, int] | None = None,
    horizon_h: float = STARVED_HORIZON_H,
) -> list[Account]:
    """Active accounts whose next posting slot is due within `horizon_h` hours (not paused, blocked, or in
    NO_POST_DAYS warmup) AND whose matching ready clip count is 0."""
    now = now or datetime.now(timezone.utc)
    if getattr(cfg, "paused", False):
        return []
    active = cfg.active_accounts()
    if not active:
        return []
    counts = account_ready_counts(conn, cfg, now, active) if ready_counts is None else ready_counts
    starved: list[tuple[datetime, str, Account]] = []
    for acct in active:
        if int(counts.get(acct.id, 0)) > 0:
            continue
        due, slot_utc = _account_slot_due_within(conn, cfg, acct, now, horizon_h=horizon_h)
        if due and slot_utc is not None:
            starved.append((slot_utc, acct.id, acct))
    starved.sort(key=lambda item: (item[0], item[1]))
    return [acct for _slot, _aid, acct in starved]


def clip_allowed(
    conn: sqlite3.Connection,
    cfg: Config,
    campaign: Campaign,
    now: datetime | None = None,
    *,
    ready_counts: dict[str, int] | None = None,
) -> bool:
    """May this campaign's footage be clipped now? The clip buffer is judged per account lane: yes when at least one
    active account the campaign serves (nichemod.lane_accounts, the matching work_order uses) has fewer than
    cfg.clip_buffer ready clips it could post (scan_clips without marking; pacing and waits are not applied), OR
    serves a starved active account below STARVED_ACCOUNT_MIN_RESERVE."""
    now = now or datetime.now(timezone.utc)
    accounts = cfg.active_accounts()
    plats = {a.platform for a in accounts}
    served = nichemod.lane_accounts(accounts, campaign)
    if approval_policy.mode(conn, campaign.source) == approval_policy.ASK:
        return any(approvals.count(conn, acct.id, now) < approvals.LIMIT for acct in served)
    for acct in served:
        if ready_counts is not None and acct.id in ready_counts:
            n_ready = int(ready_counts[acct.id])
        else:
            cands, _stats = scan_clips(conn, acct, now, active_platforms=plats, mark=False, hold_stopped=False)
            n_ready = len(cands)
        if n_ready < cfg.clip_buffer:
            return True
    return False


_buffer_blocked = False  # set by pick_heavy_job: a campaign had footage to clip but every account it serves is at the buffer


def _campaign_live(c: Campaign, now: datetime, conn: sqlite3.Connection | None = None) -> bool:
    if conn is not None and db.paused_flag(conn, c.id, now) is not None:
        return False
    return not campaign_over(c, now, conn)


def campaign_over(c: Campaign, now: datetime, conn: sqlite3.Connection | None = None) -> bool:
    """True when the campaign has ended or its marketplace no longer lists it. A pause alone is not over."""
    if approval_policy.hand_campaign(c.source):
        return handcampaign.expired_reason(c, now) is not None
    if c.ends_at:
        try:
            if _aware(datetime.fromisoformat(c.ends_at.replace("Z", "+00:00"))) < now:
                return True
        except ValueError:
            pass
    return conn is not None and campaign_unlisted(conn, c, now)


def campaign_unlisted(conn: sqlite3.Connection, c: Campaign, now: datetime) -> bool:
    return db.unseen_count(conn, c.id) >= db.UNSEEN_NOT_LIVE and not _reading_open(conn, c, now)


UNSEEN_READING_HOURS = 12


def _reading_open(conn: sqlite3.Connection, c: Campaign, now: datetime) -> bool:
    """True for a joined campaign whose own page said "accepting" within UNSEEN_READING_HOURS. The marketplace list
    leaves out campaigns that are still running, so being absent from it does not close one we are a member of."""
    if c.status != "joined":
        return False
    r = campaignstatus.latest(conn, c.id)
    return r is not None and r.accepting and campaignstatus.age(r, now) <= timedelta(hours=UNSEEN_READING_HOURS)


def _norm_source(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def campaign_paused(conn: sqlite3.Connection, c: Campaign, now: datetime | None = None) -> str | None:
    """Why a Content Rewards campaign's ready clips are held (a reason text), or None. Held while its STORED public
    status reading (campaignstatus) is not accepting, and while a joined campaign carries the join-time paused flag.
    Read only: never fetches and never writes. Other sources and campaigns with no reading are not held here."""
    if _norm_source(c.source) != "contentrewards":
        return None
    r = campaignstatus.latest(conn, c.id)
    if r is not None and not r.accepting:
        return r.reason or "not accepting"
    if c.status == "joined":
        flag = db.paused_flag(conn, c.id, now)
        if flag is not None:
            try:
                flag_at = datetime.fromisoformat(flag["ts"].replace("Z", "+00:00"))
            except ValueError:
                flag_at = None
            if r is not None and r.accepting and flag_at is not None and campaignstatus.aware(r.ts) >= campaignstatus.aware(flag_at):
                return None  # an accepting reading as new as the join-time flag, or newer, beats it
            return flag["text"] or "paused"
    return None


MIN_RULES_CHARS = 20  # a campaign whose page gave less text than this was not really read: never joined


def needs_join(c: Campaign) -> bool:
    """Only Content Rewards hides footage behind a join wall; the other sources are joined by definition."""
    return _norm_source(c.source) == "contentrewards"


# Sources the owner joins by hand for now: the scout reads their public pages, but join and submit stay stubs
# (submit/stubs.py returns needs_owner_join). The picker leaves them alone until the owner marks one joined
# (`autoclip join <id> --owner-joined`), so the loop never errors on them.
OWNER_JOIN_SOURCES: tuple[str, ...] = ()
NEEDS_OWNER_JOIN = "needs_owner_join"


def joins_at_hand_in(c: Campaign) -> bool:
    """CR8: Vyro enrolment happens when the first clip is handed in, so a picked Vyro campaign is worked already."""
    return _norm_source(c.source) == "vyro" and c.status == "picked" and not owner_join_source(c)


def workable(c: Campaign) -> bool:
    """Footage may be fetched and clipped for this campaign."""
    return c.status == "joined" or joins_at_hand_in(c)


def owner_join_source(c: Campaign) -> bool:
    return approval_policy.hand_campaign(c.source) or _norm_source(c.source) in OWNER_JOIN_SOURCES


def _note_owner_join(conn: sqlite3.Connection, cfg: Config, c: Campaign) -> None:
    """Record once per campaign that it waits for the owner to join by hand."""
    key = f"needs_owner_join:{c.id}"
    if db.kv_get(conn, key) is None:
        db.kv_set(conn, key, iso(datetime.now(timezone.utc)))
        log_event(cfg, STAGE, "info", NEEDS_OWNER_JOIN, campaign_id=c.id, source=c.source, url=c.url)


MARKETPLACE_KEYS = {
    "contentrewards": "marketplace:contentrewards",
    "clipster": "marketplace:clipster",
}  # normalised source -> its marketplace account key


def _marketplace_blocked(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> bool:
    return db.blocked_until(conn, "marketplace:contentrewards", cfg.block_hours, now=now) is not None


log = logging.getLogger("autoclip.loop")
_warned_no_accounts = False


def _learned_order(loaded: list[tuple[int, Campaign]], conn: sqlite3.Connection, cfg: Config) -> list[tuple[int, Campaign]]:
    """Re-order candidates by learn.adjusted_score (score times the learned campaign group multiplier), row index as the
    tie break, and renumber so later sorts keep that order. Identity when learning is off, cold or failing: the list
    comes back untouched. Only re-orders rows that already passed the SQL filters; never adds or removes one.
    The profit engine (docs/PROFIT.md, PR8) goes first: when it has a fresh ranking, that order is used instead."""
    try:
        from . import profit

        ranked = profit.order(conn, cfg, [c.id for _i, c in loaded])
        if ranked is not None:
            by_id = {c.id: c for _i, c in loaded}
            if len(by_id) == len(loaded) and sorted(ranked) == sorted(by_id):
                return [(n, by_id[cid]) for n, cid in enumerate(ranked)]
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import learn

        mults = [learn.campaign_multiplier(conn, c, cfg) for _i, c in loaded]
        if all(abs(m - 1.0) < 1e-12 for m in mults):
            return loaded
        order = sorted(range(len(loaded)), key=lambda k: (-(loaded[k][1].score * mults[k]), loaded[k][0]))
        return [(n, loaded[k][1]) for n, k in enumerate(order)]
    except Exception:  # noqa: BLE001
        return loaded


def _in_lane_scope(c: Campaign, accounts: list[Account], plats: set[str], no_account_filter: bool) -> bool:
    """On a platform of the accounts and in a lane some account serves (everything with no_account_filter)."""
    if not no_account_filter:
        if plats and c.platforms and not plats & {p.lower() for p in c.platforms}:
            return False
        if not nichemod.lane_accounts(accounts, c):
            return False  # out of lane: stays in the DB as open, never joined, fetched or clipped
    return True


def _in_scope(c: Campaign, now: datetime, accounts: list[Account], plats: set[str], no_account_filter: bool,
              conn: sqlite3.Connection | None = None) -> bool:
    """Live, on a platform of the accounts and in a lane some account serves (everything with no_account_filter)."""
    if not _campaign_live(c, now, conn):
        return False
    return _in_lane_scope(c, accounts, plats, no_account_filter)


def _permanently_refused(block: str | None) -> bool:
    """A campaign_block reason that will not clear by itself ("requirements: ..." or "required sound"), as opposed to the
    temporary ones (rule pages not read yet)."""
    return bool(block) and (block.startswith(("requirements:", "not allowed:", "owner only:",
                                                    fairrules.BLOCK_PREFIX, fairrules.MARKET_BLOCK_PREFIX,
                                                    "vyro restriction:", "vyro: campaign locked",
                                                    "vyro: application required", "vyro: no open platform reserve",
                                                    "vyro: dedicated fresh profile", "vyro: campaign logo",
                                                    "vyro: required audio", "vyro: paid partnership"))
                            or (block.startswith("Clipster brief:") and "Could not read" not in block and "Needs a look" not in block)
                            or block == "required sound")


def _fetch_exhausted(conn: sqlite3.Connection, campaign_id: str, now: datetime, head: str | None = None) -> bool:
    """Read-only mirror of fetch_allowed's exhaustion test (stamps a legacy missing timestamp when no head exists)."""
    key = f"fail:fetch:{campaign_id}"
    if int(db.kv_get(conn, key, "0") or 0) < MAX_FAILS:
        return False
    cur = _fetch_head(head)
    at = db.kv_time(conn, f"fail:fetch_at:{campaign_id}")
    recorded = db.kv_get(conn, f"fail:fetch_head:{campaign_id}", "") or ""
    if at is None and not cur:
        db.kv_set(conn, f"fail:fetch_at:{campaign_id}", iso(now))
        db.kv_set(conn, f"fail:fetch_head:{campaign_id}", cur)
        return True
    if at is None and not recorded:
        return False  # a counter from before this rule (no time, no head): fetch_allowed retries it at once
    if cur and recorded and cur != recorded:
        return False
    if at is not None and now - _aware_utc(at) >= timedelta(hours=FETCH_RETRY_H):
        return False
    return True


def _noclip_retry_eligible(conn: sqlite3.Connection, c: Campaign, sha256: str, now: datetime,
                           cur_engine_head: str) -> bool:
    if not cur_engine_head or not workable(c) or campaign_block(conn, c, now):
        return False
    if db.kv_get(conn, f"noclip:{sha256}") is None or db.kv_get(conn, f"nospeech:{sha256}") is not None:
        return False
    if conn.execute("SELECT 1 FROM clips WHERE source_sha256=? LIMIT 1", (sha256,)).fetchone():
        return False
    meta = _noclip_meta(conn, sha256)
    try:
        retries = int((meta or {}).get("retries", 0) or 0)
    except (TypeError, ValueError):
        retries = 0
    from_head = str((meta or {}).get("engine_head", "") or "")
    return retries == 0 and cur_engine_head != from_head


def _source_finished(conn: sqlite3.Connection, c: Campaign, src_row: Any, now: datetime, cur_engine_head: str) -> bool:
    sha = src_row["sha256"]
    if _noclip_retry_eligible(conn, c, sha, now, cur_engine_head):
        return False
    if db.kv_get(conn, f"clipped:{sha}") is not None:
        return True
    if conn.execute("SELECT 1 FROM clips WHERE source_sha256=? LIMIT 1", (sha,)).fetchone() is not None:
        return True
    if db.kv_get(conn, f"nospeech:{sha}") is not None:
        return True
    if db.kv_get(conn, f"noclip:{sha}") is not None:
        return True
    if int(db.kv_get(conn, f"fail:clip:{sha}", "0") or 0) >= MAX_FAILS:
        return True
    return False


def _work_order_skip_reason(conn: sqlite3.Connection, c: Campaign, now: datetime, cur_engine_head: str) -> str | None:
    if not _campaign_live(c, now, conn):
        return "not_live"
    if campaign_paused(conn, c, now) is not None:
        return "paused"  # the brand paused it: no join, fetch or clip job until a reading says it accepts again
    if not workable(c):
        if not owner_join_source(c):
            if int(db.kv_get(conn, f"fail:join:{c.id}", "0") or 0) >= MAX_FAILS:
                return "join_exhausted"
            has_src = conn.execute("SELECT 1 FROM sources WHERE campaign_id=? LIMIT 1", (c.id,)).fetchone() is not None
            if not has_src and _fetch_exhausted(conn, c.id, now):
                return "fetch_exhausted"
        return None
    srcs = conn.execute("SELECT * FROM sources WHERE campaign_id=?", (c.id,)).fetchall()
    if not srcs:
        if _fetch_exhausted(conn, c.id, now):
            return "fetch_exhausted"
        return None
    open_srcs = [s for s in srcs if not _source_finished(conn, c, s, now, cur_engine_head)]
    if not open_srcs:
        return "idle"
    return None


JOINED_MIN_BUDGET_LEFT_USD = 250.0


def _joined_budget_left_score(c: Campaign) -> float:
    """The score of a joined campaign that scored 0 only because most of its budget is spent, while at least
    JOINED_MIN_BUDGET_LEFT_USD is still there to be earned; 0 otherwise. That gate is for joining: footage already
    here is still worth clipping until the money is nearly gone."""
    f = c.score_factors or {}
    reasons = f.get("gate_reasons") or []
    if c.status != "joined" or not reasons or not all(str(x).startswith("budget_spent_over") for x in reasons):
        return 0.0
    if float(f.get("budget_remaining") or 0.0) < JOINED_MIN_BUDGET_LEFT_USD:
        return 0.0
    return float(f.get("score_ungated") or 0.0)


def work_order(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None,
               accounts: list[Account] | None = None, no_account_filter: bool = False,
               *, starved_ids: set[str] | None = None) -> list[tuple[str, int, Campaign]]:
    """The picker's campaign work order as (lane, rank in lane, campaign): each campaign is ranked inside its own lane
    (top_n_campaigns per lane), then the lanes are interleaved (every lane's #1 by score, then every lane's #2, ...) so
    no lane starves the others. `accounts` defaults to the active accounts; no_account_filter lists every lane."""
    now = now or datetime.now(timezone.utc)
    accounts = cfg.active_accounts() if accounts is None else accounts
    plats = {a.platform for a in accounts}
    cur_engine_head = selfupdate.engine_head(cfg)
    marks = ",".join("?" * len(LIVE_CAMPAIGN))
    rows = conn.execute(
        f"SELECT * FROM campaigns WHERE status IN ({marks}) AND (score > 0 OR status='joined') ORDER BY score DESC",
        LIVE_CAMPAIGN).fetchall()
    ready_counts: dict[str, int] = (
        account_ready_counts(conn, cfg, now, accounts) if (not no_account_filter and accounts) else {}
    )
    active_starved_ids: set[str] = set(starved_ids) if starved_ids else set()
    target = per_account_ready_target(cfg, accounts) if (not no_account_filter and accounts) else cfg.clip_buffer
    ranked: list[tuple[int, int, int, int, str, Campaign]] = []
    per_lane: dict[str, int] = {}
    joined_per_lane: dict[str, int] = {}
    camps = [c for c in map(db.load_campaign, rows) if c is not None]
    for c in camps:
        c.score = c.score if c.score > 0 else _joined_budget_left_score(c)
    camps = sorted((c for c in camps if c.score > 0), key=lambda c: -c.score)
    loaded = _learned_order(list(enumerate(camps)), conn, cfg)
    # a rule about where the viewers live is allowed but may cost the payout: those campaigns come after the others
    loaded.sort(key=lambda item: bool(requirements.warnings(item[1], _extra_rules(conn, item[1]))))
    vseeds = load_viral_seeds(cfg)
    if vseeds.campaign_priority_overrides or vseeds.deprioritized_campaigns:
        def _seed_sort_key(pos_item: tuple[int, tuple[int, Campaign]]) -> tuple[int, float, int]:
            pos, (_orig_i, camp) = pos_item
            ov = vseeds.campaign_priority_overrides.get(camp.id)
            if ov is not None:
                if ov > 0:
                    return (0, -ov, pos)
                if ov < 0:
                    return (2, -ov, pos)
            if camp.id in vseeds.deprioritized_campaigns:
                return (2, 0.0, pos)
            return (1, 0.0, pos)
        loaded = [item for _, item in sorted(enumerate(loaded), key=_seed_sort_key)]
    for pos, (_orig_idx, c) in enumerate(loaded):
        if not _in_lane_scope(c, accounts, plats, no_account_filter):
            continue
        lane = nichemod.campaign_lane(c)
        served = nichemod.lane_accounts(accounts, c) if (not no_account_filter and accounts) else []
        if served and _norm_source(c.source) == "vyro":
            served = [a for a in served if vyromod.linked(conn, a.handle or "", a.platform)]
        serves_starved = bool(active_starved_ids and any(a.id in active_starved_ids for a in served))
        if per_lane.get(lane, 0) >= cfg.top_n_campaigns:
            # Never let top_n_campaigns of open campaigns crowd out already-joined workable campaigns
            # that can immediately fetch/clip for a starved active account.
            if not (serves_starved and c.status == "joined" and joined_per_lane.get(lane, 0) < 2):
                continue
        block = campaign_block(conn, c, now, cfg=cfg)
        if _permanently_refused(block) or (block and approval_policy.hand_campaign(c.source)):
            continue  # a permanent refusal never takes one of the lane's ranks
        skip_key = f"wo_skip:{c.id}"
        why = _work_order_skip_reason(conn, c, now, cur_engine_head)
        if why is None and not no_account_filter and accounts:
            if c.status != "joined" and owner_join_source(c):
                why = "owner_join"
            elif served:
                wm_ok = False
                rules_txt = _extra_rules(conn, c)
                if all(
                    compliance.check_campaign_for_account(
                        c, a, compliance.get_account_followers(conn, a),
                        watermark_configured=wm_ok, rules_text=rules_txt, conn=conn,
                    )
                    for a in served
                ):
                    why = "compliance"
        if why is not None:
            if db.kv_get(conn, skip_key) != why:
                db.kv_set(conn, skip_key, why)
                log_event(cfg, STAGE, "debug", "work order skip", campaign_id=c.id, why=why)
            continue
        if db.kv_get(conn, skip_key) is not None:
            conn.execute("DELETE FROM kv WHERE key=?", (skip_key,))
            conn.commit()
        rank = per_lane.get(lane, 0)
        per_lane[lane] = rank + 1
        if c.status == "joined":
            joined_per_lane[lane] = joined_per_lane.get(lane, 0) + 1
        if not no_account_filter and accounts:
            min_ready = min((ready_counts.get(a.id, 0) for a in served), default=cfg.clip_buffer)
            starve_tier = -1 if serves_starved else (0 if min_ready == 0 else (1 if min_ready < target else 2))
        else:
            starve_tier, min_ready = 0, 0
        ranked.append((starve_tier, min_ready, rank, pos, lane, c))
    ranked.sort(key=lambda t: (t[0], t[1], t[2], t[3]))
    return [(lane, rank, c) for _tier, _min_ready, rank, _pos, lane, c in ranked]


def report_order(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> tuple[list[tuple[str, int, Campaign]], str]:
    """The work order for display: the picker's own list, plus a label. With no active account the picker idles, so show
    the per-lane candidates as if the configured accounts were active and label them "(accounts inactive)"; with no
    accounts configured at all, list every lane and label "(no accounts configured)"."""
    if cfg.active_accounts():
        return work_order(conn, cfg, now), ""
    if cfg.accounts:
        return work_order(conn, cfg, now, accounts=list(cfg.accounts)), "(accounts inactive)"
    return work_order(conn, cfg, now, accounts=[], no_account_filter=True), "(no accounts configured)"


def _fetch_head(head: str | None) -> str:
    return head if head is not None else selfupdate.ops_head()


def note_fetch_failure(conn: sqlite3.Connection, campaign_id: str, now: datetime | None = None,
                       head: str | None = None) -> int:
    """Count one failed fetch and stamp it with the time and the ops repo HEAD (the code that failed)."""
    now = now or datetime.now(timezone.utc)
    n = db.kv_incr(conn, f"fail:fetch:{campaign_id}")
    db.kv_set(conn, f"fail:fetch_at:{campaign_id}", iso(now))
    db.kv_set(conn, f"fail:fetch_head:{campaign_id}", _fetch_head(head))
    return n


def fetch_allowed(conn: sqlite3.Connection, cfg: Config, campaign_id: str, now: datetime | None = None,
                  head: str | None = None) -> bool:
    """May `campaign_id` be fetched now? Yes while it has failed fewer than MAX_FAILS times. After that: once
    FETCH_RETRY_H hours after its last failure (one more try; a failure re-exhausts it), and immediately, with the
    counter reset, when the ops repo HEAD differs from the HEAD recorded at its last failure (new code may have fixed
    it). A counter with no recorded head or time (from before this rule) counts as old code: retried at once when the
    repo head is readable; with no readable head (the test suite) it is stamped now and waits the full window."""
    now = now or datetime.now(timezone.utc)
    key = f"fail:fetch:{campaign_id}"
    if int(db.kv_get(conn, key, "0") or 0) < MAX_FAILS:
        return True
    cur = _fetch_head(head)
    at = db.kv_time(conn, f"fail:fetch_at:{campaign_id}")
    recorded = db.kv_get(conn, f"fail:fetch_head:{campaign_id}", "") or ""
    if at is None and not cur:
        # legacy counter and no way to read the repo head: wait the full window from now
        db.kv_set(conn, f"fail:fetch_at:{campaign_id}", iso(now))
        db.kv_set(conn, f"fail:fetch_head:{campaign_id}", cur)
        return False
    if cur and cur != recorded:  # no recorded head (a counter from before this rule) counts as "differs"
        db.kv_set(conn, key, 0)
        db.kv_set(conn, f"fail:fetch_head:{campaign_id}", cur)
        log_event(cfg, STAGE, "info", "fetch retried: new code since the last failure", campaign_id=campaign_id)
        return True
    if at is not None and now - _aware_utc(at) >= timedelta(hours=FETCH_RETRY_H):
        db.kv_set(conn, key, MAX_FAILS - 1)
        log_event(cfg, STAGE, "info", "fetch retried: failure window passed", campaign_id=campaign_id)
        return True
    return False


def _aware_utc(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


KEEPALIVE_CHECK_EVERY_S = 60.0  # in-memory tick guard so 30s ticks stay <1ms
ONDEMAND_REFRESH_MIN = 10  # minimum gap between on-demand needs_login session refreshes per marketplace

_SOUND_REJECTION_RE = re.compile(
    r"(required\s+sound\s+missing"
    r"|approved\s+sounds?\s+only"
    r"|must\s+use\s+(?:an?\s+|one\s+of\s+(?:the\s+)?(?:campaign'?s?\s+)?)?approved\s+sounds?"
    r"|missing\s+required\s+(?:audio|sound)"
    r"|required\s+(?:audio|sound)\s+(?:is\s+)?missing"
    r"|requires?\s+(?:an?\s+|one\s+of\s+(?:the\s+)?)?approved\s+sounds?)",
    re.I,
)


def is_campaign_sound_rejection(reason: str) -> bool:
    """True when `reason` indicates a campaign-wide required-sound / approved-sound rejection."""
    text = str(reason or "").strip()
    return bool(text and _SOUND_REJECTION_RE.search(text))


def quarantine_sound_blocked_campaign(conn: sqlite3.Connection, campaign_id: str, reason: str) -> int:
    """Persist `kv[campaign_sound_blocked:<id>]` and mark remaining ready clips for `campaign_id` excluded.
    Returns the number of ready clips quarantined. Swapped arguments raise before anything is written (CR9)."""
    if not (hasattr(conn, "execute") and isinstance(campaign_id, str) and campaign_id and isinstance(reason, str)):
        raise TypeError("quarantine_sound_blocked_campaign(conn, campaign_id: str, reason: str)")
    clean_reason = (str(reason or "").strip() or "required sound missing")[:300]
    db.kv_set(conn, f"campaign_sound_blocked:{campaign_id}", clean_reason)
    rows = conn.execute(
        "SELECT id FROM clips WHERE campaign_id=? AND status='ready'",
        (campaign_id,),
    ).fetchall()
    excl_reason = f"campaign_sound_blocked: {clean_reason}"[:200]
    count = 0
    for row in rows:
        _exclude_clip(conn, str(row["id"]), excl_reason)
        count += 1
    return count


def sound_blocked(conn: sqlite3.Connection, campaign_id: str, now: datetime | None = None) -> bool:
    """True while the site is known to refuse this campaign's clips for lack of an approved sound (kv
    requires_sound:<id>, 7 days). campaign_block treats it as one reason to leave the campaign alone."""
    return db.sound_flag_live(conn, campaign_id, now)


def _extra_rules(conn: sqlite3.Connection, campaign: Campaign) -> str:
    """Rule page text and member page text of the campaign, one block for requirements.blocking and .warnings."""
    return "\n".join(t for t in (rulelinks.text(conn, campaign), memberrules.text(conn, campaign)) if t)


def with_rules(conn: sqlite3.Connection, campaign: Campaign, platform: str = "") -> Campaign:
    """The campaign with what its linked rule pages and per-platform mention rules say added in memory (never saved):
    demanded hashtags, per-platform mentions, and clip length limits when the campaign itself states none."""
    rules = _extra_rules(conn, campaign)
    if approval_policy.pasted_campaign(campaign):
        rules = f"{campaign.brief_text}\n{rules}"
    plat_mentions = disclosure.mentions_for_platform(campaign, platform) if platform else list(campaign.required_mentions or [])
    if not rules:
        if plat_mentions != list(campaign.required_mentions or []):
            return replace(campaign, required_mentions=plat_mentions)
        return campaign
    have = {_tag(t).lower() for t in campaign.required_tags or []}
    extra_tags, extra_mentions = requirements.rule_tags(rules), requirements.rule_mentions(rules)
    if clipsterbrief.applies(campaign):
        extra_tags, extra_mentions = clipsterbrief.rule_tags_and_mentions(campaign, rules)
    new = [t for t in extra_tags if t.lower() not in have]
    tagged = {str(m).lower() for m in plat_mentions}
    mentions = [m for m in extra_mentions if m.lower() not in tagged]
    lo, hi = compliance.extract_length_limits(rules)
    # rule pages also talk about hooks and "8 to 10 seconds works best": only plausible whole-clip limits count
    lo, hi = (lo if lo is not None and lo >= 5 else None), (hi if hi is not None and hi >= 30 else None)
    own_lo, own_hi = campaign.min_length_s, campaign.max_length_s
    lo = own_lo if own_lo is not None else lo
    if platform == "youtube":  # "15 seconds on TikTok and Instagram, 30 seconds on Shorts"
        lo = max((x for x in (lo, requirements.shorts_min_seconds(rules)) if x is not None), default=None)
    return replace(campaign, required_tags=[*(campaign.required_tags or []), *new],
                   required_mentions=[*plat_mentions, *mentions],
                   min_length_s=lo, max_length_s=own_hi if own_hi is not None else hi)


def campaign_checklist(conn: sqlite3.Connection, campaign: Campaign) -> list[dict]:
    if not clipsterbrief.applies(campaign):
        return []
    rules = _extra_rules(conn, campaign)
    return briefjudge.checklist(
        conn, campaign, rules, unread=rulelinks.unread(conn, campaign),
        has_visual=bool(clipsterbrief.visual(campaign, rules) and campaignlogo.artwork_for_brief(conn, campaign, rules)),
        footage_issue=rulelinks.footage_problem(conn, campaign),
    )


def campaign_block(conn: sqlite3.Connection, campaign: Campaign, now: datetime | None = None, cfg: Config | None = None) -> str | None:
    """Short reason this campaign must not be worked, else None: a requirement the bot cannot satisfy (requirements.blocking:
    a warning-only code such as audience_requirement never refuses; reason "requirements: <code>[, <code>]") or a live
    required-sound flag (reason "required sound"); requirements come first (computed over the brief, the linked rule pages and the member page text), then a linked rule page that has
    not been read ("rules link not read: <url>"; rulelinks stores the pages, this function never fetches), then a
    joined Content Rewards campaign whose member page has not been read ("member rules not read"). The ONE answer the heavy picker, the clip scan and the status share. A blocked campaign is never joined,
    fetched, clipped or posted, its ready clips do not fill the clip buffer, and nothing about it is changed."""
    rules = _extra_rules(conn, campaign)
    logo_block = campaignlogo.campaign_refusal(conn, campaign.id)
    if logo_block and clipsterbrief.applies(campaign) and clipsterbrief.data(campaign):
        current = campaignlogo.logo_status(conn, campaign.id) or {}
        if current.get("brief_revision") != clipsterbrief.revision(campaign, rules):
            logo_block = None
    if logo_block:
        return logo_block
    never_row = conn.execute("SELECT value FROM kv WHERE key=?", (f"{joinpolicy.NEVER_PREFIX}{campaign.id}",)).fetchone()
    if never_row is not None:
        return f"not allowed: {never_row[0]}"
    if topic_why := joinpolicy.topic(campaign, rules, conn=conn):
        return f"not allowed: {topic_why}"
    if logo_hold := campaignlogo.campaign_hold(conn, campaign.id):
        return logo_hold
    if beyond := campaignreads.cannot(campaign):
        return ", ".join(beyond)
    brief_rows = campaign_checklist(conn, campaign)
    first = clipsterbrief.blocking_row(brief_rows)
    if first and first["category"] != "review":
        return f"Clipster brief: {first['reason']}"
    codes = requirements.blocking(campaign, rules, has_logo=campaignlogo.has_logo(conn, campaign.id))
    if first and not codes:  # a line only the owner can judge; a requirement no answer can lift is named instead
        return f"Clipster brief: {first['reason']}"
    if codes:
        if approval_policy.pasted_campaign(campaign):
            if codes[0] == "account_minimum" and campaign.min_followers:
                return f"The rules require at least {campaign.min_followers:,} followers."
            return requirements.DESCRIPTIONS[codes[0]]
        return "requirements: " + ", ".join(codes)
    policy = joinpolicy.block(conn, campaign, rules)
    if policy:  # a topic the owner never works for, or legal terms only the owner can accept
        return policy
    unfair = fairrules.block(conn, campaign, rules)
    if unfair:  # the brand could refuse the clip after the views are in, or this marketplace gets no new clips
        return unfair
    vyro_why = vyromod.campaign_block_reason(conn, campaign, cfg=cfg)
    if vyro_why:
        return vyro_why
    if cfg is not None and (missing := clipmod.missing_hook_options(cfg, campaign, rules)):
        return f"engine does not support {', '.join(missing)}"
    unread = rulelinks.unread(conn, campaign)
    if unread:  # the rules sit on a linked page that has not been read (yet): not worked until it has been read and passes
        return f"rules link not read: {unread[0]}"
    doc = db.kv_get(conn, f"{rulelinks.DOC_PREFIX}{campaign.id}")
    if doc:  # a document sat among its footage links: most likely its rules, and nothing here reads it
        return f"rules link not read: {doc}"
    if memberrules.needed(conn, campaign):  # the rules are shown to members only: not worked until that page was read
        return "member rules not read"
    if sound_blocked(conn, campaign.id, now) or db.kv_get(conn, f"campaign_sound_blocked:{campaign.id}") is not None:
        return "required sound"
    if approval_policy.pasted_campaign(campaign):
        return handcampaign.work_problem(conn, campaign, cfg)
    return None


def _note_blocked(conn: sqlite3.Connection, cfg: Config, c: Campaign, reason: str) -> None:
    """Once per joined campaign, the first time it is found blocked: one plain warn event ("joined campaign blocked")
    and one owner notice naming the reason in plain words (skipped when flag_requires_sound already told the owner)."""
    key = f"notified:blocked:{c.id}"
    if db.kv_get(conn, key) is not None:
        return
    db.kv_set(conn, key, iso(datetime.now(timezone.utc)))
    log_event(cfg, STAGE, "warn", "joined campaign blocked", campaign_id=c.id, reason=reason)
    if reason == "required sound" and db.kv_get(conn, f"notified:requires_sound:{c.id}") is not None:
        return
    words = (" ".join(requirements.describe(code) for code in requirements.blocking(c, _extra_rules(conn, c)))
             if reason.startswith("requirements")
             else fairrules.describe([x.strip() for x in reason.partition(":")[2].split(",")])
             if reason.startswith(fairrules.BLOCK_PREFIX)
             else "New clips for this marketplace are off."
             if reason.startswith(fairrules.MARKET_BLOCK_PREFIX)
             else "This kind of campaign is never worked."
             if reason.startswith("not allowed")
             else "Its rules hold the clipper legally liable, so accepting them is your decision."
             if reason.startswith("owner only")
             else "Its rules are on a linked page that could not be read, so they are not known."
             if reason.startswith("rules link")
             else "Its rules are shown to members only and have not been read yet, so they are not known."
             if reason.startswith("member rules")
             else reason
             if reason.startswith(("vyro", "link ", "Clipster brief:"))
             else "The site refuses its clips without one of the campaign's approved sounds, which this bot cannot add.")
    log_event(cfg, STAGE, "warn", f"{c.title or c.id}: joined but not worked, its posts could not earn. {words}",
              campaign_id=c.id, reason=reason, notify_owner=True)


def refresh_rule_links(conn: sqlite3.Connection, cfg: Config, now: datetime, get: Callable[[str], tuple[int, str]] | None = None,
                       limit: int = 10) -> int:
    """Read the rule pages the briefs of live campaigns link to (rulelinks.refresh), worked campaigns (picked, joined)
    first, then open ones by score; stops after `limit` campaigns had links fetched and returns that number. Never
    raises: an error is logged as a warn event and the pass ends."""
    done = 0
    try:
        marks = ",".join("?" * len(LIVE_CAMPAIGN))
        rows = conn.execute(f"SELECT * FROM campaigns WHERE status IN ({marks}) OR (source='clipster' AND status='gated') "
                            "ORDER BY CASE WHEN status IN ('picked','joined') THEN 0 WHEN status='open' THEN 1 ELSE 2 END, "
                            "score DESC", LIVE_CAMPAIGN).fetchall()
        for r in rows:
            if done >= limit:
                break
            c = db.load_campaign(r)
            if c is None:
                continue
            due = rulelinks.due(conn, c, now)
            if due:
                rulelinks.refresh(conn, c, now, get)
            classified = clipsterbrief.applies(c) and briefjudge.classify(
                conn, cfg, c, _extra_rules(conn, c), unread=rulelinks.unread(conn, c),
            )
            if due or classified:
                done += 1
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "warn", "rule link refresh failed", error=repr(e))
    return done


def refresh_campaign_logos(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime,
    limit: int = 5,
) -> int:
    """Find and store missing campaign logos for logo-demanding live or logo-gated campaigns,
    at most once per campaign per 24 hours (campaignlogo.CHECK_TTL). When a logo is stored,
    re-scores the campaign immediately so it can be joined on this pass. Never raises."""
    from .profit import market
    from .scout.scoring import Priors, score as score_campaign

    done = 0
    try:
        marks = ",".join("?" * len(LIVE_CAMPAIGN))
        rows = conn.execute(
            f"SELECT * FROM campaigns WHERE status IN ({marks}) "
            "ORDER BY CASE WHEN status='open' THEN 1 ELSE 0 END, score DESC",
            LIVE_CAMPAIGN,
        ).fetchall()
        gated_rows = conn.execute(
            "SELECT * FROM campaigns WHERE status='gated' "
            "AND (json LIKE '%requirements_unmet:required_logo%' OR json LIKE '%requirements_unmet:required_overlay%' "
            "OR json LIKE '%logo could not be read or recognised%') "
            "ORDER BY fetched_at DESC"
        ).fetchall()
        seen_ids = {r["id"] for r in rows}
        rows.extend(r for r in gated_rows if r["id"] not in seen_ids)
        priors = Priors.from_cfg(cfg)
        for r in rows:
            if done >= limit:
                break
            c = db.load_campaign(r)
            if c is None or approval_policy.hand_campaign(c.source):
                continue
            rules = _extra_rules(conn, c)
            if campaignreads.policy_refusal(conn, c) and not campaignlogo.campaign_hold(conn, c.id):
                continue  # refused for good: no logo can lift it
            if not campaignlogo.due(conn, c, now=now, extra_text=rules):
                continue
            if clipsterbrief.applies(c):
                chk_rows = briefjudge.checklist(
                    conn, c, rules, unread=rulelinks.unread(conn, c), has_visual=True
                )
                if any(row.get("category") == "cannot" for row in chk_rows):
                    continue
            # Do not spend network finding a logo for a campaign blocked by another unrelated gate
            if c.status == "gated":
                gates = list(((c.score_factors or {}).get("gate_reasons") or []))
                other_gates = [
                    g for g in gates
                    if g not in ("requirements_unmet:required_logo", "requirements_unmet:required_overlay")
                    and "logo could not be read or recognised" not in g
                ]
                if other_gates:
                    continue
            res = campaignlogo.refresh(conn, cfg, c, extra_text=rules, now=now)
            done += 1
            if res and res.get("status") in ("found", "refused", "unjudged"):
                campaignreads.stamp(conn, c)
                updated = score_campaign(market.fill_terms(conn, c, now), cfg, now=now, priors=priors,
                                         has_logo=campaignlogo.has_logo(conn, c.id))
                new_status = "gated" if updated.score_factors.get("gated") else (
                    c.status if c.status in ("picked", "joined") else "open"
                )
                updated.status = new_status
                updated.fetched_at = c.fetched_at
                conn.execute(
                    "UPDATE campaigns SET json=?, score=?, status=? WHERE id=?",
                    (updated.to_json(), updated.score, new_status, c.id),
                )
                conn.commit()
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "warn", "campaign logo refresh failed", error=repr(e))
    return done


MEMBER_RETRY = timedelta(hours=1)


def refresh_member_rules(conn: sqlite3.Connection, cfg: Config, now: datetime,
                         reader: Callable[[Any, str], Any] | None = None, limit: int = 2) -> int:
    """Read the member page of joined Content Rewards campaigns that have no stored member rules (memberrules.needed),
    most posts first, then title, and store the text. `reader(cfg, url)` returns an object with status and text
    (default contentrewards.read_member_page on a plain thread). Stops the pass at the first "blocked" or "paused"
    answer; "not_joined" and "failed_safe" store nothing and that campaign is tried again an hour later at the
    earliest. At most `limit` campaigns are tried; returns how many were read and stored. Never raises: an error is a
    warn event and the pass ends."""
    done = 0
    tried = 0
    try:
        if reader is None:
            def reader(cfg_: Any, url: str) -> Any:  # noqa: F811
                from .submit import contentrewards

                return run_sync(contentrewards.read_member_page, cfg_, url)
        marks = ",".join("?" * len(LIVE_CAMPAIGN))
        rows = conn.execute(f"SELECT * FROM campaigns WHERE status IN ({marks})", LIVE_CAMPAIGN).fetchall()
        posts = {r["campaign_id"]: int(r["n"]) for r in conn.execute(
            "SELECT c.campaign_id, COUNT(*) n FROM posts p JOIN clips c ON c.id=p.clip_id GROUP BY c.campaign_id")}
        need = [c for c in (db.load_campaign(r) for r in rows) if c is not None and memberrules.needed(conn, c)]
        need.sort(key=lambda c: (-posts.get(c.id, 0), c.title or "", c.id))
        for c in need:
            if tried >= limit:
                break
            key = f"memberrules_tried:{c.id}"
            at = db.kv_get(conn, key)
            if at:
                try:
                    if _aware_utc(now) - _aware_utc(datetime.fromisoformat(at)) < MEMBER_RETRY:
                        continue
                except ValueError:
                    pass
            tried += 1
            res = reader(cfg, c.url)
            status = getattr(res, "status", "failed_safe")
            if status in ("blocked", "paused"):
                break
            text = getattr(res, "text", "") or ""
            if status == "ok" and text:
                memberrules.store(conn, c.id, text, now)
                conn.execute("DELETE FROM kv WHERE key=?", (key,))  # no retry marker after a successful read
                conn.commit()
                done += 1
                log_event(cfg, STAGE, "info", "member rules read", campaign_id=c.id, chars=len(text))
            else:
                db.kv_set(conn, key, iso(_aware_utc(now)))
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "warn", "member rules refresh failed", error=repr(e))
    return done


def _note_refused_joined(conn: sqlite3.Connection, cfg: Config, now: datetime, accounts: list[Account]) -> None:
    """Permanently refused campaigns are not in the work order, so their one-time "joined campaign blocked" note comes
    from here: every joined, live, in-lane campaign not yet noted is checked, wherever its score ranks."""
    plats = {a.platform for a in accounts}
    for r in conn.execute("SELECT * FROM campaigns WHERE status='joined'").fetchall():
        if db.kv_get(conn, f"notified:blocked:{r['id']}") is not None:
            continue  # already noted: no refusal check needed
        c = db.load_campaign(r)
        if c is None or not _in_scope(c, now, accounts, plats, False, conn):
            continue
        block = campaign_block(conn, c, now)
        if _permanently_refused(block):
            _note_blocked(conn, cfg, c, block)


def _note_owner_join_open(conn: sqlite3.Connection, cfg: Config, now: datetime, accounts: list[Account]) -> None:
    """Unjoined owner-join campaigns (such as Vyro) do not hold top_n_campaigns slots in work_order, so their
    one-time needs_owner_join notice runs here for every live, unblocked, unpaused, in-scope open campaign."""
    plats = {a.platform for a in accounts}
    wm_ok = False
    for r in conn.execute("SELECT * FROM campaigns WHERE status IN ('open', 'picked') AND score > 0").fetchall():
        cid = r["id"]
        if db.kv_get(conn, f"needs_owner_join:{cid}") is not None:
            continue
        c = db.load_campaign(r)
        if c is None or not owner_join_source(c):
            continue
        if not _in_scope(c, now, accounts, plats, False, conn):
            continue
        if campaign_block(conn, c, now) is not None or campaign_paused(conn, c, now) is not None:
            continue
        if len((c.brief_text or "").strip()) < MIN_RULES_CHARS:
            continue
        served = nichemod.lane_accounts(accounts, c)
        if not served:
            continue
        rules_txt = _extra_rules(conn, c)
        if all(
            compliance.check_campaign_for_account(
                c, a, compliance.get_account_followers(conn, a),
                watermark_configured=wm_ok, rules_text=rules_txt, conn=conn,
            )
            for a in served
        ):
            continue
        _note_owner_join(conn, cfg, c)


def _note_idle_joined(conn: sqlite3.Connection, cfg: Config, now: datetime, accounts: list[Account]) -> None:
    """Idle joined campaigns are not in the work order, so their one-time nospeech/noclip owner notices run here."""
    plats = {a.platform for a in accounts}
    for r in conn.execute("SELECT * FROM campaigns WHERE status='joined'").fetchall():
        cid = r["id"]
        if (db.kv_get(conn, f"nospeech_notified:{cid}") is not None
                and db.kv_get(conn, f"noclip_notified:{cid}") is not None):
            continue
        c = db.load_campaign(r)
        if c is None or not _in_scope(c, now, accounts, plats, False, conn) or campaign_block(conn, c, now):
            continue
        srcs = conn.execute("SELECT sha256 FROM sources WHERE campaign_id=?", (cid,)).fetchall()
        if srcs:
            _note_all_nospeech(conn, cfg, c, srcs)
            _note_all_noclip(conn, cfg, c, srcs)


def _noclip_meta(conn: sqlite3.Connection, sha256: str) -> dict[str, Any] | None:
    raw = db.kv_get(conn, f"noclip_meta:{sha256}")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _write_noclip_verdict(conn: sqlite3.Connection, cfg: Config, sha256: str, reason: str,
                          counts: dict[str, int] | None = None, now: datetime | None = None,
                          retries_override: int | None = None) -> None:
    prev = _noclip_meta(conn, sha256)
    try:
        prev_retries = int((prev or {}).get("retries", 0) or 0)
    except (TypeError, ValueError):
        prev_retries = 0
    if retries_override is not None:
        retries = retries_override
    elif db.kv_get(conn, f"noclip_retry:{sha256}") is not None:
        retries = prev_retries + 1
    else:
        retries = 0
    clean_counts: dict[str, int] = {}
    for k, v in (counts or {}).items():
        try:
            iv = int(v)
        except (TypeError, ValueError):
            continue
        if isinstance(k, str) and k and iv > 0:
            clean_counts[k] = iv
    meta = {
        "counts": clean_counts,
        "engine_head": selfupdate.engine_head(cfg),
        "retries": retries,
        "ts": iso(now),
    }
    db.kv_set(conn, f"noclip:{sha256}", reason)
    db.kv_set(conn, f"noclip_meta:{sha256}", json.dumps(meta, sort_keys=True))


def _needs_retry_fetch(conn: sqlite3.Connection, src_row: Any) -> bool:
    sha = src_row["sha256"]
    return (db.kv_get(conn, f"noclip_retry:{sha}") is not None
            and not (src_row["path"] and Path(src_row["path"]).exists()))


def _spend_missing_retry(conn: sqlite3.Connection, cfg: Config, sha256: str, now: datetime | None = None) -> None:
    _write_noclip_verdict(conn, cfg, sha256, "footage gone, cannot retry", {}, now=now, retries_override=1)


def _spend_exhausted_missing_retries(conn: sqlite3.Connection, cfg: Config, c: Campaign,
                                     now: datetime | None = None) -> None:
    if fetch_allowed(conn, cfg, c.id, now):
        return
    srcs = conn.execute("SELECT sha256, path FROM sources WHERE campaign_id=?", (c.id,)).fetchall()
    marked = False
    for s in srcs:
        sha = s["sha256"]
        if (db.kv_get(conn, f"clipped:{sha}") is None and not _has_verdict(conn, sha)
                and _needs_retry_fetch(conn, s)):
            _spend_missing_retry(conn, cfg, sha, now=now)
            marked = True
    if marked:
        _note_all_noclip(conn, cfg, c, srcs)


def _requeue_noclip_retries(conn: sqlite3.Connection, cfg: Config, ranked: list[tuple[str, int, Campaign]],
                            now: datetime) -> None:
    cur_head = selfupdate.engine_head(cfg)
    if not cur_head:
        return
    for _lane, _rank, c in ranked:
        if not workable(c) or campaign_block(conn, c, now):
            continue
        for s in conn.execute("SELECT sha256 FROM sources WHERE campaign_id=?", (c.id,)).fetchall():
            sha = s["sha256"]
            if db.kv_get(conn, f"noclip:{sha}") is None or db.kv_get(conn, f"nospeech:{sha}") is not None:
                continue
            if conn.execute("SELECT 1 FROM clips WHERE source_sha256=? LIMIT 1", (sha,)).fetchone():
                continue
            meta = _noclip_meta(conn, sha)
            try:
                retries = int((meta or {}).get("retries", 0) or 0)
            except (TypeError, ValueError):
                retries = 0
            from_head = str((meta or {}).get("engine_head", "") or "")
            if retries != 0 or cur_head == from_head:
                continue
            conn.executemany("DELETE FROM kv WHERE key=?",
                             [(f"noclip:{sha}",), (f"clipped:{sha}",), (f"fail:clip:{sha}",)])
            conn.commit()
            db.kv_set(conn, f"noclip_retry:{sha}",
                      json.dumps({"from_head": from_head, "to_head": cur_head, "ts": iso(now)}, sort_keys=True))
            log_event(cfg, STAGE, "info", "noclip source retried: new engine code",
                      campaign_id=c.id, sha256=sha, from_head=from_head, to_head=cur_head)


def pick_heavy_job(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None,
                   allow_clip: bool = True) -> tuple[str, Any] | None:
    """Next ('join', campaign), ('fetch', campaign) or ('clip', (source, campaign)) by campaign score, or None.

    Campaign path: open -> picked -> joined -> fetch -> clip. With `allow_clip` False (the clip buffer is full) a
    campaign that has footage to clip is passed over, so the campaigns ranked below it still get their join or fetch;
    otherwise one campaign with unclipped footage would hold the picker on a job that cannot run, every tick.
    Whether a campaign may be clipped is decided per account lane by clip_allowed (the clip buffer of the accounts it
    serves), so full music accounts never stop the gaming footage from being clipped.
    When there are candidates but nothing is picked, one debug line says why for each of them."""
    now = now or datetime.now(timezone.utc)
    global _buffer_blocked
    _buffer_blocked = False
    accounts = cfg.active_accounts()
    if not accounts:
        global _warned_no_accounts
        if not _warned_no_accounts:
            _warned_no_accounts = True
            log.info("no active accounts, nothing to pick")
        return None
    _warned_no_accounts = False
    ready_counts = account_ready_counts(conn, cfg, now, accounts)
    starved_accts = starved_active_accounts(conn, cfg, now, ready_counts=ready_counts)
    starved_ids = {a.id for a in starved_accts}
    ranked = work_order(conn, cfg, now, accounts, starved_ids=starved_ids)
    _note_refused_joined(conn, cfg, now, accounts)
    _note_idle_joined(conn, cfg, now, accounts)
    _note_owner_join_open(conn, cfg, now, accounts)
    note_clipster_unlinked(conn, cfg, now)
    note_vyro_unlinked(conn, cfg, now)
    _requeue_noclip_retries(conn, cfg, ranked, now)
    render_muted = _lane_muted(conn, cfg, "render", now)  # self-heal: a muted lane is skipped, never retried
    why: list[str] = []  # one short reason per campaign passed over (debug line when nothing is picked)
    for _lane, _rank, c in ranked:
        block = campaign_block(conn, c, now, cfg=cfg)
        if block:  # never joined, fetched or clipped (posting and the clip buffer skip it in scan_clips)
            if c.status == "joined":
                _note_blocked(conn, cfg, c, block)
            why.append(f"{c.id}: blocked, {block}")
            continue
        lane_accts = nichemod.lane_accounts(accounts, c)
        if _norm_source(c.source) == "vyro":
            lane_accts = [a for a in lane_accts if vyromod.linked(conn, a.handle or "", a.platform)]
        if lane_accts:
            wm_ok = False
            acct_checks = [
                compliance.check_campaign_for_account(
                    c,
                    a,
                    compliance.get_account_followers(conn, a),
                    watermark_configured=wm_ok,
                    rules_text=_extra_rules(conn, c),
                    conn=conn,
                )
                for a in lane_accts
            ]
            if all(acct_checks):
                why.append(f"{c.id}: compliance, {', '.join(acct_checks[0])}")
                continue
        if not workable(c):
            if not lane_accts:
                why.append(f"{c.id}: no account of ours fits it")
                continue
            if len((c.brief_text or "").strip()) < MIN_RULES_CHARS:
                why.append(f"{c.id}: no rules text read, not joined")
                continue
            if _lane_muted(conn, cfg, f"join:{(c.source or '').lower()}", now):
                why.append(f"{c.id}: join lane muted")
                continue
            if owner_join_source(c):
                _note_owner_join(conn, cfg, c)
                why.append(f"{c.id}: owner joins this source")
                continue
            if int(db.kv_get(conn, f"fail:join:{c.id}", "0") or 0) >= MAX_FAILS:
                why.append(f"{c.id}: join failed {MAX_FAILS} times")
                continue
            if needs_join(c) and _marketplace_blocked(conn, cfg, now):
                why.append(f"{c.id}: marketplace blocked")
                continue
            if not _join_allowed(conn, cfg, now, candidate=c):
                why.append(f"{c.id}: no join budget or a joined campaign is still pending")
                continue  # daily join budget spent, or a joined campaign is still pending: keep working those
            return "join", c
        srcs = conn.execute("SELECT * FROM sources WHERE campaign_id=?", (c.id,)).fetchall()
        if not srcs:
            if approval_policy.pasted_campaign(c) and not c.source_footage_urls:
                from .fetch import _user_added_sources

                if not _user_added_sources(cfg, c.id):
                    why.append(f"{c.id}: add footage links")
                    continue
            if cfg.paused:
                why.append(f"{c.id}: PAUSE, no fetch")
            elif fetch_allowed(conn, cfg, c.id, now):
                return "fetch", c  # PAUSE: no network work, local clip jobs below still run
            else:
                why.append(f"{c.id}: fetch exhausted (fail:fetch="
                           f"{db.kv_get(conn, f'fail:fetch:{c.id}', '0')}), same code, retry window not over")
            continue
        for s in srcs:  # clips already exist (crash before the marker, or the janitor deleted the footage): it is clipped
            if db.kv_get(conn, f"clipped:{s['sha256']}") is None:
                n_clips = conn.execute("SELECT COUNT(*) n FROM clips WHERE source_sha256=?", (s["sha256"],)).fetchone()["n"]
                if n_clips:
                    db.kv_set(conn, f"clipped:{s['sha256']}", n_clips)
        open_srcs = [s for s in srcs if db.kv_get(conn, f"clipped:{s['sha256']}") is None and
                     not _has_verdict(conn, s["sha256"]) and
                     int(db.kv_get(conn, f"fail:clip:{s['sha256']}", "0") or 0) < MAX_FAILS]
        max_age = requirements.source_max_age_days(f"{c.brief_text}\n{_extra_rules(conn, c)}")
        if max_age is not None:  # footage the campaign no longer accepts is never rendered
            for s in open_srcs:
                if sourceage.verdict(conn, str(s["path"] or ""), max_age, now) == "old":
                    _write_noclip_verdict(conn, cfg, s["sha256"], f"source older than {max_age} days", {}, now=now, retries_override=1)
            open_srcs = [s for s in open_srcs if sourceage.verdict(conn, str(s["path"] or ""), max_age, now) == "ok"]
        missing = [s for s in open_srcs if _needs_retry_fetch(conn, s)]
        if missing:
            if cfg.paused:
                open_srcs = [s for s in open_srcs if s not in missing]
                if not open_srcs:
                    why.append(f"{c.id}: PAUSE, no fetch")
                    continue
            elif fetch_allowed(conn, cfg, c.id, now):
                return "fetch", c
            else:
                for ms in missing:
                    _spend_missing_retry(conn, cfg, ms["sha256"], now=now)
                open_srcs = [s for s in open_srcs if s not in missing]
        serves_starved_reserve = bool(
            lane_accts
            and any(
                (a.id in starved_ids)
                or (
                    int(ready_counts.get(a.id, 0)) < STARVED_ACCOUNT_MIN_RESERVE
                    and _account_slot_due_within(conn, cfg, a, now)[0]
                )
                for a in lane_accts
            )
        )
        effective_allow_clip = allow_clip or serves_starved_reserve
        buffer_ok = True
        if open_srcs and not render_muted and effective_allow_clip:
            buffer_ok = (
                clip_allowed(conn, cfg, c, now, ready_counts=ready_counts)
                or (serves_starved_reserve and approval_policy.mode(conn, c.source) == approval_policy.AUTO)
            )
            _buffer_blocked = _buffer_blocked or not buffer_ok
        if open_srcs and not render_muted and effective_allow_clip and buffer_ok:
            best = max(open_srcs, key=lambda s: _research_priority(conn, c.id, s["sha256"]))  # ties keep today's order
            return "clip", (Source(c.id, best["path"], best["sha256"]), c)
        if open_srcs:
            why.append(f"{c.id}: {len(open_srcs)} unclipped sources, " + (
                "render lane muted" if render_muted else
                "clip buffer full for every account it serves" if effective_allow_clip else "clipping not allowed"))
        else:
            why.append(f"{c.id}: every source clipped, no speech or failed")
            _note_all_nospeech(conn, cfg, c, srcs)
            _note_all_noclip(conn, cfg, c, srcs)
    if ranked:
        log_event(cfg, STAGE, "debug", "heavy picker: candidates but nothing to pick", candidates=len(ranked),
                  reasons=why[:20])
    return None


def _join_day(cfg: Config, now: datetime | None = None) -> str:
    """The join budget day (YYYY-MM-DD) in the pacing time zone (settings.timezone, default UTC)."""
    now = now or datetime.now(timezone.utc)
    return now.astimezone(pacing.zone(cfg)).date().isoformat()


def _joins_today(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> int:
    return int(db.kv_get(conn, f"joins:{_join_day(cfg, now)}", "0") or 0)


def _max_joins_per_day(cfg: Config) -> int:
    try:
        return int(cfg.settings.get("max_joins_per_day", 10))
    except (TypeError, ValueError):
        return 10


def pending_joined(conn: sqlite3.Connection, now: datetime | None = None) -> list[str]:
    """Ids of joined campaigns that are not yet productive (no source clipped) and not exhausted (still have
    fetch or clip work left). Exhausted: no sources and fetch failed MAX_FAILS times, or every source is
    clipped, no speech, or failed to clip MAX_FAILS times."""
    now = now or datetime.now(timezone.utc)
    out: list[str] = []
    for r in conn.execute("SELECT id FROM campaigns WHERE status='joined'").fetchall():
        cid = r["id"]
        camp = db.get_campaign(conn, cid)
        if camp is not None and (not _campaign_live(camp, now, conn) or campaign_block(conn, camp, now)
                                 or campaign_paused(conn, camp, now) is not None):
            continue  # not live, paused or blocked: never fetched or clipped, so it must not hold back new joins
        srcs = conn.execute("SELECT sha256 FROM sources WHERE campaign_id=?", (cid,)).fetchall()
        if any(db.kv_get(conn, f"clipped:{s['sha256']}") is not None
               or conn.execute("SELECT 1 FROM clips WHERE source_sha256=? LIMIT 1", (s["sha256"],)).fetchone() is not None
               for s in srcs):
            continue  # productive
        if not srcs:
            if approval_policy.pasted_campaign(camp) and not camp.source_footage_urls:
                continue
            if int(db.kv_get(conn, f"fail:fetch:{cid}", "0") or 0) >= MAX_FAILS:
                continue  # exhausted
        elif all(_has_verdict(conn, s["sha256"]) or
                 int(db.kv_get(conn, f"fail:clip:{s['sha256']}", "0") or 0) >= MAX_FAILS for s in srcs):
            continue  # exhausted
        out.append(cid)
    return out


def pending_joined_for_lane(
    conn: sqlite3.Connection,
    lane: str,
    now: datetime | None = None,
) -> list[str]:
    """Subset of `pending_joined(conn, now)` belonging to `lane` (gaming|sports|music|general)."""
    target = str(lane or "").strip().lower()
    if not target:
        return []
    matched: list[str] = []
    for cid in pending_joined(conn, now):
        camp = db.get_campaign(conn, cid)
        if camp is not None and nichemod.campaign_lane(camp) == target:
            matched.append(cid)
    return matched


def _join_allowed(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime | None = None,
    *,
    candidate: Campaign | None = None,
) -> bool:
    """A new join needs daily budget left and either no pending joined campaigns globally, or (when `candidate` is
    provided) `candidate` serves a starved active account whose lane has no pending joined campaigns."""
    now = now or datetime.now(timezone.utc)
    if _joins_today(conn, cfg, now) >= _max_joins_per_day(cfg):
        return False
    if not pending_joined(conn, now):
        return True
    if candidate is None:
        return False
    starved = starved_active_accounts(conn, cfg, now)
    if not starved or not nichemod.lane_accounts(starved, candidate):
        return False
    cand_lane = nichemod.campaign_lane(candidate)
    return not pending_joined_for_lane(conn, cand_lane, now)


def _note_all_nospeech(conn: sqlite3.Connection, cfg: Config, c: Campaign, srcs: list[Any]) -> None:
    """Once per campaign: every source has no speech, tell the owner (needs-you.md)."""
    if not srcs or not all(db.kv_get(conn, f"nospeech:{s['sha256']}") is not None for s in srcs):
        return
    key = f"nospeech_notified:{c.id}"
    if db.kv_get(conn, key) is None:
        db.kv_set(conn, key, iso(datetime.now(timezone.utc)))
        log_event(cfg, STAGE, "warn", f"campaign {c.id} footage has no speech; skipped", campaign_id=c.id,
                  notify_owner=True)


def _note_all_noclip(conn: sqlite3.Connection, cfg: Config, c: Campaign, srcs: list[Any]) -> None:
    """Once per campaign: every source has a verdict (no speech or no usable clip), at least one is no usable clip,
    and the campaign has no clip at all: tell the owner (needs-you.md)."""
    if not srcs or not all(_has_verdict(conn, s["sha256"]) for s in srcs):
        return
    reasons = [db.kv_get(conn, f"noclip:{s['sha256']}") for s in srcs]
    reasons = [r for r in reasons if r is not None]
    if not reasons:
        return  # all no speech: _note_all_nospeech owns that notice
    if conn.execute("SELECT 1 FROM clips WHERE campaign_id=? LIMIT 1", (c.id,)).fetchone():
        return
    key = f"noclip_notified:{c.id}"
    if db.kv_get(conn, key) is None:
        db.kv_set(conn, key, iso(datetime.now(timezone.utc)))
        log_event(cfg, STAGE, "warn",
                  f"campaign {c.id} ({c.title}): no footage produced a usable clip ({reasons[0]}); skipped",
                  campaign_id=c.id, notify_owner=True)


def clipster_unlinked_fits(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime | None = None,
) -> list[tuple[Account, Campaign]]:
    """Active accounts with a handle that Clipster's last-read account list does not know, paired with the first
    live, unblocked, unpaused Clipster campaign that fits the account (platform, lane, and compliance).
    Returns at most one (account, campaign) pair per unlinked handle."""
    now = now or datetime.now(timezone.utc)
    if db.blocked_until(conn, "marketplace:clipster", now=now) is not None:
        return []  # logged out or stopped: the last-read account list may be stale
    unlinked: list[Account] = []
    for a in cfg.active_accounts():
        raw_h = (a.handle or "").strip()
        norm_h = raw_h.lstrip("@").lower()
        if not norm_h or clipstermod.linked(conn, raw_h):
            continue
        unlinked.append(a)
    if not unlinked:
        return []
    marks = ",".join("?" * len(LIVE_CAMPAIGN))
    rows = conn.execute(
        f"SELECT * FROM campaigns WHERE LOWER(source)='clipster' AND status IN ({marks}) ORDER BY score DESC, id ASC",
        LIVE_CAMPAIGN,
    ).fetchall()
    camps: list[Campaign] = []
    for r in rows:
        c = db.load_campaign(r)
        if c is None or not _campaign_live(c, now, conn):
            continue
        if campaign_paused(conn, c, now) is not None or campaign_block(conn, c, now) is not None:
            continue
        camps.append(c)
    if not camps:
        return []
    wm_ok = False
    out: list[tuple[Account, Campaign]] = []
    seen_handles: set[str] = set()
    for a in unlinked:
        norm_h = (a.handle or "").strip().lstrip("@").lower()
        if norm_h in seen_handles:
            continue  # the same handle on another platform already has its campaign
        followers = compliance.get_account_followers(conn, a)
        for c in camps:
            camp_plats = {p.lower() for p in c.platforms}
            if camp_plats and a.platform.lower() not in camp_plats:
                continue
            if not nichemod.lane_accounts([a], c):
                continue
            if compliance.check_campaign_for_account(
                c, a, followers, watermark_configured=wm_ok, rules_text=_extra_rules(conn, c), conn=conn
            ):
                continue
            out.append((a, c))
            seen_handles.add(norm_h)
            break
    return out


def note_clipster_unlinked(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Once per unlinked handle: when a live Clipster campaign fits an active account that Clipster does not know,
    write one 'needs you' notice naming the handle (logs/needs-you.md via notify_owner=True)."""
    now = now or datetime.now(timezone.utc)
    emitted: list[dict[str, Any]] = []
    for acct, camp in clipster_unlinked_fits(conn, cfg, now):
        norm_h = (acct.handle or "").strip().lstrip("@").lower()
        key = f"{clipstermod.UNLINKED_NOTIFIED_PREFIX}{norm_h}"
        if db.kv_get(conn, key) is not None:
            continue
        db.kv_set(conn, key, iso(now))
        display_handle = (acct.handle or "").strip()
        log_event(
            cfg,
            STAGE,
            "warn",
            f"Clipster account not linked: {display_handle} ({acct.id}, {acct.platform}) fits Clipster campaign {camp.id}; link {display_handle} on Clipster",
            account_id=acct.id,
            handle=display_handle,
            campaign_id=camp.id,
            notify_owner=True,
        )
        emitted.append({"account": acct.id, "handle": display_handle, "campaign_id": camp.id})
    return emitted


def vyro_unlinked_fits(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime | None = None,
) -> list[tuple[Account, Campaign]]:
    """Active own accounts not linked on Vyro that fit a live, workable Vyro campaign (fair rules, met requirements,
    readable footage, open platform reserve). At most one entry per unlinked `(platform, handle)`."""
    now = now or datetime.now(timezone.utc)
    if not fairrules.marketplace_on(conn, "vyro"):
        return []
    unlinked = [
        a for a in cfg.active_accounts()
        if (a.handle or "").strip()
        and vyromod.account_link_state(conn, a.handle or "", a.platform) in ("not_linked", "reconnect")
    ]
    if not unlinked:
        return []
    marks = ",".join("?" * len(LIVE_CAMPAIGN))
    rows = conn.execute(
        f"SELECT * FROM campaigns WHERE LOWER(source)='vyro' AND status IN ({marks}) ORDER BY score DESC, id ASC",
        LIVE_CAMPAIGN,
    ).fetchall()
    camps: list[Campaign] = []
    for r in rows:
        c = db.load_campaign(r)
        if c is None or not _campaign_live(c, now, conn):
            continue
        if campaign_paused(conn, c, now) is not None:
            continue
        block = campaign_block(conn, c, now, cfg=cfg)
        if block is not None and not block.startswith("link "):
            continue
        camps.append(c)
    if not camps:
        return []
    wm_ok = bool((cfg.settings or {}).get("watermark_path"))
    out: list[tuple[Account, Campaign]] = []
    seen_keys: set[tuple[str, str]] = set()
    for a in unlinked:
        norm_p = vyromod.norm_platform(a.platform)
        norm_h = (a.handle or "").strip().lstrip("@").lower()
        if (norm_p, norm_h) in seen_keys:
            continue
        followers = compliance.get_account_followers(conn, a)
        for c in camps:
            camp_plats = {vyromod.norm_platform(p) for p in c.platforms}
            if camp_plats and norm_p not in camp_plats:
                continue
            if not nichemod.lane_accounts([a], c):
                continue
            if compliance.check_campaign_for_account(
                c, a, followers, watermark_configured=wm_ok, rules_text=_extra_rules(conn, c), conn=conn
            ):
                continue
            out.append((a, c))
            seen_keys.add((norm_p, norm_h))
            break
    return out


def note_vyro_unlinked(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Once per unlinked handle: when a live workable Vyro campaign fits an active account not linked on Vyro,
    record one notice with reason `link <handle> on Vyro`."""
    now = now or datetime.now(timezone.utc)
    emitted: list[dict[str, Any]] = []
    for acct, camp in vyro_unlinked_fits(conn, cfg, now):
        norm_p = vyromod.norm_platform(acct.platform)
        norm_h = (acct.handle or "").strip().lstrip("@").lower()
        key = f"{vyromod.UNLINKED_NOTIFIED_PREFIX}{norm_p}:{norm_h}"
        if db.kv_get(conn, key) is not None:
            continue
        db.kv_set(conn, key, iso(now))
        display_handle = (acct.handle or "").strip()
        log_event(
            cfg,
            STAGE,
            "warn",
            f"link {display_handle} on Vyro",
            account_id=acct.id,
            handle=display_handle,
            platform=norm_p,
            campaign_id=camp.id,
            notify_owner=True,
        )
        emitted.append({"account": acct.id, "handle": display_handle, "platform": norm_p, "campaign_id": camp.id, "reason": f"link {display_handle} on Vyro"})
    return emitted


def _research_priority(conn: sqlite3.Connection, campaign_id: str, sha256: str) -> float:
    """Research priority of a source (docs/RESEARCH.md 7.2): queued +1000, then the suggestion score, none 0."""
    try:
        from . import research

        url = research.origin_url(conn, sha256)
        return research.source_priority(conn, campaign_id, url) if url else 0.0
    except Exception:  # noqa: BLE001  (research never decides whether the loop can clip)
        return 0.0


_PAUSED_JOIN_RE = re.compile(r"paused|out of budget|\brefund(?:ed)?\b", re.I)  # same wording as submit.contentrewards.PAUSED_CAMPAIGN_TEXT


def _paused_join_text(detail: str) -> str | None:
    first: str | None = None
    for raw in (detail or "").splitlines():
        line = " ".join(raw.split())
        if not line or not _PAUSED_JOIN_RE.search(line):
            continue
        if line.lower() != "paused":
            return line[:200]
        if first is None:
            first = line[:200]
    return first


def _apply_join_result(conn: sqlite3.Connection, cfg: Config, camp: Campaign, res: Any) -> dict[str, Any]:
    """Store a JoinResult: status to joined and footage links on the campaign, or count a failure."""
    status = getattr(res, "status", "failed_safe")
    member_text = getattr(res, "member_text", "")
    if status in ("joined", "already_joined") and isinstance(member_text, str) and member_text:
        memberrules.store(conn, camp.id, member_text, datetime.now(timezone.utc))  # before anything else is decided
    urls = list(getattr(res, "footage_urls", None) or [])
    detail = getattr(res, "detail", "")
    if getattr(res, "requires_sound", False) is True:  # the campaign page states the rule: orderings react before any post
        db.flag_requires_sound(conn, cfg, camp.id, camp.title)
    if status in ("joined", "already_joined"):
        camp.status = "joined"
        if urls:
            camp.source_footage_urls = list(dict.fromkeys([*urls, *camp.source_footage_urls]))
        db.save_campaign(conn, camp, status="joined")  # score and score_factors (with inputs) ride along unchanged
        db.kv_set(conn, f"fail:join:{camp.id}", 0)
        if status == "joined":
            db.kv_incr(conn, f"joins:{_join_day(cfg)}")  # daily join budget (max_joins_per_day)
        log_event(cfg, STAGE, "info", "joined", campaign_id=camp.id, footage_links=len(urls), status=status)
        _sh_success(conn, f"join:{(camp.source or '').lower()}")
        return {"action": "join", "campaign": camp.id, "status": status, "footage_links": len(urls)}
    if status == "paused":
        paused_text = _paused_join_text(str(detail or ""))
        if paused_text is not None:
            db.set_paused_flag(conn, camp.id, paused_text)
            log_event(cfg, STAGE, "info", "campaign paused at join", campaign_id=camp.id, text=paused_text)
            return {"action": "join", "campaign": camp.id, "status": status, "detail": paused_text}
    if status in ("blocked", "paused"):  # the account_event (or the PAUSE file) already holds it back; not a failure
        log_event(cfg, STAGE, "warn", "join held back", campaign_id=camp.id, status=status, detail=detail)
        return {"action": "join", "campaign": camp.id, "status": status, "detail": detail}
    db.kv_incr(conn, f"fail:join:{camp.id}")
    first_owner_note = status == "needs_owner" and int(db.kv_get(conn, f"fail:join:{camp.id}", "0") or 0) == 1
    log_event(cfg, STAGE, "warn", "join did not complete", campaign_id=camp.id, status=status, detail=detail,
              **({"notify_owner": True} if first_owner_note else {}))
    if status in ("failed_safe", "unknown_ui") and detail:
        _sh_capture(cfg, "join", conn=conn, message=str(detail),
                    context={"campaign_id": camp.id, "source": camp.source})
    return {"action": "join", "campaign": camp.id, "status": status, "detail": detail}


def join_stage(conn: sqlite3.Connection, cfg: Config, campaign_id: str, owner_joined: bool = False) -> dict[str, Any]:
    """picked -> join -> (after join) re-read the campaign page for footage links. Also behind `autoclip join`.
    Vyro is joined by the owner by hand: answer needs_owner_join, or with owner_joined=True mark joined."""
    camp = db.get_campaign(conn, campaign_id)
    if camp is None:
        return {"action": "error", "campaign": campaign_id, "reason": "unknown campaign"}
    if approval_policy.hand_campaign(camp.source):
        return handcampaign.join(conn, cfg, campaign_id, owner_joined)
    if camp.status in ("gated", "done"):
        return {"action": "skip", "campaign": campaign_id, "reason": f"campaign is {camp.status}"}
    if beyond := campaignreads.cannot(camp):
        return {"action": "skip", "campaign": campaign_id, "reason": ", ".join(beyond)}
    from .scout.scoring import Priors

    if (_norm_source(camp.source) == "clipster" and camp.requires_application
            and camp.id not in set(Priors.from_cfg(cfg).accepted_campaign_ids)):
        return {"action": "skip", "campaign": campaign_id, "reason": "application not accepted"}
    if cfg.paused:
        return {"action": "skip", "campaign": campaign_id, "reason": "PAUSE file present"}
    if not owner_joined and (db.paused_flag(conn, campaign_id) is not None
                             or db.unseen_count(conn, campaign_id) >= db.UNSEEN_NOT_LIVE):
        return {"action": "skip", "campaign": campaign_id, "reason": "campaign is not live"}
    rules = _extra_rules(conn, camp)
    now = datetime.now(timezone.utc)
    hard_policy = joinpolicy.block(conn, camp, rules)
    if hard_policy and hard_policy.startswith("not allowed:"):
        policy = hard_policy
    elif owner_joined or camp.status == "joined":
        policy = hard_policy if (hard_policy and "logo could not be read or recognised" in hard_policy) else None
    elif _norm_source(camp.source) == "vyro":
        policy = campaign_block(conn, camp, now, cfg=cfg)
        if policy and policy.startswith("link "):
            note_vyro_unlinked(conn, cfg, now)
    else:
        policy = hard_policy or fairrules.block(conn, camp, rules)
    if policy:
        return {"action": "skip", "campaign": campaign_id, "reason": policy}
    if camp.status == "open":
        db.set_campaign_status(conn, campaign_id, "picked")
        camp.status = "picked"
    if owner_join_source(camp):
        if not owner_joined:
            _note_owner_join(conn, cfg, camp)
            return {"action": "join", "campaign": campaign_id, "status": NEEDS_OWNER_JOIN}
        db.set_campaign_status(conn, campaign_id, "joined")
        log_event(cfg, STAGE, "info", "owner joined", campaign_id=campaign_id, source=camp.source)
        return {"action": "join", "campaign": campaign_id, "status": "joined"}
    if _norm_source(camp.source) == "vyro" and not owner_joined:
        if (camp.score_factors or {}).get("site_joined") is not True:
            return {"action": "join", "campaign": campaign_id, "status": "at_hand_in"}  # CR8: not joined yet
    if not needs_join(camp):
        db.set_campaign_status(conn, campaign_id, "joined")
        return {"action": "join", "campaign": campaign_id, "status": "not_needed"}
    with _capture_as("join", {"campaign_id": campaign_id, "source": camp.source}):
        ok, res = call_stage_sync(cfg, "join", "autoclip.submit.contentrewards", "join_campaign", camp.url)
    if not ok or res is None:
        db.kv_incr(conn, f"fail:join:{campaign_id}")
        return {"action": "error", "campaign": campaign_id, "reason": "join stage failed"}
    return _apply_join_result(conn, cfg, camp, res)


def heavy_job(cfg: Config) -> str:
    """Runs on the worker thread with its own connection. At most one at a time."""
    conn = db.connect(cfg)
    try:
        try:  # warm-ups a new account needs in the next 2 days come before any paid clip
            warm = warmup.pick_job(conn, cfg)
            if warm is not None and janitor.disk_ok(conn, cfg):
                return warmup.run_job(conn, cfg, *warm)
        except Exception as e:  # noqa: BLE001  the warm-up lane never stops the paid one
            log_event(cfg, STAGE, "error", "warm-up lane crashed", error=repr(e), tb=traceback.format_exc(limit=6))
        # The clip buffer is judged per account lane inside the picker (clip_allowed). A full buffer stops clipping of
        # that lane only: joins, fetches and the other lanes' clips still go on, or one campaign with unclipped footage
        # would hold the picker (and every exhausted campaign behind it) until its clips are posted.
        job = pick_heavy_job(conn, cfg)
        if job is not None and job[0] == "join":
            # joining is cheap and unblocks fetching, so it ignores the clip buffer
            out = join_stage(conn, cfg, job[1].id)
            return f"join {job[1].id}: {out.get('status') or out.get('reason')}"
        if not janitor.disk_ok(conn, cfg):
            log_event(cfg, STAGE, "debug", "heavy job skipped: disk low", picked=job[0] if job else None)
            return "disk low: fetch and clip paused"
        if job is None:
            counts = account_ready_counts(conn, cfg)
            all_full = bool(counts) and all(n >= cfg.clip_buffer for n in counts.values())
            imbalanced_starved = any(n == 0 for n in counts.values()) and any(n > 0 for n in counts.values())
            if all_full or (not imbalanced_starved and (_buffer_blocked or _ready_clip_count(conn) >= cfg.clip_buffer)):
                log_event(cfg, STAGE, "debug", "heavy job skipped: clip buffer full and no join or fetch to do",
                          ready=_ready_clip_count(conn), buffer=cfg.clip_buffer, account_ready=counts)
                return "buffer full"
            return "nothing to do"
        kind, payload = job
        if kind == "fetch" and cfg.paused:
            return "paused: fetch skipped"  # belt and braces: the picker already skips fetch while PAUSE exists
        if kind == "fetch":
            c: Campaign = payload
            if not c.source_footage_urls and needs_join(c):
                # joined, but no footage links stored yet: re-read the page from the logged-in session
                with _capture_as("join", {"campaign_id": c.id, "source": c.source}):
                    ok, rd = call_stage_sync(cfg, "join", "autoclip.submit.contentrewards", "read_campaign_footage", c.url)
                if ok and rd is not None:
                    out = _apply_join_result(conn, cfg, c, rd)
                    c = db.get_campaign(conn, c.id) or c
                    if not c.source_footage_urls:
                        if out.get("status") not in ("blocked", "paused"):
                            note_fetch_failure(conn, c.id)
                            _spend_exhausted_missing_retries(conn, cfg, c)
                        return f"fetch {c.id}: no footage links on the logged-in campaign page ({out.get('status')})"
            before_missing = {
                s["sha256"] for s in conn.execute("SELECT sha256, path FROM sources WHERE campaign_id=?", (c.id,)).fetchall()
                if not (s["path"] and Path(s["path"]).exists())
            }
            ok, res = call_stage(cfg, "fetch", "autoclip.fetch", "run", conn, cfg, c.id)
            if not ok:
                note_fetch_failure(conn, c.id)
                _spend_exhausted_missing_retries(conn, cfg, c)
                return f"fetch {c.id} failed"
            for s in res or []:
                db.save_source(conn, s)
            after_missing = {
                s["sha256"] for s in conn.execute("SELECT sha256, path FROM sources WHERE campaign_id=?", (c.id,)).fetchall()
                if not (s["path"] and Path(s["path"]).exists())
            }
            if not res and not (before_missing - after_missing):
                note_fetch_failure(conn, c.id)
                _spend_exhausted_missing_retries(conn, cfg, c)
            log_event(cfg, STAGE, "info", "fetched", campaign_id=c.id, sources=len(res or []))
            return f"fetched {c.id}: {len(res or [])} sources"
        src, c = payload
        STAGE_EXC.pop("clip", None)  # so a verdict below always comes from this very call
        target_accounts = _clip_target_accounts(conn, cfg, c)
        clip_kwargs: dict[str, Any] = {}
        try:
            clip_fn = getattr(importlib.import_module("autoclip.clip"), "run", None)
            if clip_fn is not None:
                params = inspect.signature(clip_fn).parameters
                if "target_accounts" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    clip_kwargs["target_accounts"] = target_accounts
        except (ImportError, TypeError, ValueError):
            pass
        ok, res = call_stage(cfg, "clip", "autoclip.clip", "run", conn, cfg, src, c, **clip_kwargs)
        if not ok:
            exc = STAGE_EXC.get("clip")
            if exc is not None and _is_verdict(exc):
                all_srcs = lambda: conn.execute(  # noqa: E731
                    "SELECT sha256 FROM sources WHERE campaign_id=?", (c.id,)).fetchall()
                if any(k.__name__ == "NoUsableClip" for k in type(exc).__mro__):
                    reason = str(getattr(exc, "reason", "") or "no clip passed the profile rules")
                    raw_counts = getattr(exc, "counts", None)
                    counts = raw_counts if isinstance(raw_counts, dict) else {}
                    _write_noclip_verdict(conn, cfg, src.sha256, reason, counts)
                    log_event(cfg, STAGE, "warn", "source has no usable clip", campaign_id=c.id, sha256=src.sha256,
                              reason=reason)
                    _note_all_noclip(conn, cfg, c, all_srcs())
                    return f"clip {src.sha256[:8]} no usable clip"
                db.kv_set(conn, f"nospeech:{src.sha256}", "1")
                log_event(cfg, STAGE, "info", "source has no speech, skipped", campaign_id=c.id, sha256=src.sha256)
                _note_all_nospeech(conn, cfg, c, all_srcs())
                return f"clip {src.sha256[:8]} no speech"
            db.kv_incr(conn, f"fail:clip:{src.sha256}")
            return f"clip {src.sha256[:8]} failed"
        for rec in res or []:
            db.save_clip(conn, rec)  # no-op when the clip lane already wrote it
        db.kv_set(conn, f"clipped:{src.sha256}", len(res or []))
        call_stage(cfg, "research", "autoclip.research", "on_clipped", conn, src.sha256)  # its suggestion becomes used
        _sh_success(conn, "render")
        log_event(cfg, STAGE, "info", "clipped", campaign_id=c.id, clips=len(res or []))
        run_janitor(conn, cfg, force=True)  # the footage and work dir of this source are spent now
        return f"clipped {src.sha256[:8]}: {len(res or [])} clips"
    finally:
        conn.close()


# ---- caption building --------------------------------------------------------------------

def _tag(t: str) -> str:
    t = t.strip().lstrip("#").replace(" ", "")
    return f"#{t}" if t else ""


_TAG_OR_MENTION = re.compile(r"[#@]\w+")


def _hook_of(clip: ClipRecord, camp: Campaign, *, disclose: bool = True) -> str:
    """The plain-language hook line: the first caption line that says something besides tags and mentions."""
    for ln in (clip.caption_text or "").splitlines():
        if _TAG_OR_MENTION.sub("", ln).strip():
            return disclosure.strip_tags(ln) if disclose and disclosure.paid(camp) else ln.strip()
    return (clip.title or "").strip() or (camp.title or "").strip()


def _stored_evidence(clip: ClipRecord) -> dict:
    """The `<clip>.evidence.json` written at clip time; {} when it is missing or unreadable (never raises)."""
    try:
        data = json.loads(Path(clip.path).with_suffix(".evidence.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _drop_hook_derived(candidates: list[str], hook: str, defaults: list[str], keep: list[str] = ()) -> list[str]:
    """Hashtags are never made from hook words. A tag stored on an older clip row that is just a word of the hook
    line (#number from "the number one reason...") is dropped, unless it is one of the niche's own default tags."""
    words = {w.replace("'", "") for w in re.findall(r"[a-z0-9']+", (hook or "").lower())}
    keep_set = {_tag(t).lower() for t in (*defaults, *keep)}  # `keep`: a music clip's artist and song tags
    return [t for t in candidates if _tag(t).lstrip("#").lower() not in words or _tag(t).lower() in keep_set]


def build_caption(clip: ClipRecord, camp: Campaign, platform: str, niche: str = "", *,
                  rules_text: str = "", disclose: bool = True) -> tuple[str, list[str], str]:
    """(caption, hashtags, title) for one platform. The ONE caption path: clip.build_caption does the work.

    Required tags and mentions are kept. Topical hashtags come from the clip and the account's niche, and
    the Instagram cap can reduce their number. The paid disclosure is in the first line, and the YouTube title
    is under 70 characters."""
    from . import clip as clipmod  # lazy: the clip lane pulls in subprocess helpers the loop does not need at import

    required_l = {_tag(t).lower() for t in camp.required_tags}
    checked = bool(clip.checked_line)  # written from the finished cut (CQ1): used as it is
    hook = clip.checked_line if checked else _hook_of(clip, camp, disclose=disclose)
    ev = _stored_evidence(clip)
    label = clipmod.track_label_of(ev)
    placeholder = clipmod.is_placeholder(hook)
    music = placeholder or bool(label) or str(ev.get("mode") or "").lower() == "music"
    if placeholder:  # a clip stored with the engine's placeholder line: rebuild the real line from its evidence
        hook = clipmod.music_line(label, ev.get("hook_overlay_text"), camp)
    elif not music and not checked:  # "The announcer describes ..." is narration about the clip: its own on-screen hook is the better line
        hook = clipmod.rewrite_third_person_summary(hook, overlay=str(ev.get("hook_overlay_text") or ""))
    artist_tags = clipmod.track_tags(label) if music and not clipmod.podcast_campaign(camp) else []
    candidates = [t for t in clip.hashtags if _tag(t).lower() not in required_l]
    candidates = _drop_hook_derived(candidates, hook, nichemod.tags_for(niche, camp), artist_tags)
    if placeholder:
        candidates = artist_tags + [t for t in candidates if _tag(t).lower() not in artist_tags]
    out = clipmod.build_caption(camp, hook, candidates, platform, niche, music=music, exempt_tags=artist_tags,
                                rules_text=rules_text, disclose=disclose, episode_url=str(ev.get("episode_url") or ""),
                                checked_title=clip.checked_title if checked else "")
    credit = str(camp.score_factors.get("credit") or "") if camp.source == warmup.SOURCE else ""  # CC BY attribution
    caption = out["caption"]
    if camp.source == warmup.SOURCE:
        caption = nichemod.drop_warmup_never_tags(caption)
        if credit:
            caption += f"\n\n{credit}"
    return caption, list(out["hashtags"]), out["title"]


_READ: Any = object()  # default of `exact`: not read yet, read it here


def _post_text(conn: sqlite3.Connection, clip: ClipRecord, camp: Campaign, platform: str,
               niche: str = "", exact: Any = _READ, *, disclose: bool = True) -> tuple[str, list[str], str]:
    """The text a post of this clip carries: the stored one, word for word, for an unpaid clip and for a paid clip with
    an exact caption (its hashtags are in the text, none are left to add), else build_caption's. `exact` is the pair (or
    None) the caller already read."""
    if clip.campaign_id == unpaid.CAMPAIGN_ID:
        return unpaid.text(conn, clip.id)
    if exact is _READ:
        exact = exactcaption.get(conn, clip.id)
    if exact:
        return exact[0], [], exact[1]
    return build_caption(clip, camp, platform, niche, rules_text=_extra_rules(conn, camp), disclose=disclose)


# ---- post stage ---------------------------------------------------------------------------------

def _any_hour(cfg: Config, acct: Account) -> tuple[Config, Account]:
    """The same account without posting hours, for a press of Post now (AH5). Limits, gaps and stops stay."""
    free = dataclasses.replace(acct, active_hours="00:00-23:59")
    return dataclasses.replace(cfg, accounts=[free if a.id == acct.id else a for a in cfg.accounts]), free


def _next_by_hand(conn: sqlite3.Connection, cfg: Config, acct: Account, now: datetime) -> str:
    """": next at Dec 28, 14:05": when Post now would go through for this account, or nothing if that is not known."""
    slot, _ = pacing.explain_next_slot(conn, _any_hour(cfg, acct)[0], acct.id, now, by_hand=True)
    if slot is None or _aware(slot) <= now:
        return ""
    return f": next at {_aware(slot).astimezone(pacing.zone(cfg)):%b %d, %H:%M}"


def _slot_ready(cfg: Config, conn: sqlite3.Connection, acct: Account, now: datetime, by_hand: bool = False) -> bool:
    hand = {"by_hand": True} if by_hand else {}
    ok, slot = call_stage(cfg, "pacing", "autoclip.post.pacing", "next_slot", conn, cfg, acct.id, now, **hand)
    if not ok and slot is None:
        # retry once with a naive local datetime in case pacing compares naive times
        ok, slot = call_stage(cfg, "pacing", "autoclip.post.pacing", "next_slot", conn, cfg, acct.id,
                              now.astimezone(pacing.zone(cfg)).replace(tzinfo=None), **hand)
    if not ok or slot is None:
        return False
    if _aware(slot) > now:
        return False
    if by_hand:  # a person pressed Post now: limits and gaps count, the bot's own choice of times does not (AH5)
        return True
    # the day's plan (how many posts today, and when): drawn once per day, so the volume and the times vary
    ok, allowed = call_stage(cfg, "pacing", "autoclip.post.pacing", "plan_allows", conn, cfg, acct.id, now)
    return bool(allowed) if ok else True


def _last_post_time(conn: sqlite3.Connection, account_id: str | None = None) -> datetime | None:
    q = "SELECT posted_at FROM posts WHERE status IN ('published','unknown','lost','pending')"
    args: tuple = ()
    if account_id:
        q += " AND account_id=?"
        args = (account_id,)
    row = conn.execute(q + " ORDER BY posted_at DESC LIMIT 1", args).fetchone()
    if not row or not row["posted_at"]:
        return None
    try:
        return _aware(datetime.fromisoformat(row["posted_at"]))
    except ValueError:
        return None


def _inactive_account(cfg: Config, account_id: str | None) -> bool:
    """True when the account is configured with active: false. Unknown ids count as active (no opinion)."""
    a = cfg.account(account_id) if account_id else None
    return a is not None and not a.active


def _log_inactive_skips(cfg: Config, stage: str, account_ids: Any) -> None:
    """One debug line per stage call naming the inactive accounts whose browser profile was not opened."""
    ids = sorted({i for i in account_ids if i})
    if ids:
        log_event(cfg, STAGE, "debug", "inactive accounts skipped, no browser profile opened", stage_name=stage,
                  accounts=ids)


def account_ready(conn: sqlite3.Connection, cfg: Config, acct: Account, now: datetime, by_hand: bool = False) -> str | None:
    """None when the account may post now, else a short reason."""
    if by_hand:
        cfg, acct = _any_hour(cfg, acct)
    if not acct.active:
        return "inactive"
    if not getattr(acct, "posting", True):
        return "posting off"
    if db.account_wrong_account(conn, acct.id):
        return "wrong account signed in"
    from . import other_computer

    remote_conflict = other_computer.conflict_for_account(cfg, acct, now=now)
    if remote_conflict is not None:
        return f"active on {remote_conflict['computer']}"
    until = db.blocked_until(conn, acct.id, cfg.block_hours, now=now)
    if until:
        return f"blocked until {until.isoformat(timespec='minutes')}"
    if not acct.in_active_hours(now, pacing.zone(cfg)):
        return "outside active hours"
    cool = db.kv_time(conn, f"cooldown:{acct.id}")
    if cool and _aware(cool) > now:
        return "cooling down after failures"
    retry = db.kv_time(conn, f"retry_after:{acct.id}")
    if retry and _aware(retry) > now:
        return f"waiting {RETRY_WAIT_MIN} min after a failed attempt"
    # An unknown post may be live: never post on top of it. recheck_stage reads the profile for it on a schedule and
    # turns it into published, or after 24 h into 'lost', which no longer blocks (but counts toward the day's cap).
    if conn.execute("SELECT 1 FROM posts WHERE account_id=? AND status='unknown' LIMIT 1", (acct.id,)).fetchone():
        return "has an unresolved unknown post"
    if not _slot_ready(cfg, conn, acct, now, by_hand):
        return "no pacing slot"
    return None


FIRST_POSTS_BY_ORIGINALITY = 5  # SPEC Addendum A: an account's first 5 posts use the most original clips


def _seconds(layer: dict[str, Any], key: str) -> float | None:
    v = layer.get(key)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _card_hidden(card: dict[str, Any], layers: list[Any]) -> bool:
    """The engine does not draw an info card that starts while the opening hook text is still on screen, but its
    evidence lists the card all the same: such a card adds nothing a viewer can see."""
    start = _seconds(card, "start_s")
    if card.get("type") != "card" or start is None:
        return False
    for other in layers:
        if isinstance(other, dict) and other.get("role") == "hook_overlay":
            lo, hi = _seconds(other, "start_s"), _seconds(other, "end_s")
            end = _seconds(card, "end_s")
            if lo is not None and hi is not None and start < hi and (end is None or end > lo):
                return True
    return False


def _info_layers(clip: ClipRecord) -> tuple[int, int] | None:
    """(information-adding layers a viewer can see, info cards hidden by the hook), or None without evidence."""
    try:
        ev = json.loads(Path(clip.path).with_suffix(".evidence.json").read_text(encoding="utf-8"))
        every = ev.get("layers") or []
        layers = [l for l in every if isinstance(l, dict) and l.get("adds_info")]
        if layers or "layers" in ev:
            hidden = sum(1 for l in layers if _card_hidden(l, every))
            return len(layers) - hidden, hidden
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return None


def originality_layers(clip: ClipRecord) -> int:
    """How many information-adding layers (card, voice-over, storyline, b-roll) a viewer can see in the clip, read from
    its <clip>.evidence.json (`layers`, each with adds_info). Falls back to the distinct layer names on the record."""
    if _stored_evidence(clip).get("posted_unchanged"):
        return 1  # CR13: the brand's finished video is the content, nothing may be added to it
    seen = _info_layers(clip)
    if seen is not None:
        return seen[0]
    return len(set(clip.originality or []))


PHASH_MAX_DISTANCE = 6  # Hamming distance on the 64 bit hash at or under which two clips count as the same video
PHASH_SAME_SOURCE_MAX_OVERLAP = 0.2
LOOKALIKE_RECENT_POSTS = 3  # recent posts on one account whose perceptual hashes are spaced apart
_HEX_RE = re.compile(r"\A[0-9a-fA-F]+\Z", re.ASCII)


def _hamming(a: str, b: str) -> int:
    """Bit distance between two equal-length hex hashes; 64 (never a match) when either is missing or malformed."""
    if not isinstance(a, str) or not isinstance(b, str):
        return 64
    if a and a == b:
        return 0
    if not a or len(a) != len(b) or not _HEX_RE.match(a) or not _HEX_RE.match(b):
        return 64
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def _posted_phashes(conn: sqlite3.Connection, platform: str,
                    but: str = "") -> list[tuple[str, str, list[dict[str, float]]]]:
    """Perceptual hashes, source ids and segments of clips already posted (or in flight) on this platform.
    `but` leaves out the posts of one clip."""
    out: list[tuple[str, str, list[dict[str, float]]]] = []
    for r in conn.execute("SELECT c.source_sha256, c.json FROM posts p JOIN clips c ON c.id=p.clip_id WHERE p.platform=? "
                          "AND p.status IN ('published','unknown','lost','pending') AND c.id<>?", (platform, but)):
        try:
            d = json.loads(r["json"] or "{}")
        except ValueError:
            d = {}
        ph = d.get("phash") if isinstance(d, dict) else None
        if ph:
            segs = d.get("segments")
            sid = clipmod.logical_source_id(conn, str(r["source_sha256"] or ""))
            out.append((str(ph), sid, segs if isinstance(segs, list) else []))
    return out


def _windows(raw: Any) -> list[tuple[float, float]]:
    if not isinstance(raw, list) or not raw:
        return []
    wins: list[tuple[float, float]] = []
    for s in raw:
        if not isinstance(s, dict):
            return []
        try:
            a, b = float(s["start"]), float(s["end"])
        except (KeyError, TypeError, ValueError):
            return []
        if not (a <= b and abs(a) < float("inf") and abs(b) < float("inf")):
            return []
        wins.append((a, b))
    return wins


def _is_dup(c_hash: str, c_sha: str, c_raw_segs: Any,
            posted: list[tuple[str, str, list[dict[str, float]]]]) -> bool:
    """Same video as a posted one: close hashes, and not two different parts of one source."""
    c_wins = _windows(c_raw_segs)
    c_len = sum(b - a for a, b in c_wins)
    for h, p_sha, p_raw_segs in posted:
        if _hamming(c_hash, h) > PHASH_MAX_DISTANCE:
            continue
        if not c_sha or c_sha != p_sha or not c_wins or c_len <= 0:
            return True
        p_wins = _windows(p_raw_segs)
        p_len = sum(b - a for a, b in p_wins)
        if not p_wins or p_len <= 0:
            return True
        overlap = sum(max(0.0, min(b1, b2) - max(a1, a2)) for a1, b1 in c_wins for a2, b2 in p_wins)
        if overlap / min(c_len, p_len) > PHASH_SAME_SOURCE_MAX_OVERLAP:
            return True
    return False


def _exclude_clip(conn: sqlite3.Connection, clip_id: str, reason: str, commit: bool = True) -> None:
    """Mark a ready clip excluded and keep the reason (in the clip json and in kv `exclude_reason:<id>`). Without `commit`
    it is part of the caller's transaction. A clip that only waits for its first look (held by `hold-new`) loses that
    hold: it is out for a reason of its own, so `clip-release` must not bring it back (J4b)."""
    row = conn.execute("SELECT json, status FROM clips WHERE id=? AND status IN ('ready','excluded')", (clip_id,)).fetchone()
    if row is None:
        return
    hold_key = f"{db.CLIP_HOLD_PREFIX}{clip_id}"
    hold_value = db.kv_get(conn, hold_key)
    if row["status"] == "excluded":
        try:
            hold = json.loads(hold_value or "{}")
        except ValueError:
            hold = {}
        if not isinstance(hold, dict) or hold.get("by") != "hold-new":
            return
    try:
        d = json.loads(row["json"] or "{}")
    except ValueError:
        d = {}
    d["exclude_reason"] = reason
    updated = conn.execute(
        "UPDATE clips SET status='excluded', json=? WHERE id=? AND status=? AND json IS ? "
        "AND (SELECT value FROM kv WHERE key=?) IS ?",
        (json.dumps(d, default=str, sort_keys=True), clip_id, row["status"], row["json"], hold_key, hold_value),
    )
    if updated.rowcount:
        if row["status"] == "excluded":
            conn.execute("DELETE FROM kv WHERE key=?", (hold_key,))
        db.kv_set(conn, f"exclude_reason:{clip_id}", reason, commit=False)
    if commit:
        conn.commit()


# A clip is used up on a platform only by a post that went out or may have: a failed_safe row (nothing was uploaded)
# leaves it eligible again. The (clip, account) attempt limit (MAX_FAILS) still bounds retries.
CLIP_BLOCKING_STATUSES = ("published", "unknown", "pending", "lost")
RETRY_WAIT_MIN = 10  # minutes an account waits after a failed_safe attempt before trying any clip again

# An account never repeats a hook line it already posted (any campaign, all time): a clip whose hook is the same line
# as the hook of a clip this account has a blocking post for is held for that account, not excluded, never given a
# fallback. "Same line" is a word-set test: lowercase, only letters, digits and apostrophes, one-letter words and
# the stop words below dropped; equal sets, or (union of at least 4 words and Jaccard similarity >= the minimum).
HOOK_REPEAT_MIN_SIM = 0.8
HOOK_REPEAT_MUSIC_WINDOW = 5  # a music line only repeats against the account's last 5 posted clips
_HOOK_STOP_WORDS = frozenset({"a", "an", "the", "and", "or", "to", "of", "in", "on", "for", "is", "it", "this", "that"})
_HOOK_MIN_UNION = 4


def hook_words(text: Any) -> frozenset[str]:
    """The comparable word set of a hook line (see HOOK_REPEAT_MIN_SIM)."""
    t = "".join(ch if (ch.isalpha() or ch.isdigit() or ch == "'") else " " for ch in str(text or "").lower())
    return frozenset(w for w in t.split() if len(w) > 1 and w not in _HOOK_STOP_WORDS)


def same_hook(s: Any, t: Any) -> bool:
    """True when two hook lines are the same line for the repeat hold: equal word sets, or a union of at least
    _HOOK_MIN_UNION words with similarity (shared / union) of at least HOOK_REPEAT_MIN_SIM. Symmetric; a line with no
    words is never the same as anything."""
    ws, wt = hook_words(s), hook_words(t)
    if not ws:
        return False
    if ws == wt:
        return True
    union = ws | wt
    return len(union) >= _HOOK_MIN_UNION and len(ws & wt) / len(union) >= HOOK_REPEAT_MIN_SIM


def _post_hook(clip: ClipRecord, camp: Campaign | None) -> str:
    """The hook line the post of this clip carries, as build_caption rebuilds it at post time (a placeholder line is
    rebuilt from the stored evidence; a music clip with no line of its own gets its line built from the track; any
    other empty one falls back to the campaign title)."""
    from . import clip as clipmod

    c = camp if camp is not None else SimpleNamespace(title="", brief_text="")
    hook = _hook_of(clip, c)  # type: ignore[arg-type]
    ev: dict | None = None
    if clipmod.is_placeholder(hook):
        ev = _stored_evidence(clip)
        hook = clipmod.music_line(clipmod.track_label_of(ev), ev.get("hook_overlay_text"), c)  # type: ignore[arg-type]
    elif not _hook_of(clip, SimpleNamespace(title="", brief_text="")):  # nothing of its own: a music clip's line is built from its track
        ev = _stored_evidence(clip)
        if clipmod.track_label_of(ev) or str(ev.get("mode") or "").lower() == "music":
            hook = clipmod.music_line(clipmod.track_label_of(ev), ev.get("hook_overlay_text"), c)  # type: ignore[arg-type]
    line = clipmod._clean_sentence(hook) or clipmod._clean_sentence(getattr(c, "title", ""))
    if clipmod.is_placeholder(line):
        line = clipmod.music_line("", "", c)  # type: ignore[arg-type]
    return line


def hook_kind(clip: ClipRecord, camp: Campaign | None) -> str:
    """What kind of hook line the post of this clip carries: "own" (the clip's own line), "music" (a music line: music
    mode, a track label, or the engine's music placeholder) or "fallback" (no hook or title of its own, or the same
    words as the campaign title, or a line with no words). A fallback never takes part in the hook-repeat rule."""
    from . import clip as clipmod

    own = _hook_of(clip, SimpleNamespace(title="", brief_text=""))  # type: ignore[arg-type]
    ev = _stored_evidence(clip)
    music = clipmod.is_placeholder(own) or bool(clipmod.track_label_of(ev)) or str(ev.get("mode") or "").lower() == "music"
    if not own and not music:
        return "fallback"  # no hook and no title of its own: the line is the campaign title
    words = hook_words(_post_hook(clip, camp))
    if not words:
        return "fallback"
    if camp is not None and words == hook_words(getattr(camp, "title", "")):
        return "fallback"
    return "music" if music else "own"


def _posted_hooks(conn: sqlite3.Connection, account_id: str) -> list[tuple[str, str, str, bool]]:
    """(clip id, hook line, hook kind, among the account's most recent HOOK_REPEAT_MUSIC_WINDOW posted clips) of every
    clip this account has a blocking post for, all time, whose hook is not a fallback. Read only."""
    marks = ",".join("?" * len(CLIP_BLOCKING_STATUSES))
    rows = conn.execute(
        f"SELECT p.clip_id FROM posts p WHERE p.account_id=? AND p.clip_id IS NOT NULL AND p.status IN ({marks}) "
        f"ORDER BY (p.status = 'pending' AND (p.posted_at IS NULL OR p.posted_at = '')) DESC, "
        f"p.posted_at DESC, p.id DESC", (account_id, *CLIP_BLOCKING_STATUSES)).fetchall()
    order: list[str] = []
    for r in rows:
        if r["clip_id"] not in order:
            order.append(r["clip_id"])
    out: list[tuple[str, str, str, bool]] = []
    for rank, cid in enumerate(order):
        y = db.get_clip(conn, cid)
        if y is None:
            continue
        camp = db.get_campaign(conn, y.campaign_id)
        kind = hook_kind(y, camp)
        if kind != "fallback":
            out.append((y.id, _post_hook(y, camp), kind, rank < HOOK_REPEAT_MUSIC_WINDOW))
    return out


def _is_hook_repeat(clip: ClipRecord, camp: Campaign, posted: list[tuple[str, str, str, bool]]) -> bool:
    """True when this clip's hook repeats a hook the account already posted: an own hook is held by any own prior
    hook (all time) and by a music prior hook within the recent window; a music hook only by a prior hook (either
    kind) within the recent window."""
    if not posted:
        return False
    kind = hook_kind(clip, camp)
    if kind == "fallback":
        return False
    line = _post_hook(clip, camp)
    return any(pid != clip.id and (recent or (kind == "own" and pk == "own")) and same_hook(line, pl)
               for pid, pl, pk, recent in posted)


def scan_clips(conn: sqlite3.Connection, acct: Account, now: datetime, clip_id: str | None = None,
               active_platforms: set[str] | None = None, mark: bool = True, block_hours: float | None = None,
               hold_stopped: bool = True,
               skip_campaigns: frozenset[str] | set[str] | None = None,
               refused: dict[str, str] | None = None,
               review_candidates: bool = False) -> tuple[list[tuple[int, ClipRecord, Campaign]], dict[str, int]]:
    """Ready clips this account could post, as (niche fit, clip, campaign), plus counters that say why others were
    left out. With `mark` a clip that can never be posted (no information-adding layer, or the perceptual hash of a
    clip already posted on this platform) is marked excluded with its reason; without it the scan changes nothing.
    While the marketplace of a campaign's source is stopped (account_events of its marketplace key, `block_hours`,
    default 48) the clips of that campaign are held: counted as `marketplace_stopped`, not offered. They stay ready
    and are offered again once the stop ends. `hold_stopped` False skips that rule (the clip buffer count).
    The clips of a Content Rewards campaign that is not accepting submissions (campaign_paused: its stored status
    reading, or the join-time paused flag of a joined campaign) are held the same way, also for the clip buffer count:
    counted as `campaign_paused`, left ready, offered again once a reading says it accepts. `skip_campaigns` holds
    further campaign ids for this call (the post stage uses it for a campaign whose page could not be read).
    A clip whose hook line repeats a hook this account already posted (same_hook, any campaign, all time) is held for
    this account alone: counted as `hook_repeat`, never marked, never offered, no fallback.
    A clip whose caption cannot meet the campaign and platform rules is held; `refused` collects why."""
    cmarks = ",".join("?" * len(LIVE_CAMPAIGN))
    q = (f"SELECT c.id, c.source_sha256, c.json FROM clips c JOIN campaigns k ON k.id=c.campaign_id "
         f"WHERE c.status='ready' AND k.status IN ({cmarks}) AND c.id NOT IN (SELECT clip_id FROM warmups) "
         f"AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.clip_id=c.id AND p.platform=? "
         f"AND (p.posted_at IS NOT NULL OR p.status IN ({','.join('?' * len(CLIP_BLOCKING_STATUSES))}))) ")
    args: list[Any] = [*LIVE_CAMPAIGN, acct.platform, *CLIP_BLOCKING_STATUSES]
    if clip_id:
        q += "AND c.id=? "
        args.append(clip_id)
    q += "ORDER BY c.score DESC"
    stats = _ScanStats(ready=0, other_niche=0, no_layer=0, duplicate=0, wrong_platform=0, other_platform=0,
                       missing_file=0, attempts_used=0, marketplace_stopped=0, submit_unavailable=0,
                       account_not_connected=0, campaign_paused=0, hook_repeat=0, source_too_old=0,
                       source_age_unknown=0, min_engagement_unmet=0)
    # Content Rewards refused this account as "not connected" less than 12 h ago (kv cr_connect_needed:<id>): its clips
    # of Content Rewards campaigns are held (other sources are unaffected). Held, not changed; read only.
    connect_hold = hold_stopped and db.connect_flag(conn, acct.id, now) is not None
    stopped: dict[str, bool] = {}
    vyro_waiting: dict[str, bool] = {}
    posted_hashes: list[tuple[str, str, list[dict[str, float]]]] | None = None
    posted_hooks: list[tuple[str, str]] | None = None
    unpaid_files: dict[str, int | None] | None = None
    cands: list[tuple[int, ClipRecord, Campaign]] = []
    blocked: dict[str, bool] = {}
    max_age: dict[str, int | None] = {}
    paused: dict[str, bool] = {}
    for r in conn.execute(q, args).fetchall():
        if not db.clip_reserved_for(conn, r["id"], acct.id):
            stats["reserved_for_other"] = stats.get("reserved_for_other", 0) + 1
            continue
        if db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{r['id']}") is not None:
            stats.why = "This clip is on hold."
            continue
        clip = db.get_clip(conn, r["id"])
        camp = db.get_campaign(conn, clip.campaign_id) if clip else None
        if not clip or not camp or not _campaign_live(camp, now):
            stats.why = "campaign closed"
            continue
        if approval_policy.pasted_campaign(camp) and camp.status != "joined":
            stats.why = "Join the campaign by hand first."
            continue
        if review_candidates:
            if not approvals.needs_review(conn, camp, acct.platform) or approvals.review(conn, clip.id):
                continue
        elif not approvals.allowed(conn, clip, camp, acct, now):
            stats.why = "This clip needs approval in Ready for you."
            continue
        elif not hold_stopped and approvals.review(conn, clip.id):
            continue
        if camp.id not in blocked:
            block = campaign_block(conn, camp, now)
            blocked[camp.id] = block is not None
            stats.why = f"campaign rules: {block}" if block else ""
            max_age[camp.id] = requirements.source_max_age_days(f"{camp.brief_text}\n{_extra_rules(conn, camp)}")
        if blocked[camp.id]:
            continue  # a blocked campaign's clips are never posted and never count toward the clip buffer; left as they are
        if camp.id not in paused:
            paused[camp.id] = bool(skip_campaigns and camp.id in skip_campaigns) or campaign_paused(conn, camp, now) is not None
        if paused[camp.id]:
            stats["campaign_paused"] += 1  # held, not changed: the files stay, offered again once it accepts
            continue
        if connect_hold and _norm_source(camp.source) == "contentrewards":
            stats["account_not_connected"] += 1
            continue
        mkey = MARKETPLACE_KEYS.get(_norm_source(camp.source))
        if hold_stopped and mkey:
            if mkey not in stopped:
                stopped[mkey] = db.blocked_until(conn, mkey, block_hours or 48.0, now=now) is not None
            if stopped[mkey]:
                stats["marketplace_stopped"] += 1  # held, not changed: offered again when the stop ends
                continue
        if hold_stopped and not approval_policy.pasted_campaign(camp) and not submitmod.can_submit(camp.source):
            stats["submit_unavailable"] += 1  # held while no submitter exists; still counts in clip_allowed (hold_stopped=False)
            if not stats.unavailable_source:
                stats.unavailable_source = (camp.source or "").strip().lower() or "unknown"
            continue
        camp_plats = {p.lower() for p in camp.platforms}
        if camp_plats and acct.platform not in camp_plats:
            stats["wrong_platform"] += 1
            continue
        acct_violations = compliance.check_campaign_for_account(
            camp, acct, compliance.get_account_followers(conn, acct), rules_text=_extra_rules(conn, camp), conn=conn
        )
        if review_candidates:  # a person attaches the campaign's sound in the phone app (TS5)
            acct_violations = [v for v in acct_violations if v != "must_use_provided_sound"]
        if acct_violations:
            if any(v in ("campaign_paused", "intake_closed", "campaign_held", "creator_max_reached") for v in acct_violations):
                stats["campaign_paused"] += 1
            elif any(v.startswith(("platform_rate_zero:", "platform_not_supported:", "platform_not_allowed_by_rules:")) for v in acct_violations):
                stats["wrong_platform"] += 1
            elif any(v.startswith("min_engagement_unmet:") for v in acct_violations):
                stats["min_engagement_unmet"] = stats.get("min_engagement_unmet", 0) + 1
            else:
                stats.why = "; ".join(acct_violations)
            continue
        if hold_stopped and _norm_source(camp.source) == "clipster" and not clipstermod.linked(conn, acct.handle or ""):
            stats["account_not_connected"] += 1  # Clipster does not know this account: its post could not be submitted
            continue
        if _norm_source(camp.source) == "vyro" and not vyromod.linked(conn, acct.handle or "", acct.platform):
            stats["account_not_connected"] += 1  # Only accounts actively linked on Vyro may be chosen to post Vyro clips
            continue
        if hold_stopped and _norm_source(camp.source) == "vyro":
            if "vyro" not in stopped:
                stopped["vyro"] = vyromod.handin_refused(conn) is not None
            if stopped["vyro"]:
                stats["marketplace_stopped"] += 1  # held, not changed: a post that cannot be handed in earns nothing (VY13)
                continue
            if camp.id not in vyro_waiting:
                vyro_waiting[camp.id] = vyromod.approval_wait_active(conn, camp.id, now)
            if vyro_waiting[camp.id]:
                stats["vyro_approval_wait"] = stats.get("vyro_approval_wait", 0) + 1
                stats.why = "Vyro is waiting for one post in this campaign to be approved before taking another."
                continue
        if max_age[camp.id] is not None:  # "only videos uploaded in the last N days", counted on the day of the post
            row = conn.execute("SELECT path FROM sources WHERE sha256=?", (str(r["source_sha256"] or ""),)).fetchone()
            age = sourceage.verdict(conn, str(row["path"] or "") if row else "", max_age[camp.id], now)
            if age != "ok":
                stats["source_too_old" if age == "old" else "source_age_unknown"] += 1
                if age == "old" and mark:
                    _exclude_clip(conn, clip.id, f"source video older than the {max_age[camp.id]} days the campaign allows")
                continue
        camp = with_rules(conn, camp, acct.platform)
        target = (clip.best_platform or "").lower()
        zero_rate_plats = {
            str(k).strip().lower()
            for k, v in (getattr(camp, "platform_rates_usd", None) or {}).items()
            if v is not None and float(v) <= 0.0
        }
        # a best platform the campaign does not accept (or pays $0 on) is no target at all: such a clip goes to paid platforms
        if (
            target in ("instagram", "youtube")
            and target != acct.platform
            and target not in zero_rate_plats
            and (not camp_plats or target in camp_plats)
            and (active_platforms is None or target in active_platforms)
        ):
            stats["other_platform"] += 1
            continue
        if not Path(clip.path).exists():
            stats["missing_file"] += 1
            continue
        if int(db.kv_get(conn, f"post_attempts:{clip.id}:{acct.id}", "0") or 0) >= MAX_FAILS:
            stats["attempts_used"] += 1  # used up for this account: three attempts were made, a fourth would only give up
            continue
        if originality_layers(clip) < 1:  # SPEC 3c, Addendum A: every clip carries at least one information-adding layer
            stats["no_layer"] += 1
            if mark and not (_info_layers(clip) or (0, 0))[1]:  # only its card is hidden: held for a new render
                _exclude_clip(conn, clip.id, "originality_gate: no information-adding layer")
            continue
        if posted_hashes is None:
            posted_hashes = _posted_phashes(conn, acct.platform)
        if clip.phash and _is_dup(clip.phash, clipmod.logical_source_id(conn, str(r["source_sha256"] or "")), clip.segments, posted_hashes):
            stats["duplicate"] += 1
            if mark:
                _exclude_clip(conn, clip.id, f"duplicate_phash: matches a clip already posted on {acct.platform}")
            continue
        if unpaid_files is None:
            unpaid_files = unpaid.posted_files(conn, acct.platform)
        if unpaid.same_file(Path(clip.path), unpaid_files):
            stats["duplicate"] += 1
            if mark:
                _exclude_clip(conn, clip.id, f"duplicate_file: already posted without a campaign on {acct.platform}")
            continue
        if posted_hooks is None:
            posted_hooks = _posted_hooks(conn, acct.id)
        if _is_hook_repeat(clip, camp, posted_hooks):
            stats["hook_repeat"] += 1  # held for this account only, no fallback: stays ready, offerable to other accounts
            continue
        fit = nichemod.fits(acct.niche, camp)
        if fit == 0 or not nichemod.account_allows_campaign(acct, camp.id):
            stats["ready"] += 1
            stats["other_niche"] += 1
            continue
        exact = exactcaption.get(conn, clip.id)
        exact_why = _exact_posting_problem(conn, camp, acct.platform, exact)
        if exact_why:
            stats["exact_caption"] = stats.get("exact_caption", 0) + 1
            if refused is not None:
                refused[clip.id] = exact_why
            continue
        try:
            raw_clip_meta = json.loads(r["json"]) if r["json"] else {}
            if not isinstance(raw_clip_meta, dict):
                raw_clip_meta = {}
        except ValueError:
            raw_clip_meta = {}
        for k_c, v_c in clip.to_dict().items():
            raw_clip_meta.setdefault(k_c, v_c)
        raw_clip_meta["id"] = clip.id
        raw_clip_meta["path"] = clip.path
        cap_chk, tags_chk, title_chk = _post_text(conn, clip, camp, acct.platform, acct.niche, exact)
        if exact is None and disclosure.paid(camp):
            why = disclosure.posting_problem(cap_chk, camp, acct.platform, _extra_rules(conn, camp))
            if why:
                stats["ad_disclosure"] = stats.get("ad_disclosure", 0) + 1
                if refused is not None:
                    refused[clip.id] = why
                continue
        clip_violations = compliance.check_clip_and_caption_compliance(
            camp,
            raw_clip_meta,
            {"caption": cap_chk, "hashtags": tags_chk, "title": title_chk},
            acct.platform,
        )
        if clip_violations:
            stats.why = "; ".join(clip_violations)
            if mark:
                _exclude_clip(conn, clip.id, "compliance: " + stats.why)
            continue
        stats["ready"] += 1
        cands.append((fit, clip, camp))
    return cands, stats


class _ScanStats(dict):  # type: ignore[type-arg]
    unavailable_source: str = ""
    why: str = ""  # what held the last clip that no counter names: the answer for a clip asked for by id


def _asked_clip_reason(conn: sqlite3.Connection, acct: Account, clip_id: str, stats: dict[str, int]) -> str:
    """Why the one clip a person asked for is not posted: its own reason, never "clips ran out"."""
    if any(int(v or 0) for v in stats.values() if isinstance(v, (int, float))):
        return no_clip_reason(acct, stats)
    row = conn.execute("SELECT c.status, c.json, c.campaign_id, k.status AS camp FROM clips c LEFT JOIN campaigns k "
                       "ON k.id=c.campaign_id WHERE c.id=?", (clip_id,)).fetchone()
    if row is not None and row["status"] == "excluded":
        try:
            meta = json.loads(row["json"] or "{}")
        except ValueError:
            meta = {}
        why = db.kv_get(conn, f"exclude_reason:{clip_id}") or (meta.get("exclude_reason") if isinstance(meta, dict) else "")
        return str(why or "This clip is on hold.").removeprefix("compliance: ")
    if getattr(stats, "why", ""):
        return stats.why
    if conn.execute(f"SELECT 1 FROM posts WHERE clip_id=? AND platform=? AND (posted_at IS NOT NULL OR status IN "
                    f"({','.join('?' * len(CLIP_BLOCKING_STATUSES))}))",
                    (clip_id, acct.platform, *CLIP_BLOCKING_STATUSES)).fetchone():
        name = {"youtube": "YouTube", "instagram": "Instagram", "tiktok": "TikTok"}.get(acct.platform, acct.platform)
        return f"This clip already has a post on {name}."
    if row is not None and row["camp"] and row["camp"] not in LIVE_CAMPAIGN and row["campaign_id"] != unpaid.CAMPAIGN_ID:
        return "This clip's campaign has ended."
    if row is not None and row["status"] != "ready":
        return "This clip is not ready to post."
    return no_clip_reason(acct, stats)


def no_clip_reason(acct: Account, stats: dict[str, int]) -> str:
    """Why an account has nothing to post, from the counters of scan_clips (a missing counter counts as 0)."""
    n = lambda k: int(stats.get(k, 0) or 0)  # noqa: E731
    held = [f"{n('marketplace_stopped')} held: marketplace session stopped"] if n("marketplace_stopped") else []
    if n("reserved_for_other"):
        held.append(f"{n('reserved_for_other')} awaiting the account chosen for them")
    if n("campaign_paused"):
        held.append(f"{n('campaign_paused')} held: campaign paused")
    if n("vyro_approval_wait"):
        held.append(f"{n('vyro_approval_wait')} held: Vyro waiting for approval")
    if n("submit_unavailable"):
        src = (stats.unavailable_source if isinstance(stats, _ScanStats) and stats.unavailable_source
               else str(stats.get("submit_unavailable_source") or "") or "unknown")
        held.append(f"{n('submit_unavailable')} held: no submitter for {src}")
    if n("source_too_old") or n("source_age_unknown"):
        held.append(f"{n('source_too_old')} from a source older than the campaign allows, "
                    f"{n('source_age_unknown')} with an unknown upload date")
    if n("hook_repeat"):
        held.append(f"{n('hook_repeat')} held: hook already posted")
    if n("exact_caption"):
        held.append(f"{n('exact_caption')} held: exact caption no longer fits the campaign")
    if n("ad_disclosure"):
        held.append(f"{n('ad_disclosure')} held: platform disclosure rules")
    if n("min_engagement_unmet"):
        held.append(f"{n('min_engagement_unmet')} held: account engagement below campaign minimum")
    if n("account_not_connected"):
        who = (acct.handle or "").strip() or acct.id
        held.append(f"{n('account_not_connected')} held: {who} not linked on marketplace")
    dropped = [f"{c} {what}" for c, what in ((n("wrong_platform"), "for another platform only"),
                                             (n("other_platform"), "kept for another platform"),
                                             (n("missing_file"), "with a missing file"),
                                             (n("attempts_used"), f"already tried {MAX_FAILS} times here")) if c]
    if n("ready") == 0:
        extra = held + dropped + [f"{c} dropped as {what}" for c, what in ((n("no_layer"), "no information-adding layer"),
                                                                    (n("duplicate"), "a duplicate of a posted clip")) if c]
        if not dropped and not held:
            return "no ready clips left, clips ran out" + (f" ({', '.join(extra)})" if extra else "")
        return "no ready clip for this account" + (f" ({', '.join(extra)})" if extra else "")
    return (f"no ready clip matches its niche '{acct.niche or 'general'}' "
            f"({n('other_niche')} ready clip(s) belong to other niches)" + (f" ({', '.join(held + dropped)})" if held or dropped else ""))


def _recent_account_phashes(conn: sqlite3.Connection, account_id: str,
                            limit: int | None = None) -> list[str]:
    """Perceptual hashes of this account's last `limit` posted or in-flight posts, newest first."""
    n = LOOKALIKE_RECENT_POSTS if limit is None else limit
    if n <= 0:
        return []
    marks = ",".join("?" * len(CLIP_BLOCKING_STATUSES))
    rows = conn.execute(
        f"SELECT c.json FROM posts p LEFT JOIN clips c ON c.id=p.clip_id "
        f"WHERE p.account_id=? AND p.status IN ({marks}) "
        f"ORDER BY (p.status = 'pending' AND (p.posted_at IS NULL OR p.posted_at = '')) DESC, "
        f"p.posted_at DESC, p.id DESC LIMIT ?",
        (account_id, *CLIP_BLOCKING_STATUSES, n),
    ).fetchall()
    out: list[str] = []
    for r in rows:
        if not r["json"]:
            continue
        try:
            d = json.loads(r["json"] or "{}")
        except ValueError:
            d = {}
        ph = d.get("phash") if isinstance(d, dict) else None
        if ph:
            s = str(ph).strip()
            if s:
                out.append(s)
    return out


def _is_lookalike(clip: ClipRecord, recent_hashes: list[str]) -> bool:
    ch = (clip.phash or "").strip()
    if not ch or not recent_hashes:
        return False
    return any(_hamming(ch, h) <= PHASH_MAX_DISTANCE for h in recent_hashes)


def pick_clip(conn: sqlite3.Connection, acct: Account, now: datetime, clip_id: str | None = None,
              active_platforms: set[str] | None = None, mark: bool = True,
              block_hours: float | None = None,
              skip_campaigns: frozenset[str] | set[str] | None = None,
              refused: dict[str, str] | None = None,
              cfg: Config | None = None) -> tuple[ClipRecord, Campaign] | None:
    """Best ready clip for this account. A clip goes only to accounts of its own target platform (best_platform);
    a clip with no known target, or whose target platform has no active account, may go to any account of a
    platform the campaign accepts. Clips of the account's own niche come first, `general` campaigns are the fallback
    and other niches never go to it; a clip with no information-adding layer, or one that matches a clip already
    posted on the platform, is skipped and marked excluded (not with `mark` False: then nothing is changed).
    Clips that look like any of this account's last LOOKALIKE_RECENT_POSTS posts are deferred while any other
    eligible clip is ready, without marking or excluding them."""
    scanned, _stats = scan_clips(conn, acct, now, clip_id, active_platforms, mark=mark, block_hours=block_hours,
                                 skip_campaigns=skip_campaigns, refused=refused)
    if not scanned:
        return None
    pinned = db.kv_get(conn, f"{db.POST_NEXT_PREFIX}{acct.id}") or db.kv_get(conn, f"{db.POST_NEXT_PREFIX}*")
    if pinned:
        for _f, clip, camp in scanned:
            if clip.id == pinned:
                return clip, camp
    recent = _recent_account_phashes(conn, acct.id)
    if recent:
        rest = [s for s in scanned if not _is_lookalike(s[1], recent)]
        if rest:
            scanned = rest
    best_fit = max(f for f, _c, _k in scanned)
    cands = [(clip, camp) for f, clip, camp in scanned if f == best_fit]
    made = conn.execute("SELECT COUNT(*) n FROM posts WHERE account_id=? AND status IN ('published','unknown','lost')",
                        (acct.id,)).fetchone()["n"]  # per ACCOUNT: every account gets its own most-original first five
    if made < FIRST_POSTS_BY_ORIGINALITY:  # most original first (layers), then duration-aware score
        cands.sort(key=lambda cc: (-originality_layers(cc[0]), -clipmod.effective_clip_score(cc[0].score, cc[0].duration_s)))
        top = originality_layers(cands[0][0])
        pool = [cc for cc in cands if originality_layers(cc[0]) == top]  # rotation never trades originality away
    else:
        cands.sort(key=lambda cc: -clipmod.effective_clip_score(cc[0].score, cc[0].duration_s))
        pool = cands
    if cfg is not None:
        pool = _by_quality(conn, cfg, acct, now, pool)
    last = conn.execute("SELECT clip_id FROM posts WHERE account_id=? AND clip_id IS NOT NULL "
                        "ORDER BY id DESC LIMIT 1", (acct.id,)).fetchone()
    prev = db.get_clip(conn, last["clip_id"]) if last else None
    if prev is not None:  # rotate caption preset and card style so consecutive posts differ
        for clip, camp in pool:
            if (clip.caption_preset, clip.card_style) != (prev.caption_preset, prev.card_style):
                return clip, camp
    return pool[0]


def _by_quality(conn: sqlite3.Connection, cfg: Config, acct: Account, now: datetime,
                pool: list[tuple[ClipRecord, Campaign]]) -> list[tuple[ClipRecord, Campaign]]:
    """`pool` in the order the post quality loop predicts (PQ7: the same clips; the given order on any fault)."""
    try:
        from . import postquality

        camps = {clip.id: camp for clip, camp in pool}
        ordered = postquality.choose(conn, cfg, acct.id, [clip for clip, _camp in pool], now)
        return [(clip, camps[clip.id]) for clip in ordered]
    except Exception:  # noqa: BLE001  (PQ11)
        return pool


def idle_reason(conn: sqlite3.Connection, cfg: Config, acct: Account, now: datetime,
                min_hours: float = 12.0) -> tuple[float, str] | None:
    """(hours idle, reason) when the account has had nothing ready to post for min_hours or more, else None.

    Idle means: it is allowed to post (active, past its first days, not stopped, no unresolved unknown post), no ready
    clip can go to it now, and it has had none since the later of its last post and the end of its no-post days.
    An account that never posted counts only when ready clips exist for other niches but none for its own. Read only: nothing is
    marked or stored."""
    if not acct.active or (acct.created_at is None and acct.schedule_start is None):
        return None
    if db.blocked_until(conn, acct.id, cfg.block_hours, now=now):
        return None
    if conn.execute("SELECT 1 FROM posts WHERE account_id=? AND status='unknown' LIMIT 1", (acct.id,)).fetchone():
        return None
    tz = pacing.zone(cfg)
    local_today = now.astimezone(tz).date()
    if pacing.daily_cap(acct, local_today, conn, cfg) <= 0:
        return None  # still in its no-post days (or its own cap is 0): nothing is expected of it
    active_platforms = {a.platform for a in cfg.active_accounts()}
    sched = pacing.schedule_state(conn, cfg, acct, now)
    if sched is not None and not sched["open"]:
        return None  # its day is complete
    warm_why = ""
    if sched is not None and schedule.WARMUP in sched["open"]:
        warm, warm_why = warmup.ready(conn, cfg, acct, now=now)
        if warm:
            return None
    cands, stats = scan_clips(conn, acct, now, None, active_platforms, mark=False, block_hours=cfg.block_hours)
    if cands and (sched is None or schedule.PAID in sched["open"]):
        return None
    # Stay quiet when a ready clip exists whose campaign row is missing: its niche is unknown, so "nothing for this
    # account" cannot be said with confidence.
    if not warm_why and conn.execute(
            "SELECT 1 FROM clips c WHERE c.status='ready' AND NOT EXISTS (SELECT 1 FROM campaigns k WHERE k.id=c.campaign_id) "
            "AND NOT EXISTS (SELECT 1 FROM warmups w WHERE w.clip_id=c.id) LIMIT 1").fetchone():
        return None
    first_day = acct.schedule_start or acct.created_at + timedelta(days=pacing.NO_POST_DAYS)
    since = pacing._from_naive(datetime.combine(first_day, datetime.min.time()), tz)
    if acct.warmup_until is not None:
        since = max(since, pacing._from_naive(datetime.combine(acct.warmup_until, datetime.min.time()), tz))
    last = _last_post_time(conn, acct.id)
    if last:
        since = max(since, last)
    elif not stats["other_niche"] and not warm_why:
        return None  # never posted and no clip exists for other niches either: a young install, not an idle account
    hours = (now - _aware(since)).total_seconds() / 3600.0
    if hours < min_hours:
        return None
    return hours, warm_why or no_clip_reason(acct, stats)


def _machine_skip(conn: sqlite3.Connection, cfg: Config, now: datetime) -> str | None:
    """Why no account may post right now whatever its own state (PAUSE file, machine-wide gap), or None."""
    if cfg.paused:
        return "PAUSE file present"
    last = _last_post_time(conn)
    if last and now - last < timedelta(minutes=cfg.min_gap_between_posts_min):
        return "machine-wide post gap"
    if _submission_waiting(conn, cfg, now, intake_only=True):
        return "waiting to recheck campaign intake for a published post"
    return None


def _submission_waiting(conn: sqlite3.Connection, cfg: Config, now: datetime, *, intake_only: bool = False) -> bool:
    """A paid post is still inside its submission window without a submission. A warm-up must not start then: it can keep
    the loop busy for longer than that window. If intake_only, find an active intake retry that another upload could delay."""
    since = now - timedelta(minutes=SUBMIT_WINDOW_MIN)
    for r in conn.execute(
            f"SELECT p.id, p.account_id, p.posted_at, c.campaign_id FROM posts p JOIN clips c ON c.id=p.clip_id "
            f"WHERE {db.NOT_WARMUP} AND p.status IN ('published','unknown') AND p.posted_at {'>=' if intake_only else '>'} ? "
            "AND NOT EXISTS (SELECT 1 FROM submissions s WHERE s.post_id=p.id)", (iso(since),)).fetchall():
        if intake_only and submit_window.intake_hold(conn, r["id"]) is None:
            continue
        camp = db.get_campaign(conn, r["campaign_id"])
        if (camp is not None and not approval_policy.submission_reason(conn, camp.source) and submitmod.can_submit(camp.source)
                and submit_window.window_minutes(camp.source) is not None and not _inactive_account(cfg, r["account_id"])
                and not db.kv_get(conn, f"rulesgate:refused:{r['id']}")):
            return True
    return False


def _report_exact(conn: sqlite3.Connection, cfg: Config, acct: Account, refused: dict[str, str]) -> None:
    unpaid.report(conn, cfg, acct, refused, key=exactcaption.TOLD_PREFIX, what="clip with an exact caption")


def _account_verdict(conn: sqlite3.Connection, cfg: Config, acct: Account, now: datetime, clip_id: str | None = None,
                     read_only: bool = False,
                     skip_campaigns: frozenset[str] | set[str] | None = None) -> tuple[tuple[ClipRecord, Campaign] | None, str]:
    """(clip, campaign) the post stage would post for this account, or (None, the reason it would skip it). A picked
    paid clip comes with a reason too when a warm-up was due the same day and none was eligible (PS6). The ONE
    place that decides it, for post_stage and for plan_posts. `read_only` leaves no skip note and marks no clip."""
    if clip_id and not db.clip_reserved_for(conn, clip_id, acct.id):
        reserved = db.clip_reservation(conn, clip_id)
        account = cfg.account(reserved) if reserved else None
        if not reserved:
            return None, "This clip has conflicting account choices. Queue it again."
        if account is None:
            return None, f"The queued account {reserved} was removed. Queue this clip again."
        return None, f"This clip is queued for @{account.handle.lstrip('@') or account.id}."
    muted = _lane_muted(conn, cfg, f"post:{acct.platform}", now, note=not read_only)
    if muted:  # self-heal: this platform's post lane is stopped; other platforms and accounts are unaffected
        return None, f"self-heal lane muted ({muted})"
    sched = pacing.schedule_state(conn, cfg, acct, now)
    warm_due = sched is not None and schedule.WARMUP in sched["open"]
    warm_why = ""
    flag = db.connect_flag(conn, acct.id, now)
    if flag and not warm_due:  # Content Rewards said this account is not connected: decided before a pacing slot is looked at or used
        cands, stats = scan_clips(conn, acct, now, clip_id, {a.platform for a in cfg.active_accounts()}, mark=False,
                                  block_hours=cfg.block_hours)
        if not cands and stats.get("account_not_connected"):
            until = (datetime.fromisoformat(flag["ts"]).astimezone(timezone.utc)
                     + timedelta(hours=db.CONNECT_FLAG_HOURS)).isoformat(timespec="minutes")
            return None, f"account not connected on Content Rewards ({flag['platform']}), held until {until}"
    why = account_ready(conn, cfg, acct, now, by_hand=bool(clip_id) and not approvals.review(conn, clip_id))
    if why == "no pacing slot" and sched is not None:
        why += f": {pacing.schedule_note(conn, cfg, acct, now)}"
    elif why == "no pacing slot" and clip_id:
        why += _next_by_hand(conn, cfg, acct, now)
    if why and warm_due and read_only and acct.active and getattr(acct, "posting", True):  # the plan names a missing warm-up at any hour (PS6)
        warm, short = warmup.ready(conn, cfg, acct, now=now)
        why += "" if warm else f"; warm-up due, none eligible: {short}"
    if why:
        return None, why
    if warm_due:
        warm, why = warmup.ready(conn, cfg, acct, mark=not read_only, now=now)
        warm = [cc for cc in warm if clip_id in (None, cc[0].id)
                and db.clip_reserved_for(conn, cc[0].id, acct.id)
                and db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{cc[0].id}") is None]
        if warm and not _submission_waiting(conn, cfg, now):
            return warm[0], ""
        if not warm and not read_only and clip_id is None:
            warmup.notify_shortage(conn, cfg, acct, why, now)
        warm_why = ("warm-up waits: a paid post is still in its submission window" if warm
                    else f"warm-up due, none eligible: {why or 'the clip asked for is not a ready warm-up'}")
        if schedule.PAID not in sched["open"]:  # PS6: a paid clip only ever takes a paid slot of the day; a waiting warm-up blocks none
            return None, warm_why
    active_platforms = {a.platform for a in cfg.active_accounts()}
    refused: dict[str, str] = {}
    caption_refused: dict[str, str] = {}
    picked = unpaid.pick(conn, acct, before_paid=True, clip_id=clip_id, refused=refused) or pick_clip(
        conn, acct, now, clip_id, active_platforms, mark=not read_only, block_hours=cfg.block_hours, cfg=cfg,
        skip_campaigns=skip_campaigns, refused=caption_refused) or unpaid.pick(conn, acct, before_paid=False, clip_id=clip_id, refused=refused)
    if refused and not read_only:
        unpaid.report(conn, cfg, acct, refused)
    if caption_refused and not read_only:
        _report_exact(conn, cfg, acct, {cid: why for cid, why in caption_refused.items() if not why.startswith(disclosure.REFUSED)})
        unpaid.report(conn, cfg, acct, {cid: why for cid, why in caption_refused.items() if why.startswith(disclosure.REFUSED)},
                      key="disclosure_refused", what="paid clip")
    if not picked:
        if caption_refused:
            return None, "; ".join(dict.fromkeys(caption_refused.values()))
        if clip_id in refused:  # the person's own clip, asked for by id
            return None, f"no eligible clip: {refused[clip_id]}"
        _c, stats = scan_clips(conn, acct, now, clip_id, active_platforms, mark=False, block_hours=cfg.block_hours,
                               skip_campaigns=skip_campaigns)
        return None, (f"{warm_why}; " if warm_why else "") + "no eligible clip: " + (
            _asked_clip_reason(conn, acct, clip_id, stats) if clip_id else no_clip_reason(acct, stats))
    return picked, warm_why


def plan_posts(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> list[dict[str, Any]]:
    """What post_stage would do for each configured account alone right now, in cfg.accounts order, as
    {account, platform, active, action ('would_post' | 'skip'), reason, clip (id or ''), campaign (title or '')}.
    Changes nothing: the decisions run on an in-memory copy of the database (the pacing day plan and jitter are
    drawn and stored by the code that decides, so the real database must not be the one they write to), a clip is
    never marked excluded and no skip note is logged. Opens no browser and uses no network. The row of an account with
    a schedule also has `phase` and `next_kind` (warmup, paid or '' when the day is complete)."""
    now = now or datetime.now(timezone.utc)
    snap = sqlite3.connect(":memory:")
    snap.row_factory = sqlite3.Row
    try:
        conn.backup(snap)
        machine = _machine_skip(snap, cfg, now)
        out: list[dict[str, Any]] = []
        for acct in cfg.accounts:
            row = {"account": acct.id, "platform": acct.platform, "active": bool(acct.active), "action": "skip",
                   "reason": "", "clip": "", "campaign": ""}
            sched = pacing.schedule_state(snap, cfg, acct, now)
            if sched is not None:
                row.update(phase=sched["phase"], next_kind=sched["next_kind"] or "")
            if machine:
                row["reason"] = machine
            elif not acct.active:
                row["reason"] = "inactive"
            else:
                picked, why = _account_verdict(snap, cfg, acct, now, read_only=True)
                if picked:
                    label = picked[1].title or ""
                    row.update(action="would_post", clip=picked[0].id, reason=why,
                               campaign=f"warm-up: {label}" if picked[1].source == warmup.SOURCE else label)
                else:
                    row["reason"] = why
            out.append(row)
        return out
    finally:
        snap.close()


def _exact_posting_problem(conn: sqlite3.Connection, camp: Campaign, platform: str,
                           exact: tuple[str, str] | None) -> str | None:
    if exact is None:
        return None
    if problem := exactcaption.pair_problem(camp, exact):
        return problem
    # an edited caption of the person's own clip sells nothing, so it needs no ad label
    return disclosure.posting_problem(exact[0], camp, platform, _extra_rules(conn, camp)) if disclosure.paid(camp) else None


def last_check(conn: sqlite3.Connection, acct: Account, clip: ClipRecord, camp: Campaign, caption: str, tags: list[str],
               title: str, *, watermark_ok: bool = False, cfg: Config | None = None) -> tuple[list[str], list[str]]:
    """The compliance check right before a post: (what the campaign breaks for this account, what the clip breaks)."""
    from . import clip as clipmod, picture_qc, picture_rules
    from .post import handed_text, paid_text

    _ = watermark_ok  # settings.watermark_path never proves a logo was drawn; clip evidence is authoritative
    rules = _extra_rules(conn, camp)
    clip_ev = _stored_evidence(clip)
    current = db.get_campaign(conn, camp.id) or camp
    if blocked := joinpolicy.block(conn, current, rules):
        return [blocked], []
    if clipsterbrief.applies(camp):
        if blocked := campaign_block(conn, current):
            return [blocked], []
        if clip_ev.get("clipster_brief_revision") != clipsterbrief.revision(current, rules):
            return [], ["The Clipster brief changed or the clip has no brief evidence."]
    if approval_policy.pasted_campaign(current) and not handcampaign.has_brief_evidence(current, clip_ev, rules):
        return [], ["The campaign rules changed or the clip has no passing check of them."]
    warmup_problems: list[str] = []
    if camp.source == warmup.SOURCE:
        if cfg is None:
            from .config import load

            cfg = load()
        if problem := warmup.source_problem(conn, cfg, acct, clip.id):
            warmup_problems.append(problem)
        if any(disclosure.holds_tag(text) for text in (caption, title, *tags)):
            warmup_problems.append("warm-up clip must not carry a paid ad label")
        if problem := warmup.cc_credit_problem(conn, clip.id, caption):
            warmup_problems.append(problem)
    campaign_problems = [] if camp.source == warmup.SOURCE else compliance.check_campaign_for_account(
        camp, acct, compliance.get_account_followers(conn, acct),
        rules_text=rules, conn=conn, clip_evidence=clip_ev, clip_path=clip.path)
    clip_problems = compliance.check_clip_and_caption_compliance(
        camp, clip, {"caption": caption, "hashtags": tags, "title": title}, acct.platform, rules_text=rules)
    demands = picture_rules.read(f"{camp.brief_text}\n{rules}", camp.title)
    if demands.caption_credit or demands.episode_link:
        episode_url = str(_stored_evidence(clip).get("episode_url") or "")
        exact = exactcaption.get(conn, clip.id)
        if disclosure.paid(camp):
            displayed, _ = paid_text(acct.platform, caption, tags, exact, camp, rules)
        else:
            displayed, _ = handed_text(acct.platform, caption, tags, exact)
        if problem := clipmod.credit_problem(demands, displayed, episode_url):
            clip_problems.append(problem)
    if demands.picture_fill:
        check = picture_qc.measure(clip.path)
        if not check["passed"]:
            clip_problems.append(check["reason"])
    return campaign_problems, warmup_problems + clip_problems


def post_stage(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None, account_id: str | None = None,
               clip_id: str | None = None, dry_run: bool = False,
               *, render_sha256: str | None = None) -> list[dict[str, Any]]:
    """Make at most one post (machine-wide gap between posts). Returns action records."""
    now = now or datetime.now(timezone.utc)
    if not dry_run:
        approvals.prepare(conn, cfg, now)
        note_clipster_unlinked(conn, cfg, now)
        note_vyro_unlinked(conn, cfg, now)
    machine = _machine_skip(conn, cfg, now)
    if machine:
        pressed = cfg.account(account_id) if account_id and clip_id else None
        if machine == "machine-wide post gap" and pressed is not None:
            machine += _next_by_hand(conn, cfg, pressed, now)
        return [{"action": "skip", "reason": machine}]
    if not dry_run:  # a claim stored by a process that died: its stop comes before the next post
        warmup.act_on_stored(conn, cfg, now)
        try:
            warmup.hand_over(conn, cfg, now)
        except Exception as e:  # noqa: BLE001  the warm-up lane never stops the paid one
            log_event(cfg, STAGE, "error", "warm-ups could not be handed over", error=repr(e)[:200])
    accounts = [a for a in cfg.accounts if account_id in (None, a.id)]
    n_today = lambda a: conn.execute(  # noqa: E731
        "SELECT COUNT(*) n FROM posts WHERE account_id=? AND posted_at > ?", (a.id, iso(now - timedelta(hours=24)))
    ).fetchone()["n"]
    accounts.sort(key=n_today)
    reasons: list[dict[str, Any]] = []
    _log_inactive_skips(cfg, "post", [a.id for a in accounts if not a.active])
    status_ok: dict[str, bool] = {}  # campaign id -> result of the selection check
    remaining = deque(accounts)
    while remaining:
        acct = remaining.popleft()
        held = {cid for cid, ok in status_ok.items() if not ok}
        picked, why = _account_verdict(conn, cfg, acct, now, clip_id, read_only=dry_run, skip_campaigns=held)
        while picked and not dry_run and not _status_allows_post(conn, cfg, picked[1], now, status_ok):
            # its campaign is not accepting (or its status is unknown): the account falls through to its next eligible
            # clip of another campaign in this same pass; nothing was written and no browser was opened
            held = {cid for cid, ok in status_ok.items() if not ok}
            picked, why = _account_verdict(conn, cfg, acct, now, clip_id, read_only=dry_run, skip_campaigns=held)
        if not picked:
            reasons.append({"action": "skip", "account": acct.id, "reason": why})
            continue
        clip, camp = picked
        # the campaign is read again: its page may have been fetched, and its rules changed, since the clip was picked
        exact = exactcaption.get(conn, clip.id)  # the one reading this post is made from (R14)
        camp = with_rules(conn, db.get_campaign(conn, camp.id) or camp, acct.platform)
        exact_why = _exact_posting_problem(conn, camp, acct.platform, exact)
        if exact_why:
            if not dry_run:
                _report_exact(conn, cfg, acct, {clip.id: exact_why})
            reasons.append({"action": "skip", "account": acct.id, "reason": f"exact caption: {exact_why}"})
            continue
        caption, tags, _title = _post_text(conn, clip, camp, acct.platform, acct.niche, exact)
        camp_rules = _extra_rules(conn, camp)
        if disclosure.paid(camp) and (why := disclosure.posting_problem(caption, camp, acct.platform, camp_rules)):
            if not dry_run:
                log_event(cfg, STAGE, "warn", "paid caption held", clip_id=clip.id, account_id=acct.id, reason=why)
            reasons.append({"action": "skip", "account": acct.id, "reason": why})
            continue
        recorded_hook = str(_stored_evidence(clip).get("hook_overlay_text") or "")
        if hook_why := requirements.hook_text_problem(recorded_hook, camp, camp_rules):
            if not dry_run:
                log_event(cfg, STAGE, "warn", "required hook held", clip_id=clip.id, account_id=acct.id, reason=hook_why)
            reasons.append({"action": "skip", "account": acct.id, "reason": hook_why})
            continue
        wm_ok = False
        pre_post_camp_v, pre_post_clip_v = last_check(conn, acct, clip, camp, caption, tags, _title, watermark_ok=wm_ok, cfg=cfg)
        if pre_post_camp_v or pre_post_clip_v:
            if pre_post_clip_v and not dry_run:
                _exclude_clip(conn, clip.id, "compliance: " + "; ".join(pre_post_clip_v))
            reasons.append({
                "action": "skip",
                "account": acct.id,
                "reason": "compliance: " + ", ".join(pre_post_camp_v + pre_post_clip_v),
            })
            continue
        cap = HASHTAG_CAPS.get(acct.platform)
        if cap and len(tags) > cap:
            log_event(cfg, STAGE, "warn", "required tags push hashtags over the platform cap, keeping all required",
                      clip_id=clip.id, platform=acct.platform, cap=cap, hashtags=len(tags),
                      required=len(camp.required_tags))
        if dry_run:
            if why := _render_refusal(clip.path, render_sha256):
                return [{"action": "skip", "account": acct.id, "clip": clip.id, "reason": why}]
            return [{"action": "would_post", "account": acct.id, "clip": clip.id, "caption": caption, "hashtags": tags}]
        result = _do_post(conn, cfg, acct, clip, caption, tags, now, exact, render_sha256=render_sha256)
        if (result.get("reason") or "").startswith(campaignstatus.PUBLISH_HELD):
            reasons.append(result)
            status_ok[camp.id] = False
            remaining.appendleft(acct)
            continue
        return [result]
    return reasons or [{"action": "skip", "reason": "no accounts configured"}]


def _status_allows_post(conn: sqlite3.Connection, cfg: Config, camp: Campaign, now: datetime,
                        seen: dict[str, bool]) -> bool:
    """Read each selected Content Rewards campaign once per pass, before any social upload starts."""
    if _norm_source(camp.source) != "contentrewards":
        return True
    if camp.id not in seen:
        seen[camp.id] = campaignstatus.check_posting_intake(conn, cfg, camp, now) is None
    return seen[camp.id]


def _cover_forbidden(conn: sqlite3.Connection, cfg: Config, clip: ClipRecord) -> bool:
    """True when the rule text of the clip's campaign forbids covers (EC6). Text that can not be read forbids nothing."""
    try:
        camp = db.get_campaign(conn, clip.campaign_id)
        return camp is not None and requirements.forbids_cover(
            f"{camp.title}\n{camp.brief_text}\n{_extra_rules(conn, camp)}")
    except Exception as e:  # noqa: BLE001  never blocks the post
        log_event(cfg, STAGE, "warn", "cover rule not readable, cover made as usual", clip_id=clip.id, error=type(e).__name__)
        return False


def _make_cover_safe(cfg: Config, clip: ClipRecord) -> Path | None:
    """One JPEG frame of the clip as the chosen thumbnail, or None. Never raises, never blocks the post."""
    try:
        from .post import cover as covermod

        made = covermod.make_cover(clip.path, float(clip.duration_s or 0.0))
        if made is None:
            log_event(cfg, STAGE, "warn", "cover not made, posting without one", clip_id=clip.id)
        return made
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "warn", "cover step crashed, posting without one", clip_id=clip.id,
                  error=type(e).__name__)
        return None


def _post_notes(notes: list[str]) -> tuple[str, str]:
    """(cover note, processing note) out of the uploader notes, for the one log line per post."""
    cover = next((n for n in notes if n.startswith(("cover", "no cover"))), "")
    processing = "; ".join(n for n in notes if n.startswith(("processing at publish", "published before processing")))
    return cover, processing


def _one_line(text: str, limit: int = 200) -> str:
    return " ".join(str(text or "").split())[:limit]


def _youtube_title_for_log(platform: str, caption: str) -> str:
    if platform != "youtube":
        return ""
    try:
        from .post import captions

        return captions.youtube_title(caption)
    except Exception:  # noqa: BLE001
        return ""


def _give_try_back(conn: sqlite3.Connection, key: str) -> None:
    db.kv_set(conn, f"post_attempts:{key}", max(0, int(db.kv_get(conn, f"post_attempts:{key}", "0") or 0) - 1))


def _render_refusal(path: str, expected_sha256: str | None) -> str | None:
    if expected_sha256 is None:
        return None
    try:
        if sha256_file(Path(path)).lower() == expected_sha256.strip().lower():
            return None
    except OSError:
        return "The clip file could not be read."
    return "The clip file changed. Queue the current render."


def _post_claim_lock(home: Path, clip_id: str) -> Any:
    slug = hashlib.sha256(str(clip_id).encode("utf-8")).hexdigest()[:24]
    return post_browser.file_lock(home / "locks" / f"post-claim-{slug}.lock", wait_seconds=0)


def _do_post(conn: sqlite3.Connection, cfg: Config, acct: Account, clip: ClipRecord, caption: str,
             tags: list[str], now: datetime, exact: Any = _READ, *,
             render_sha256: str | None = None) -> dict[str, Any]:
    try:
        with _post_claim_lock(cfg.home, clip.id):
            return _do_claimed_post(conn, cfg, acct, clip, caption, tags, now, exact, render_sha256=render_sha256)
    except post_browser.LockBusy:
        return {"action": "skip", "account": acct.id, "clip": clip.id, "reason": "This clip is already being posted."}


def _do_claimed_post(conn: sqlite3.Connection, cfg: Config, acct: Account, clip: ClipRecord, caption: str,
             tags: list[str], now: datetime, exact: Any = _READ, *,
             render_sha256: str | None = None) -> dict[str, Any]:
    key = f"{clip.id}:{acct.id}"
    try:
        post_fn = getattr(importlib.import_module("autoclip.post"), "post")
        if not callable(post_fn):  # `autoclip.post.post` is a submodule that __init__ did not re-export
            post_fn = getattr(post_fn, "post")
    except (ImportError, AttributeError) as e:
        log_event(cfg, STAGE, "error", "post lane unavailable", error=repr(e))
        return {"action": "error", "account": acct.id, "reason": "post lane unavailable"}
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT status, path, campaign_id FROM clips WHERE id=?", (clip.id,)).fetchone()
        waiting = ("ready", unpaid.STATUS) if clip.campaign_id == unpaid.CAMPAIGN_ID else ("ready",)
        why = None
        if row is None or row["status"] not in waiting or row["campaign_id"] != clip.campaign_id:
            why = "The clip is no longer ready."
        elif db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{clip.id}") is not None:
            why = "This clip is held."
        elif not db.clip_reserved_for(conn, clip.id, acct.id):
            why = "This clip is reserved for another account. Queue it again to change the account."
        elif conn.execute(
            "SELECT 1 FROM posts WHERE "
            "(idempotency_key=? OR (clip_id=? AND (platform=? OR account_id=?))) "
            "AND (status IN ('published','unknown','pending','lost','submitted') OR posted_at IS NOT NULL)",
            (key, clip.id, acct.platform, acct.id),
        ).fetchone():
            why = "The clip already has a post on this platform."
        elif row["path"] != clip.path:
            why = "The clip file changed. Queue the current render."
        else:
            why = _render_refusal(row["path"], render_sha256)
        campaign = db.get_campaign(conn, clip.campaign_id)
        if not why and campaign and not approvals.allowed(conn, clip, campaign, acct, now, verify_file=True):
            why = "This clip needs a fresh approval in Ready for you."
        fresh_exact = exactcaption.get(conn, clip.id)
        if not why and exact is not _READ and exact != fresh_exact:
            why = exactcaption.CHANGED
        if why:
            return {"action": "skip", "account": acct.id, "clip": clip.id, "reason": why}
        exact = fresh_exact

        attempts_key = f"post_attempts:{key}"
        attempts = int(db.kv_get(conn, attempts_key, "0") or 0) + 1
        db.kv_set(conn, attempts_key, attempts, commit=False)
        if attempts > MAX_FAILS:
            conn.execute("UPDATE clips SET status='failed' WHERE id=?", (clip.id,))
            return {"action": "give_up", "account": acct.id, "clip": clip.id, "reason": "The posting retry limit was reached."}
        # Only retry a row that did not reach the publish click.
        pid = conn.execute(
            "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status) VALUES(?,?,?,?, 'pending') "
            "ON CONFLICT(idempotency_key) DO UPDATE SET status='pending' RETURNING id",
            (clip.id, acct.id, acct.platform, key),
        ).fetchone()["id"]
        conn.execute("UPDATE clips SET status='posting' WHERE id=?", (clip.id,))
        db.kv_set(conn, f"posting_since:{clip.id}", iso(now), commit=False)
    began = datetime.now(timezone.utc)
    cover: Path | None = None
    raised = False
    try:
        if not _cover_forbidden(conn, cfg, clip):
            cover = _make_cover_safe(cfg, clip)  # None never blocks or delays the post (CV3)
        res = run_sync(post_fn, cfg, acct.platform, acct.id, clip.path, caption, tags, cover, key)
        status, url, post_id = res.status, res.post_url, res.post_id
        verified, short, evidence, error = bool(res.verified_public), bool(res.short_confirmed), res.evidence_dir, res.error
        res_notes = [n for n in (getattr(res, "notes", None) or []) if isinstance(n, str)]
    except Exception as e:  # noqa: BLE001  an exception mid-upload may have published: treat as unknown, never retry
        log_event(cfg, STAGE, "error", "post raised, marking unknown", account_id=acct.id, error=repr(e),
                  tb=traceback.format_exc(limit=6))
        raised = True
        status, url, post_id, verified, short, evidence, error = "unknown", None, None, False, False, None, repr(e)
        res_notes = []
        row = conn.execute("SELECT status, error FROM posts WHERE id=?", (pid,)).fetchone()
        if (warmup.row_of(conn, clip.id) is not None and row["status"] in ("unknown", "published")
                and youtube.copyright_notice(row["error"])):
            error = f"{row['error']}; {error}"  # the notice post() had stored stays beside the failure (PSR5)
        _sh_capture(cfg, "post", e, conn=conn, context={"campaign_id": clip.campaign_id, "account_id": acct.id,
                                                       "post_id": pid, "platform": acct.platform})
    # A recheck or the upload's click marker may already know more than the returned result.
    conn.execute("BEGIN IMMEDIATE")
    saved = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
    if saved["status"] in ("published", "lost", "submitted") or (
        saved["status"] == "unknown" and status != "published"
    ):
        status, url, post_id = saved["status"], saved["post_url"], saved["post_id"]
        verified, short, evidence = saved["verified_public"], saved["short_confirmed"], saved["evidence_dir"]
        if raised and saved["status"] == "unknown":  # what broke is written down, not only that the outcome is open
            conn.execute("UPDATE posts SET error=? WHERE id=?", (error, pid))
        else:
            error = saved["error"] or error
    else:
        conn.execute(
            "UPDATE posts SET status=?, post_url=?, post_id=?, verified_public=?, short_confirmed=?, "
            "evidence_dir=COALESCE(?, evidence_dir), error=?, "
            "posted_at=COALESCE(posted_at, CASE WHEN ? IN ('published','unknown') THEN ? END) WHERE id=?",
            (status, url, post_id, int(verified), int(short), evidence and str(evidence), error, status, iso(), pid),
        )
    waiting = unpaid.STATUS if clip.campaign_id == unpaid.CAMPAIGN_ID else "ready"
    if db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{clip.id}") is not None:
        waiting = "excluded"
    new_clip_status = {"published": "posted", "unknown": "posting"}.get(status, waiting)
    conn.execute("UPDATE clips SET status=? WHERE id=? AND status='posting'", (new_clip_status, clip.id))
    conn.execute("DELETE FROM kv WHERE key=?", (f"posting_since:{clip.id}",))
    if status in ("published", "unknown"):
        conn.execute(
            "DELETE FROM kv WHERE key IN (?, ?) AND value=?",
            (f"{db.POST_NEXT_PREFIX}{acct.id}", f"{db.POST_NEXT_PREFIX}*", clip.id),
        )
    conn.commit()
    if status in ("published", "unknown"):
        _copy_clip_evidence(cfg, clip, pid)
    if status == "published":  # the sweep comes after the hand-in, but in this pass (LT1)
        conn.execute("DELETE FROM kv WHERE key=?", (JANITOR_LAST,))
        conn.commit()
    is_warmup = warmup.row_of(conn, clip.id) is not None
    ended = now + max(timedelta(0), datetime.now(timezone.utc) - began)  # an attempt can take an hour: waits count from its end
    held_back = is_warmup and status == "failed_safe" and warmup.after_failed(conn, cfg, acct.id, clip.id, pid, error, ended)
    # Local profile, caption and campaign holds do not count against the account.
    intake_held = status == "failed_safe" and (error or "").startswith(campaignstatus.PUBLISH_HELD)
    no_fault = intake_held or held_back or (error or "").startswith(("profile busy", "lock busy", exactcaption.CHANGED, disclosure.REFUSED, "Posting stopped: ", "Instagram identity: "))
    if status == "failed_safe" and no_fault:
        _give_try_back(conn, key)
        if (error or "").startswith("Instagram identity: "):  # the account waits, so that the others get their turn
            db.kv_set(conn, f"retry_after:{acct.id}", iso(ended + timedelta(minutes=RETRY_WAIT_MIN)))
    elif status == "failed_safe":
        db.kv_set(conn, f"retry_after:{acct.id}", iso(now + timedelta(minutes=RETRY_WAIT_MIN)))
        from .selfheal import is_brief_refusal

        # SV6: a campaign refusing this one clip says nothing about the account.
        n = 0 if is_brief_refusal(error) else db.kv_incr(conn, f"consec_fail:{acct.id}")
        if n >= 3:
            db.kv_set(conn, f"cooldown:{acct.id}", iso(now + timedelta(hours=3)))
            db.kv_set(conn, f"consec_fail:{acct.id}", 0)
        _note_challenge(conn, acct.id, error)
    elif status == "published":
        db.kv_set(conn, f"consec_fail:{acct.id}", 0)
        _sh_success(conn, f"post:{acct.platform}")
    if status == "failed_safe" and error and not no_fault:
        _sh_capture(cfg, "post", conn=conn, message=error, evidence_dir=evidence,
                    context={"campaign_id": clip.campaign_id, "account_id": acct.id, "post_id": pid,
                             "platform": acct.platform})
    cover_note, processing_note = _post_notes(res_notes)
    title_for_log = exact[1] if exact and acct.platform == "youtube" else _youtube_title_for_log(acct.platform, caption)
    # One human readable line per post, after post() returned: platform, account, title (YouTube), cover and
    # processing notes. Notes are short fixed phrases from the uploaders, never page bodies or tokens.
    log.info("post %s account=%s status=%s%s cover=%s%s", acct.platform, acct.id, status,
             f' title="{_one_line(title_for_log)}"' if title_for_log else "",
             _one_line(cover_note) or ("no cover" if cover is None else "not reported"),
             f" processing={_one_line(processing_note)}" if processing_note else "")
    log_event(cfg, STAGE, "info" if status == "published" else "warn", "post attempt", account_id=acct.id,
              clip_id=clip.id, platform=acct.platform, status=status, post_url=url, error=error,
              title=title_for_log, cover=cover_note, processing=processing_note)
    out: dict[str, Any] = {
        "action": "post", "account": acct.id, "clip": clip.id, "status": status,
        "post_url": url, "post_id": post_id, "reason": error,
    }
    if intake_held:
        return {"action": "skip", "account": acct.id, "clip": clip.id, "reason": error}
    if is_warmup:  # no campaign: nothing to submit (PS5)
        if not held_back:
            warmup.after_published(conn, cfg, acct.id, pid, [error or "", *res_notes])
        return out
    if status == "published" and approval_policy.pasted_campaign(campaign):
        if url and verified:
            out.update(hand_in_required=True, campaign_url=campaign.url)
        return out
    if status == "published":
        # Content Rewards only takes a link within 30 minutes of the post going live: submit in this same cycle.
        try:
            out["submit"] = submit_stage(conn, cfg, post_id=pid)
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "error", "immediate submit crashed", post_id=pid, error=repr(e),
                      tb=traceback.format_exc(limit=6))
            out["submit"] = [{"action": "error", "post": pid, "reason": repr(e)}]
    return out


def _copy_clip_evidence(cfg: Config, clip: ClipRecord, post_id: int) -> None:
    """clip.py writes <clip_id>.evidence.json next to the mp4: keep a copy as $AUTOCLIP_HOME/evidence/<post_id>.json."""
    src = Path(clip.path).with_suffix(".evidence.json")
    try:
        if not src.exists():
            log_event(cfg, STAGE, "warn", "clip evidence file missing", clip_id=clip.id, path=str(src))
            return
        cfg.evidence_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, cfg.evidence_dir / f"{post_id}.json")
    except OSError as e:
        log_event(cfg, STAGE, "error", "could not copy clip evidence", clip_id=clip.id, error=repr(e))


def _note_challenge(conn: sqlite3.Connection, account_id: str, error: str | None) -> None:
    """Safety net: if an error text shows a login or challenge page and the post lane logged no event, log one."""
    if not error:
        return
    e = error.lower()
    kind = ("captcha" if "captcha" in e else "login_required" if "login" in e or "sign in" in e else
            "challenge" if "challenge" in e or "checkpoint" in e else
            "action_block" if "action block" in e or "try again later" in e else None)
    if kind is None:
        return
    since = iso(datetime.now(timezone.utc) - timedelta(minutes=5))
    if not conn.execute("SELECT 1 FROM account_events WHERE account_id=? AND ts>?", (account_id, since)).fetchone():
        db.record_event(conn, account_id, kind, error[:300])


# ---- submit stage --------------------------------------------------------------------------------

RECONNECT_RETRY_MIN = 30  # the owner has to reconnect the account: asking every minute only keeps the browser busy
CLIPSTER_MAX_AGE_H = 24  # Clipster: "Submitted within 24 hours of being published"


def _next_reconnect_try(posted: datetime | None, now: datetime) -> datetime:
    """When to submit again after "connect the account first"; far away when that would be after the marketplace stopped
    taking the post: the 24 hours win over the half hour wait."""
    if posted is not None and now + timedelta(minutes=RECONNECT_RETRY_MIN) - posted > timedelta(hours=CLIPSTER_MAX_AGE_H):
        return now + timedelta(days=3650)
    return now + timedelta(minutes=RECONNECT_RETRY_MIN - SUBMIT_RETRY_MIN)


def _expire_stale(
    conn: sqlite3.Connection,
    post_id: int,
    campaign_id: str,
    last_error: str | None = None,
    *,
    window_label: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Write one `expired` row when a post misses its submit window. Carries the last error the retries met."""
    if conn.execute("SELECT 1 FROM submissions WHERE post_id=?", (post_id,)).fetchone():
        return False
    label = window_label or f"{SUBMIT_WINDOW_MIN} min"
    ref = f"older than {label}, never submitted"
    if last_error:
        ref += f"; last error: {last_error}"
    conn.execute("INSERT OR IGNORE INTO submissions(id,post_id,campaign_id,status,marketplace_ref,submitted_at) "
                 "VALUES(?,?,?,?,?,?)", (db.new_id(), post_id, campaign_id, "expired", ref[:500], iso(now)))
    conn.commit()
    return True


def _note_submit_failure(conn: sqlite3.Connection, post_id: int, why: str) -> None:
    """Count a failed attempt and keep its text. Failures never stop the retries: only the window closing does."""
    db.kv_incr(conn, f"fail:submit:{post_id}")
    db.kv_set(conn, f"err:submit:{post_id}", (why or "unknown error")[:300])


def _first_submit_capture_cfg(cfg: Config, post_id: int) -> bool:
    """_first_submit_capture on its own short lived connection (the gate runs on the stage thread)."""
    c = db.connect(cfg)
    try:
        return _first_submit_capture(c, post_id)
    finally:
        c.close()


def _first_submit_capture(conn: sqlite3.Connection, post_id: int) -> bool:
    """Submit retries every minute inside the 30 minute window, so one post's retries count as ONE occurrence for
    self-heal (otherwise a short marketplace glitch would mute the lane before it could recover). Failures of
    different posts still add up."""
    key = f"sh:submit_captured:{post_id}"
    if db.kv_get(conn, key) is not None:
        return False
    db.kv_set(conn, key, "1")
    return True


def _submit_retry_min(wmin: int | None, posted: datetime | None, now: datetime) -> int:
    """Minutes between two tries of one post (HW1)."""
    late = wmin is not None and posted is not None and now - posted > timedelta(minutes=submit_window.WINDOW_MINUTES)
    return SUBMIT_LATE_RETRY_MIN if late else SUBMIT_RETRY_MIN


def submit_stage(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None, post_id: int | None = None) -> list[dict[str, Any]]:
    """Submit at most one published, publicly visible post that has no submission yet.

    The submit lane writes the submissions row itself (submitted, unknown, expired); this stage only reads the
    result. Posts older than the 30 minute window are marked expired without opening a browser. The browser part
    runs on a plain thread (patchright sync API)."""
    now = now or datetime.now(timezone.utc)
    if cfg.paused:
        return [{"action": "skip", "reason": "PAUSE file present"}]
    # `last:submit` is the last submit that really used the marketplace (submitted or unknown): human pace between
    # two of those. It does NOT slow retries of a post that is not public or not accepted yet (see below).
    last = db.kv_time(conn, "last:submit")
    paced = post_id is None and last and now - _aware(last) < timedelta(minutes=SUBMIT_GAP_MIN)
    q = ("SELECT p.id, p.post_url, p.verified_public, p.platform, p.posted_at, p.account_id, c.campaign_id FROM posts p "
         "JOIN clips c ON c.id=p.clip_id "
         "WHERE p.status='published' AND p.post_url IS NOT NULL AND p.post_url!='' "
         "AND NOT EXISTS (SELECT 1 FROM submissions s WHERE s.post_id=p.id) ")
    args: tuple = ()
    if post_id is not None:
        q += "AND p.id=? "
        args = (post_id,)
    inactive_skipped: set[str] = set()
    try:
        rows = conn.execute(q + "ORDER BY p.id", args).fetchall()
        # First every post whose window is over, so a submission below never leaves one of them open for another pass.
        waiting = []
        for r in rows:
            camp = db.get_campaign(conn, r["campaign_id"])
            if camp is None or approval_policy.hand_campaign(camp.source):
                continue
            if blocked := joinpolicy.block(conn, camp, _extra_rules(conn, camp)):
                log_event(cfg, "submit", "warn", "submit held by policy", post=r["id"], campaign=camp.id, reason=blocked)
                continue
            intake_hold = submit_window.intake_hold(conn, r["id"])
            if intake_hold is not None:
                expired = submit_window.expire_if_stale(conn, r, r["campaign_id"], now, source=camp.source, cfg=cfg)
                if expired is not None or now < intake_hold[0]:
                    continue
            if camp.status in ("gated", "done") or paced:
                continue
            if approval_policy.manual_reason(conn, camp.source) or not submitmod.can_submit(camp.source):
                continue
            if db.kv_get(conn, f"rulesgate:refused:{r['id']}"):
                continue  # the campaign rules check refused this post: never retried automatically (owner was told once)
            posted = None
            if r["posted_at"]:
                try:
                    posted = _aware(datetime.fromisoformat(r["posted_at"]))
                except ValueError:
                    posted = None
            wmin = submit_window.window_minutes(camp.source)
            if wmin is not None and posted is not None and now - posted > timedelta(minutes=wmin):
                err = db.kv_get(conn, f"err:submit:{r['id']}")
                _expire_stale(conn, r["id"], r["campaign_id"], err, window_label=f"{wmin} min", now=now)
                if err and is_campaign_sound_rejection(err):
                    q_count = quarantine_sound_blocked_campaign(conn, r["campaign_id"], err)
                    log_event(cfg, STAGE, "info", "campaign sound-blocked: quarantined ready clips",
                              campaign_id=r["campaign_id"], post_id=r["id"], quarantined=q_count)
                log_event(cfg, STAGE, "warn", "submit window passed, post expired", post_id=r["id"],
                          campaign_id=r["campaign_id"], last_error=err, notify_owner=True,
                          account_id=r["account_id"] if "account_id" in r.keys() else None)
                continue
            mkt = _norm_source(camp.source)
            tried = db.kv_time(conn, f"last:submit_try:{r['id']}")
            if (tried and mkt == "clipster" and posted is not None
                    and now - posted > timedelta(hours=CLIPSTER_MAX_AGE_H)):
                err = db.kv_get(conn, f"err:submit:{r['id']}")
                if _expire_stale(conn, r["id"], r["campaign_id"], err, window_label=f"{CLIPSTER_MAX_AGE_H} h", now=now):
                    log_event(cfg, STAGE, "warn", "submit window passed, post expired", post_id=r["id"],
                              campaign_id=r["campaign_id"], last_error=err, notify_owner=True,
                              account_id=r["account_id"] if "account_id" in r.keys() else None)
                continue
            waiting.append((r, wmin, posted, mkt, tried, intake_hold))
        # Never tried first, then the one tried longest ago: a post that keeps failing cannot hold up the posts behind it.
        waiting.sort(key=lambda w: (_aware(w[4]).timestamp() if w[4] else 0.0, w[0]["id"]))
        for r, wmin, posted, mkt, tried, intake_hold in waiting:
            if cfg.paused:
                return [{"action": "skip", "reason": "PAUSE file present"}]  # the owner paused during this pass
            camp = db.get_campaign(conn, r["campaign_id"])  # read again: an earlier post of this pass may have closed it
            if camp is None or camp.status in ("gated", "done"):
                continue
            if _inactive_account(cfg, r["account_id"]):  # inactive account: no browser work for its posts
                inactive_skipped.add(r["account_id"])
                continue
            if _lane_muted(conn, cfg, f"submit:{(camp.source or '').lower()}", now):
                continue  # self-heal: this marketplace's submit lane is stopped (the expiry check above still ran)
            if mkt == "clipster" and db.blocked_until(
                    conn, f"marketplace:{mkt}", float(getattr(cfg, "block_hours", 48.0) or 48.0), now=now) is not None:
                continue  # the marketplace itself is stopped (its other lanes check this inside the browser step)
            cool_rem = session_keepalive.needs_login_cooldown_remaining(conn, mkt, now=now)
            if cool_rem > 0.0:
                log_event(cfg, STAGE, "debug", "submit skipped: marketplace in needs_login cooldown",
                          post_id=r["id"], campaign_id=r["campaign_id"], marketplace=mkt,
                          cooldown_remaining_s=round(cool_rem, 1))
                continue
            # Inside the window every unfinished post is tried again after SUBMIT_RETRY_MIN (1 min), or after
            # SUBMIT_LATE_RETRY_MIN once a longer window is past its first 30 minutes (HW1), whether it
            # is not public yet or the marketplace did not take it yet. The immediate same-cycle call (post_id given) skips
            # the wait. Past the window the post was expired above, so this cannot spin forever.
            if (post_id is None and intake_hold is None  # a closed campaign has its own next look (LI4), due by now
                    and tried and now - _aware(tried) < timedelta(minutes=_submit_retry_min(wmin, posted, now))):
                continue
            db.kv_set(conn, f"last:submit_try:{r['id']}", iso(now))
            if not r["verified_public"]:
                ok, pub = call_stage(cfg, "public_check", "autoclip.post", "public_check", r["post_url"])
                if not (ok and pub):
                    why = ""
                    try:
                        from . import post as _postmod

                        why = _postmod.public_check_reason(r["post_url"])
                    except Exception:  # noqa: BLE001
                        pass
                    why = f"post not public yet (logged-out check failed{': ' + why if why else ''})"
                    db.kv_set(conn, f"err:submit:{r['id']}", why)
                    log_event(cfg, STAGE, "info", "submit not ready", post_id=r["id"], campaign_id=r["campaign_id"],
                              status="not_ready", why=why)
                    continue  # not public yet: asked again a minute later, until the window closes
                conn.execute("UPDATE posts SET verified_public=1 WHERE id=?", (r["id"],))
                conn.commit()
            sub_ctx = {"campaign_id": r["campaign_id"], "account_id": r["account_id"], "post_id": r["id"],
                       "platform": r["platform"], "source": camp.source}
            had_connect_flag = db.connect_flag(conn, r["account_id"], now) is not None  # owner already told, if so
            with _capture_as("submit", sub_ctx, gate=lambda pid=r["id"]: _first_submit_capture_cfg(cfg, pid)):
                ok, sub = call_stage_sync(cfg, "submit", "autoclip.submit", "submit", r["id"], r["campaign_id"], with_conn=True)
            if not ok or sub is None:
                _note_submit_failure(conn, r["id"], STAGE_ERRORS.get("submit") or "submit stage raised")
                return [{"action": "error", "post": r["id"], "reason": "submit failed"}]
            if sub.status == "needs_login":
                if mkt in session_keepalive.MARKETPLACE_KEEPALIVE:
                    last_od = db.kv_time(conn, f"keepalive:ondemand:{mkt}")
                    if last_od is None or (now - _aware(last_od)) >= timedelta(minutes=ONDEMAND_REFRESH_MIN):
                        db.kv_set(conn, f"keepalive:ondemand:{mkt}", iso(now))
                        try:
                            pdir = connections.profile_dir_for(cfg, mkt)
                            ka_res = session_keepalive.refresh_marketplace_session(mkt, pdir, cfg=cfg)
                        except Exception:  # noqa: BLE001
                            ka_res = None
                        if ka_res is not None and ka_res.ok:
                            db.kv_set(conn, f"keepalive:last:{mkt}", iso(now))
                            session_keepalive.clear_needs_login_backoff(conn, mkt)
                            with _capture_as("submit", sub_ctx, gate=lambda pid=r["id"]: _first_submit_capture_cfg(cfg, pid)):
                                ok, sub = call_stage_sync(cfg, "submit", "autoclip.submit", "submit", r["id"], r["campaign_id"], with_conn=True)
                            if not ok or sub is None:
                                _note_submit_failure(conn, r["id"], STAGE_ERRORS.get("submit") or "submit stage raised")
                                return [{"action": "error", "post": r["id"], "reason": "submit failed"}]
                if sub.status == "needs_login":
                    backoff_min = session_keepalive.record_needs_login_backoff(conn, mkt, now=now)
                    log_event(cfg, STAGE, "warn", "marketplace needs_login backoff applied",
                              post_id=r["id"], campaign_id=r["campaign_id"], marketplace=mkt,
                              backoff_min=backoff_min)
            if sub.status in ("submitted", "unknown"):
                db.kv_set(conn, "last:submit", iso(now))
            if sub.status == "submitted":
                _sh_success(conn, f"submit:{(camp.source or '').lower()}")
                db.clear_connect_flag(conn, r["account_id"])  # the site took a clip from it: the account is connected
                session_keepalive.clear_needs_login_backoff(conn, mkt)
            sub_ref_text = str(sub.marketplace_ref or "")
            if sub.status != "submitted" and is_campaign_sound_rejection(sub_ref_text):
                q_count = quarantine_sound_blocked_campaign(conn, r["campaign_id"], sub_ref_text)
                log_event(cfg, STAGE, "info", "campaign sound-blocked: quarantined ready clips",
                          campaign_id=r["campaign_id"], post_id=r["id"], quarantined=q_count)
            not_connected = sub.status == "expired" and str(sub.marketplace_ref or "").startswith(CONNECT_REFUSED)
            if not_connected:  # a refusal of this account, not a failure of the lane: never counted for self-heal
                flag = db.connect_flag(conn, r["account_id"], now) or {}
                log_event(cfg, STAGE, "warn", "submit refused: account not connected", account_id=r["account_id"],
                          post_id=r["id"], campaign_id=r["campaign_id"], platform=flag.get("platform") or r["platform"],
                          notify_owner=not had_connect_flag)
            if sub.status in ("submitted", "unknown", "expired", "duplicate"):
                log_event(cfg, STAGE, "warn" if sub.status in ("unknown", "expired") else "info", "submit result",
                          post_id=r["id"], campaign_id=r["campaign_id"], status=sub.status, account_id=r["account_id"],
                          notify_owner=sub.status in ("unknown", "expired") and not not_connected
                          and not str(sub.marketplace_ref or "").startswith(("required sound missing", campaignstatus.PAUSED_REF)))  # told once per campaign
            else:  # failed_safe, not_ready, paused, unsupported: no row was written, so it can be retried inside the window
                if sub.status in ("failed_safe", "unsupported", "not_ready"):
                    _note_submit_failure(conn, r["id"], f"{sub.status}: {sub.marketplace_ref or ''}".strip())
                elif sub.marketplace_ref:
                    db.kv_set(conn, f"err:submit:{r['id']}", f"{sub.status}: {sub.marketplace_ref}"[:300])
                refused = bool(db.kv_get(conn, f"rulesgate:refused:{r['id']}"))  # owner already told by the submitter
                # failed_safe, not_ready and unsupported are UI breakages worth capturing, unless the text says the lane is
                # stopped on purpose ("stopped until"); blocks and logins are filtered out by selfheal.classify.
                if sub.status in ("failed_safe", "not_ready", "unsupported") and sub.marketplace_ref and not refused \
                        and "stopped until" not in sub.marketplace_ref and _first_submit_capture(conn, r["id"]):
                    _sh_capture(cfg, "submit", conn=conn, message=str(sub.marketplace_ref),
                                context={"campaign_id": r["campaign_id"], "account_id": r["account_id"],
                                         "post_id": r["id"], "platform": r["platform"], "source": camp.source})
                log_event(cfg, STAGE, "info" if sub.status == NEEDS_OWNER_JOIN else "warn", "submit not done",
                          post_id=r["id"], campaign_id=r["campaign_id"],
                          status=sub.status, why=sub.marketplace_ref)
                if sub.status in ("needs_oauth_link", "rejected_precheck") and wmin is None:
                    db.kv_set(conn, f"last:submit_try:{r['id']}", iso(_next_reconnect_try(posted, now)))
                if mkt == "vyro" and sub.status == "campaign_locked" and vyromod.is_approval_wait_notice(sub.marketplace_ref or ""):
                    vyromod.note_approval_wait(conn, r["campaign_id"], now=now)
                if post_id is None and sub.status in (
                    "needs_login",
                    "needs_oauth_link",
                    "rejected_precheck",
                    "throttled",
                    "campaign_locked",
                    "campaign_closed",
                    "compliance_failed",
                ):
                    continue
            result = {"action": "submit", "post": r["id"], "campaign": r["campaign_id"], "status": sub.status}
            if sub.status == submit_window.INTAKE_WAIT:
                result["reason"] = sub.marketplace_ref
            return [result]
        return []
    finally:
        _log_inactive_skips(cfg, "submit", inactive_skipped)


# ---- unknown posts: re-read the profile, never upload ----------------------------------------------------

def recheck_due(posted: datetime, last_check: datetime | None, now: datetime) -> bool:
    """Every 30 min while the post is under 6 h old, then every 6 h. The first look is due at once. Once the post
    passes 24 h one more look is due, so the decision to call it lost is always made on a look taken after 24 h."""
    if last_check is None:
        return True
    last_check = _aware(last_check)
    age = now - posted
    gap = timedelta(minutes=RECHECK_EARLY_MIN) if age < timedelta(hours=RECHECK_EARLY_H) else timedelta(hours=RECHECK_LATER_H)
    if now - last_check >= gap:
        return True
    return age >= timedelta(hours=UNKNOWN_LOST_AFTER_H) and last_check < posted + timedelta(hours=UNKNOWN_LOST_AFTER_H)


def recheck_call(conn: sqlite3.Connection, cfg: Config, key: str, caption: str, hashtags: list[str]) -> Any:
    """Entry point for call_stage_sync (connection first): looks the attribute up at call time."""
    from . import post as postmod

    return postmod.recheck_unknown(cfg, conn, key, caption=caption, hashtags=hashtags)


def _could_not_look(res: Any) -> bool:
    """recheck_unknown answers 'unknown' whether the profile had no such post or the read failed. A read that ran into
    a challenge page ('recheck blocked') says nothing about the post and the account is stopped (an account_event was
    written), so that look does not count towards 'lost'; the next look comes after the stop. Any other answer
    does: a read that keeps failing for 24 h must not keep the account stuck, the owner is told to check by hand."""
    return (getattr(res, "error", None) or "").lower().startswith("recheck blocked")


def _aware_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _parse_iso_dt(raw: Any) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        return _aware_utc(datetime.fromisoformat(s.replace("Z", "+00:00")))
    except ValueError:
        return None


def recover_orphaned_posting_clips(
    conn: sqlite3.Connection,
    cfg: Config | None = None,
    now: datetime | None = None,
    *,
    min_age_minutes: float = ORPHAN_POSTING_MIN_AGE_MIN,
) -> dict[str, list[str]]:
    """Deterministic recovery for clips stuck in `status='posting'` (e.g. after a SQLite lock or crash).

    Any `clips.status = 'posting'` row older than `min_age_minutes` with no `published`/`unknown`/`lost` post row
    (and no `pending` post row whose `posted_at` Share timestamp was already stamped) is recovered:
      - reset to `'ready'` (an unpaid clip to `'unpaid'`) when its `.mp4` exists on disk (and pre-Share orphaned `'pending'` post rows become `'failed_safe'`);
      - marked `'excluded'` when its `.mp4` is missing.
    """
    now = _aware_utc(now or datetime.now(timezone.utc))
    min_age = timedelta(minutes=max(0.0, float(min_age_minutes)))
    ids = [r["id"] for r in conn.execute("SELECT id FROM clips WHERE status='posting' ORDER BY id")]
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    home = cfg.home if cfg is not None else (Path(db_path).parent if db_path else None)
    recovered: dict[str, list[str]] = {"ready": [], "excluded": []}
    for cid in ids:
        try:
            lock = _post_claim_lock(home, cid) if home is not None else nullcontext()
            with lock, conn:
                conn.execute("BEGIN IMMEDIATE")
                r = conn.execute(
                    "SELECT campaign_id, path, created_at FROM clips WHERE id=? AND status='posting'", (cid,),
                ).fetchone()
                if r is None:
                    continue
                post_rows = conn.execute(
                    "SELECT id, status, posted_at, account_id, error FROM posts WHERE clip_id=?", (cid,),
                ).fetchall()
                if any(pr["status"] in _ORPHAN_POSTING_KEEP_STATUSES for pr in post_rows):
                    continue
                if any(pr["status"] == "pending" and str(pr["posted_at"] or "").strip() for pr in post_rows):
                    # A legacy pending row with a click timestamp represents a possible post as well.
                    conn.execute("UPDATE posts SET status='unknown' WHERE clip_id=? AND status='pending' AND TRIM(COALESCE(posted_at, '')) != ''", (cid,))
                    continue
                ref_time = db.kv_time(conn, f"posting_since:{cid}")
                if ref_time is None:
                    times = [dt for pr in post_rows if (dt := _parse_iso_dt(pr["posted_at"])) is not None]
                    ref_time = max(times) if times else _parse_iso_dt(r["created_at"])
                # A saved warm-up copyright verdict takes effect before another warm-up can be picked.
                verdict = next(
                    (pr for pr in post_rows if pr["status"] == "failed_safe" and "not published, " in (pr["error"] or "")),
                    None,
                ) if warmup.row_of(conn, cid) is not None else None
                if verdict is None and ref_time is not None and (now - _aware_utc(ref_time)) < min_age:
                    continue
                conn.execute(
                    "UPDATE posts SET status='failed_safe', "
                    "error=COALESCE(NULLIF(error, ''), 'orphaned pending post recovered') "
                    "WHERE clip_id=? AND status='pending' AND TRIM(COALESCE(posted_at, '')) = ''",
                    (cid,),
                )
                path_str = str(r["path"] or "").strip()
                file_ok = bool(path_str) and Path(path_str).is_file()
                waiting = unpaid.STATUS if r["campaign_id"] == unpaid.CAMPAIGN_ID else "ready"
                held = db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{cid}") is not None
                new_status = waiting if file_ok and not held else "excluded"
                conn.execute("UPDATE clips SET status=? WHERE id=? AND status='posting'", (new_status, cid))
                conn.execute("DELETE FROM kv WHERE key=?", (f"posting_since:{cid}",))
                if verdict is not None and cfg is not None:
                    warmup.after_failed(conn, cfg, verdict["account_id"], cid, verdict["id"], verdict["error"], now)
                recovered["ready" if new_status != "excluded" else "excluded"].append(cid)
                if cfg is not None:
                    log_event(cfg, STAGE, "warn", "recovered orphaned posting clip", clip_id=cid,
                              campaign_id=r["campaign_id"], path=path_str, new_status=new_status)
        except post_browser.LockBusy:
            continue  # a live uploader still owns this clip
    if cfg is not None:
        warmup.act_on_stored(conn, cfg, now)
    return recovered


def recheck_stage(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None,
                  force: bool = False) -> list[dict[str, Any]]:
    """Re-read the profile for unknown posts on the schedule in `recheck_due`. At most one profile read per call.

    Found: recheck_unknown already made the row published; the clip becomes posted and a submit is tried (the
    marketplace window is probably gone, in which case submit_stage records it as expired). Not found after 24 h:
    status 'lost'. A lost post counts toward that day's caps, no longer blocks the account and is listed in the
    digest for the owner. `force` (a one-shot `autoclip loop --once` pass) ignores the schedule and looks now. Never
    uploads, never runs while PAUSE is present or the account is blocked."""
    now = now or datetime.now(timezone.utc)
    if cfg.paused:
        return [{"action": "skip", "reason": "PAUSE file present"}]
    recover_orphaned_posting_clips(conn, cfg, now)
    rows = conn.execute("SELECT id, clip_id, account_id, platform, idempotency_key, posted_at FROM posts "
                        "WHERE status='unknown' ORDER BY id").fetchall()
    cands: list[tuple[datetime, Any]] = []
    inactive_skipped: set[str] = set()
    for r in rows:
        posted = None
        if r["posted_at"]:
            try:
                posted = _aware(datetime.fromisoformat(r["posted_at"]))
            except ValueError:
                posted = None
        if posted is None:  # an unknown row must carry a time: start its clock now
            posted = now
            conn.execute("UPDATE posts SET posted_at=? WHERE id=?", (iso(now), r["id"]))
            conn.commit()
        if _inactive_account(cfg, r["account_id"]):
            inactive_skipped.add(r["account_id"])
            continue  # inactive account: do not open its profile
        if db.blocked_until(conn, r["account_id"], cfg.block_hours, now=now):
            continue  # a challenge is open on this account: do not open its profile
        if force or recheck_due(posted, db.kv_time(conn, f"last:recheck:{r['id']}"), now):
            cands.append((posted, r))
    _log_inactive_skips(cfg, "recheck", inactive_skipped)
    if not cands:
        return []
    cands.sort(key=lambda t: (t[0], t[1]["id"]))
    posted, r = cands[0]
    clip = db.get_clip(conn, r["clip_id"]) if r["clip_id"] is not None else None
    campaign = db.get_campaign(conn, clip.campaign_id) if clip else None
    caption, tags = "", []
    if clip is not None:
        racct = cfg.account(r["account_id"])
        camp = (campaign or warmup.campaign_for(conn, clip.id, racct)
                or Campaign(id=clip.campaign_id, source="", url=""))
        camp = with_rules(conn, camp, r["platform"])  # as at the post, so the same text comes out
        caption, tags, _t = _post_text(conn, clip, camp, r["platform"], racct.niche if racct else "", disclose=False)
    db.kv_set(conn, f"last:recheck:{r['id']}", iso(now))
    ok, res = call_stage_sync(cfg, "recheck", "autoclip.loop", "recheck_call", r["idempotency_key"], caption, tags,
                              with_conn=True)
    out: dict[str, Any] = {"action": "recheck", "post": r["id"], "account": r["account_id"]}
    if not ok or res is None:
        out["status"] = "error"
        return [out]
    row = conn.execute("SELECT status, post_url FROM posts WHERE id=?", (r["id"],)).fetchone()
    if res.status == "published" and row["status"] == "unknown" and res.post_url:
        # the lane answered published without writing the row: record it (never downgrade a row it did write)
        conn.execute("UPDATE posts SET status='published', post_url=?, post_id=?, verified_public=?, short_confirmed=?, "
                     "error=? WHERE id=?", (res.post_url, res.post_id, int(bool(res.verified_public)),
                                            int(bool(res.short_confirmed)), res.error, r["id"]))
        conn.commit()
        row = conn.execute("SELECT status, post_url FROM posts WHERE id=?", (r["id"],)).fetchone()
    if row["status"] == "published":
        if r["clip_id"] is not None:
            conn.execute("UPDATE clips SET status='posted' WHERE id=?", (r["clip_id"],))
            conn.commit()
        log_event(cfg, STAGE, "info", "unknown post found on the profile", post_id=r["id"], account_id=r["account_id"],
                  post_url=row["post_url"])
        out["status"] = "published"
        if campaign and approval_policy.hand_campaign(campaign.source):
            return [out]
        try:
            out["submit"] = submit_stage(conn, cfg, now, post_id=r["id"])
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "error", "submit after recheck crashed", post_id=r["id"], error=repr(e))
        return [out]
    out["status"] = "unknown"
    if row["status"] == "unknown" and now - posted >= timedelta(hours=UNKNOWN_LOST_AFTER_H) and not _could_not_look(res):
        conn.execute("UPDATE posts SET status='lost', error=? WHERE id=?",
                     (f"share clicked, not found on the profile after {UNKNOWN_LOST_AFTER_H} h", r["id"]))
        if r["clip_id"] is not None:
            conn.execute("UPDATE clips SET status='failed' WHERE id=?", (r["clip_id"],))
        conn.commit()
        log_event(cfg, STAGE, "warn", "unknown post lost", post_id=r["id"], account_id=r["account_id"], notify_owner=True)
        out["status"] = "lost"
    return [out]


# ---- the loop ---------------------------------------------------------------------------------------------

class State:
    def __init__(self) -> None:
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="heavy")
        self.future: Future | None = None
        # research gets its own single worker so it never delays fetch or clip (docs/RESEARCH.md 6.11)
        self.research_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="research")
        self.research_future: Future | None = None
        # set when upstream has new code: no new heavy or research work, and run() exits with selfupdate.UPDATE_EXIT
        self.update_pending = False
        self.verdict_mutes_released = False
        self.stage_start_logged: dict[str, datetime] = {}  # "stage start" log throttle (per stage)
        self.keepalive_checked_at: datetime | None = None
        self.post_lane: PostLane | None = None  # set by run(): posts and hand-ins then have their own thread (PT2)


def research_job(cfg: Config) -> str:
    """Runs on the research worker with its own connection: one research pass behind call_stage (HC-10)."""
    conn = db.connect(cfg)
    try:
        every_h = float(((cfg.settings or {}).get("research") or {}).get("every_h") or cfg.scout_every_h)
        ok, res = call_stage(cfg, "research", "autoclip.research", "run", conn, cfg)
        mark_ran(conn, "research", ok, every_h, datetime.now(timezone.utc))
        _recipes_pass(conn, cfg, res)
        return str(getattr(res, "status", "ok")) if ok else "error"
    finally:
        conn.close()


def _recipes_pass(conn: sqlite3.Connection, cfg: Config, research_result: Any) -> None:
    """Viral recipes use what is left of the research run's request budget, then learn from our posted clips."""
    used = getattr(research_result, "requests", 0)
    if getattr(research_result, "status", None) in ("busy", "rate_limited", "disabled"):
        return
    from .research.params import params as research_params

    left = int(research_params(cfg)["max_requests_per_run"]) - (used if isinstance(used, int) else 0)
    call_stage(cfg, "recipes", "autoclip.recipes", "score_outcomes", conn, cfg)
    if left > 0:
        call_stage(cfg, "recipes", "autoclip.recipes", "run", conn, cfg, max_requests=left)


def _research_wanted(conn: sqlite3.Connection, cfg: Config, now: datetime) -> bool:
    rs = (cfg.settings or {}).get("research")
    if isinstance(rs, dict) and rs.get("enabled") is False:
        return False
    every_h = float((rs or {}).get("every_h") or cfg.scout_every_h) if isinstance(rs, dict) else cfg.scout_every_h
    if not due(conn, "research", every_h, now):
        return False
    scout_at = db.kv_time(conn, "last:scout")
    if scout_at is None:
        return False
    research_at = db.kv_time(conn, "last:research")
    return research_at is None or _aware(scout_at) > _aware(research_at)


def _note_pause_transition(conn: sqlite3.Connection, cfg: Config) -> None:
    """Log once per transition: "loop paused" when PAUSE is first seen, "loop resumed" when it disappears."""
    was = db.kv_get(conn, "loop:paused", "0") == "1"
    now_paused = bool(cfg.paused)
    if now_paused == was:
        return
    db.kv_set(conn, "loop:paused", "1" if now_paused else "0")
    log_event(cfg, STAGE, "info", "loop paused" if now_paused else "loop resumed")


FLEET_HEALTH_EVERY_H = 6.0  # the fleet report only informs, so it never holds up the next post
SLOW_STAGE_S = 60.0  # a tick stage that takes this long logs one "slow stage" warn event
STAGE_START_EVERY_S = 300.0  # "stage start" debug events: at most one per stage per this many seconds


@contextmanager
def _stage(conn: sqlite3.Connection, cfg: Config, st: State, name: str, now: datetime, *, blocking: bool = False,
           perf: Callable[[], float] = time.monotonic, lane: str = "", beat: bool = False) -> Iterator[None]:
    """One noted and timed stage of the tick or of the post lane (HG3). `beat` also renews the loop's heartbeat, so a
    long pass that keeps moving is not taken for a dead loop."""
    if blocking:  # may sit on a browser or the network: say which one is running (throttled per stage)
        try:
            seen = getattr(st, "stage_start_logged", None)
            if not isinstance(seen, dict):
                seen = {}
                st.stage_start_logged = seen
            last = seen.get(name)
            if last is None or abs((now - last).total_seconds()) >= STAGE_START_EVERY_S:
                seen[name] = now
                log_event(cfg, STAGE, "debug", "stage start", stage_name=name)
        except Exception:  # noqa: BLE001  (logging never stops the tick)
            pass
    selfupdate.note_progress(cfg, name, lane=lane)
    if beat:
        try:
            db.kv_set(conn, "heartbeat", iso())
        except sqlite3.Error:
            pass
    t0 = perf()
    try:
        yield
    finally:
        selfupdate.note_progress(cfg, "idle", lane=lane)
        try:
            took = perf() - t0
            if took >= SLOW_STAGE_S:
                log_event(cfg, STAGE, "warn", "slow stage", stage_name=name, seconds=round(took, 1))
        except Exception:  # noqa: BLE001
            pass


StageCM = Callable[..., Any]  # stage(name, blocking=False) -> context manager


def _recheck_step(conn: sqlite3.Connection, cfg: Config, now: datetime, stage: StageCM, out: dict[str, Any],
                  force: bool = False) -> None:
    try:
        with stage("recheck", blocking=True):
            rc = recheck_stage(conn, cfg, now, force=force)
        if rc:
            out["recheck"] = rc
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "error", "recheck stage crashed", error=repr(e), tb=traceback.format_exc(limit=6))


def _warmup_check_step(conn: sqlite3.Connection, cfg: Config, now: datetime, stage: StageCM) -> None:
    if not cfg.paused and due(conn, "warmup_check", 1.0, now):  # before the next warm-up can go out
        with stage("warmup_check"):
            ok, _ = call_stage(cfg, "warmup_check", "autoclip.warmup", "check_blocks", conn, cfg, now, unconfirmed_only=True)
        mark_ran(conn, "warmup_check", ok, 1.0, now)


def _label_step(conn: sqlite3.Connection, cfg: Config, now: datetime, stage: StageCM) -> None:
    """DL7: after the posts, one try at a paid promotion label an upload could not confirm."""
    try:
        with stage("ad_label", blocking=True):
            from . import adlabel  # lazy: adlabel imports this module

            adlabel.retry_pending(conn, cfg, now)
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "error", "ad label stage crashed", error=repr(e), tb=traceback.format_exc(limit=6))


def _post_and_submit(conn: sqlite3.Connection, cfg: Config, now: datetime | None, stage: StageCM,
                     out: dict[str, Any]) -> None:
    try:
        with stage("post", blocking=True):
            out["post"] = post_stage(conn, cfg, now)
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "error", "post stage crashed", error=repr(e), tb=traceback.format_exc(limit=6))
    try:
        with stage("submit", blocking=True):
            out["submit"] = submit_stage(conn, cfg, now)
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "error", "submit stage crashed", error=repr(e), tb=traceback.format_exc(limit=6))


POST_LANE_MAX_WAIT_S = 300.0
POST_LANE_STOP_WAIT_S = 20.0  # the supervisor gives the worker 30 s to end


class PostLane:
    """PT2: posting and handing in on their own thread and connection, every tick_seconds, so that a due post waits for
    no captions, scout, research, update check, sweep, report or rendering. Still one post at a time: only this thread
    runs post_stage while it is active, and every pacing rule stays inside post_stage."""

    def __init__(self, cfg: Config, st: State):
        self.cfg, self.st = cfg, st
        self.stopping = threading.Event()
        self.busy = threading.Lock()  # held during a pass
        self.thread = threading.Thread(target=self._work, name="post-lane", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def one_pass(self, conn: sqlite3.Connection) -> dict[str, Any]:
        cfg = self.cfg.with_current_accounts()
        now = datetime.now(timezone.utc)
        out: dict[str, Any] = {}

        def stage(name: str, blocking: bool = False) -> Any:
            return _stage(conn, cfg, self.st, name, now, blocking=blocking, lane=selfupdate.POST_LANE, beat=True)

        if not cfg.paused:
            call_stage(cfg, "pacing", "autoclip.post.pacing", "draw_today", conn, cfg, now)
        _warmup_check_step(conn, cfg, now, stage)
        _post_and_submit(conn, cfg, None, stage, out)
        _recheck_step(conn, cfg, datetime.now(timezone.utc), stage, out)
        _label_step(conn, cfg, datetime.now(timezone.utc), stage)
        return out

    def _work(self) -> None:
        conn: sqlite3.Connection | None = None
        try:
            while not self.stopping.is_set():
                t0 = time.monotonic()
                with self.busy:
                    if self.stopping.is_set():
                        break
                    try:
                        if conn is None:
                            conn = db.connect(self.cfg)
                        self.one_pass(conn)
                    except Exception as e:  # noqa: BLE001  the lane outlives any one pass
                        log_event(self.cfg, STAGE, "error", "post lane pass crashed", error=repr(e),
                                  tb=traceback.format_exc(limit=8))
                        if conn is not None:  # never carry a half-done transaction into the next pass
                            conn.close()
                            conn = None
                # a pass that had to read many clip files off a slow disk is not repeated at once
                took = time.monotonic() - t0
                self.stopping.wait(max(self.cfg.tick_seconds, min(POST_LANE_MAX_WAIT_S, 3 * took)))
        finally:
            if conn is not None:
                conn.close()

    def stop_if_idle(self, wait_s: float = 5.0) -> bool:
        """Stop the lane unless a pass is running. An upload is never cut for a code update."""
        if not self.busy.acquire(timeout=wait_s):
            return False
        try:
            self.stopping.set()
        finally:
            self.busy.release()
        return True

    def close(self) -> None:
        self.stopping.set()
        if self.thread.is_alive():
            self.thread.join(POST_LANE_STOP_WAIT_S)


def tick(conn: sqlite3.Connection, cfg: Config, st: State, wait_heavy: bool = False,
         now: datetime | None = None, check_updates: bool = True,
         perf: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """One scheduler pass. Safe to call repeatedly. `now` is for tests; the loop uses the real clock.
    `perf` measures how long each stage takes (a stage of SLOW_STAGE_S or more logs one "slow stage" warn event).
    With a post lane (st.post_lane, set by run()) the recheck, warm-up check, post and submit stages are left to it."""
    cfg = cfg.with_current_accounts()
    supplied_now = now
    now = now or datetime.now(timezone.utc)
    out: dict[str, Any] = {}

    def stage(name: str, blocking: bool = False) -> Any:
        return _stage(conn, cfg, st, name, now, blocking=blocking, perf=perf, beat=supplied_now is None)

    lane = getattr(st, "post_lane", None) is not None
    db.kv_set(conn, "heartbeat", iso(now))
    if not getattr(st, "verdict_mutes_released", False):
        st.verdict_mutes_released = True
        try:
            from . import selfheal

            selfheal.release_verdict_mutes(conn, cfg)
        except Exception:  # noqa: BLE001
            pass
    _note_pause_transition(conn, cfg)
    with stage("disk_guard"):
        disk_free = disk_guard(conn, cfg, now)  # low disk: no fetch or clip work this tick (it also sweeps)
    if check_updates and not getattr(st, "update_pending", False):  # run(once=True) passes check_updates=False
        try:
            with stage("update_check"):
                pending = selfupdate.check_for_update(conn, cfg, now)  # at most every update_check_min
            if pending:
                st.update_pending = True
                out["update"] = "pending"
        except Exception as e:  # noqa: BLE001  (an update check never stops the tick)
            log_event(cfg, STAGE, "warn", "update check crashed", error=repr(e))

    if due(conn, "scout", cfg.scout_every_h, now):
        with stage("scout", blocking=True):
            ok, res = call_stage(cfg, "scout", "autoclip.scout", "run", conn, cfg)
        mark_ran(conn, "scout", ok, cfg.scout_every_h, now)
        out["scout"] = len(res or []) if ok else "error"

    try:
        with stage("research_scheduling"):
            rf = getattr(st, "research_future", None)
            if rf is not None and rf.done():
                try:
                    out["research"] = rf.result()
                except Exception as e:  # noqa: BLE001
                    log_event(cfg, STAGE, "error", "research job crashed", error=repr(e))
                st.research_future = None
            if (st.research_future is None and not getattr(st, "update_pending", False)
                    and hasattr(st, "research_pool") and _research_wanted(conn, cfg, now)):
                st.research_future = st.research_pool.submit(research_job, cfg)
                out["research"] = "started"
    except Exception as e:  # noqa: BLE001  (research never stops the tick)
        log_event(cfg, STAGE, "error", "research scheduling crashed", error=repr(e))

    if st.future is not None and st.future.done():
        try:
            out["heavy_done"] = st.future.result()
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "error", "heavy job crashed", error=repr(e))
        st.future = None
    if st.future is None and cfg.active_accounts() and disk_free and not getattr(st, "update_pending", False):
        if not cfg.paused:  # read the rule pages of new campaigns before the picker looks at them (no network under PAUSE)
            with stage("rule_links", blocking=True):
                refresh_rule_links(conn, cfg, now)
            with stage("campaign_logos", blocking=True):
                refresh_campaign_logos(conn, cfg, now)
            if not _marketplace_blocked(conn, cfg, now):  # member pages need the marketplace session
                with stage("member_rules", blocking=True):
                    refresh_member_rules(conn, cfg, now)
        st.future = st.pool.submit(heavy_job, cfg)
    if wait_heavy and st.future is not None:
        try:
            out["heavy"] = st.future.result()
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "error", "heavy job crashed", error=repr(e))
        st.future = None

    if not lane:
        _recheck_step(conn, cfg, now, stage, out, force=wait_heavy)
    if not cfg.paused:
        try:
            last_ka = getattr(st, "keepalive_checked_at", None)
            if last_ka is None or abs((now - _aware(last_ka)).total_seconds()) >= KEEPALIVE_CHECK_EVERY_S:
                st.keepalive_checked_at = now
                with stage("keepalive"):
                    ka = session_keepalive.maybe_keepalive_marketplaces(conn, cfg, now=now)
                ran_ka = {m: res.status for m, res in (ka or {}).items() if res.status != "skipped"}
                if ran_ka:
                    out["keepalive"] = ran_ka
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "warn", "keepalive stage crashed", error=repr(e))
    if not lane:
        _warmup_check_step(conn, cfg, now, stage)
    if not cfg.paused:  # stored clips get their texts checked before they are offered (CQ1, CQ7), a few per pass
        try:
            with stage("captions", blocking=True):
                checked = captioncheck.check_stored(conn, cfg)
            if checked:
                out["captions"] = checked
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "warn", "caption stage crashed", error=repr(e))
    if not lane:
        _post_and_submit(conn, cfg, supplied_now, stage, out)

    if disk_free:  # after posting and hand-in: a sweep of a busy disk takes minutes (LT1)
        with stage("janitor"):
            run_janitor(conn, cfg, now)  # at most every janitor_every_min

    if due(conn, "track", cfg.track_every_h, now):
        with stage("track", blocking=True):
            ok, _ = call_stage(cfg, "track", "autoclip.track", "run", conn, cfg)
            if ok:  # learn from the fresh results (autoclip.learn never raises and never touches pacing or gates)
                call_stage(cfg, "learn", "autoclip.learn", "update", conn, cfg)
                call_stage(cfg, "profit", "autoclip.profit", "update", conn, cfg)  # which campaign is worth the next clip
            call_stage(cfg, "warmup_check", "autoclip.warmup", "check_blocks", conn, cfg, now)
        mark_ran(conn, "track", ok, cfg.track_every_h, now)
        out["track"] = "ok" if ok else "error"

    if not cfg.paused and due(conn, "quality", 1.0, now):  # retention of our posts, from our own Studio (PQ1)
        with stage("quality", blocking=True):
            ok, res = call_stage(cfg, "quality", "autoclip.postquality", "run", conn, cfg, now)
        mark_ran(conn, "quality", ok, 1.0, now)
        if ok and isinstance(res, dict) and (res.get("read") or res.get("failed")):
            out["quality"] = res

    if not cfg.paused and due(conn, "appeal", 1.0, now):
        try:
            from . import appeal

            with stage("appeal"):
                ap_res = appeal.run_stage(conn, cfg, now=now)
            mark_ran(conn, "appeal", True, 1.0, now)
            if ap_res.get("discovered") or ap_res.get("sent") or ap_res.get("notified"):
                out["appeal"] = ap_res
        except Exception as e:  # noqa: BLE001
            mark_ran(conn, "appeal", False, 1.0, now)
            log_event(cfg, STAGE, "warn", "appeal stage crashed", error=repr(e))

    local = now.astimezone()
    today = local.date().isoformat()
    if local.hour >= cfg.digest_hour and db.kv_get(conn, "last:digest_date") != today:
        with stage("digest"):
            ok, text = call_stage(cfg, "digest", "autoclip.digest", "build", conn, cfg)
            if ok and text:
                (cfg.logs_dir / f"digest-{today}.txt").write_text(text + "\n", encoding="utf-8")
                db.kv_set(conn, "last:digest_date", today)
                out["digest"] = f"digest-{today}.txt"
                call_stage(cfg, "digest_notify", "autoclip.digest", "notify_owner_items", conn, cfg, now)

    try:
        from . import rsi_loop

        if rsi_loop.should_run_rsi(conn, now):
            with stage("rsi"):
                rsi_res = rsi_loop.run_rsi_step(conn, cfg, now=now)
            out["rsi"] = {
                "pairs": rsi_res.get("pairs_evaluated", 0),
                "kept": rsi_res.get("kept", 0),
                "discarded": rsi_res.get("discarded", 0),
                "tickets": rsi_res.get("tickets_emitted", 0),
            }
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "warn", "rsi stage crashed", error=repr(e))

    if due(conn, "fleet_health", FLEET_HEALTH_EVERY_H, now):  # a report, minutes long with many stored clips (LT1)
        try:
            from . import fleet

            with stage("fleet_health"):
                fh = fleet.write_fleet_health(conn, cfg, now=now)
            mark_ran(conn, "fleet_health", True, FLEET_HEALTH_EVERY_H, now)
            out["fleet_ok"] = bool(fh.get("ok", True))
        except Exception as e:  # noqa: BLE001
            mark_ran(conn, "fleet_health", False, FLEET_HEALTH_EVERY_H, now)
            log_event(cfg, STAGE, "warn", "fleet health stage crashed", error=repr(e))
    return out


def run(cfg: Config, once: bool = False, max_ticks: int | None = None,
        sleep: Callable[[float], None] = time.sleep) -> int:
    """Run the loop until interrupted. `once=True` does a single pass and waits for the heavy job."""
    cfg.ensure_dirs()
    lock = LoopLock(cfg.home / "loop.lock")
    if not lock.acquire():
        print("autoclip loop is already running (loop.lock held). Exiting.")
        log_event(cfg, STAGE, "warn", "second loop instance refused")
        return 1
    conn = db.connect(cfg)
    st = State()
    try:
        q_res = compliance.quarantine_noncompliant_ready_clips(conn, cfg, apply=True)
        if q_res.get("quarantined"):
            log_event(cfg, STAGE, "warn", "quarantined non-compliant ready clips on startup", count=q_res["quarantined"])
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "warn", "startup ready-clip audit failed", error=repr(e))
    try:
        rec_res = recover_orphaned_posting_clips(conn, cfg)
        if rec_res["ready"] or rec_res["excluded"]:
            log_event(cfg, STAGE, "warn", "recovered orphaned posting clips on startup",
                      ready=len(rec_res["ready"]), excluded=len(rec_res["excluded"]))
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "warn", "startup orphaned posting-clip recovery failed", error=repr(e))
    log_event(cfg, STAGE, "info", "loop started", accounts=[a.id for a in cfg.accounts], paused=cfg.paused)
    owned_pid: int | None = None
    if not once:
        try:
            from . import appbridge

            owned_pid = appbridge.record_loop_code_version(cfg)
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "warn", "could not record loop code version", error=repr(e))
        try:  # the code this worker runs: lets a pull by something else (the remote desk) still trigger a restart
            selfupdate.record_start_heads(conn, cfg)
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "warn", "could not record start heads", error=repr(e))
    n = 0
    exit_code = 0
    prev_in_loop = os.environ.get("AUTOCLIP_IN_LOOP")
    os.environ["AUTOCLIP_IN_LOOP"] = "1"  # the self-heal fixer refuses to run inside the loop process
    try:
        if not once and max_ticks is None:  # the bot itself; a bounded run does everything in turn
            st.post_lane = PostLane(cfg, st)
            st.post_lane.start()
        while True:
            try:
                res = tick(conn, cfg, st, wait_heavy=once, check_updates=not once)
                if once:
                    print(res)
            except Exception as e:  # noqa: BLE001
                log_event(cfg, STAGE, "error", "tick crashed", error=repr(e), tb=traceback.format_exc(limit=8))
            n += 1
            if (st.update_pending and st.future is None and st.research_future is None
                    and (st.post_lane is None or st.post_lane.stop_if_idle())):
                log_event(cfg, STAGE, "info", "no job running, leaving the loop for a code update")
                exit_code = selfupdate.UPDATE_EXIT
                break
            if once or (max_ticks is not None and n >= max_ticks):
                break
            sleep(cfg.tick_seconds)
    except KeyboardInterrupt:
        log_event(cfg, STAGE, "info", "loop interrupted")
    finally:
        if st.post_lane is not None:
            st.post_lane.close()
        if prev_in_loop is None:
            os.environ.pop("AUTOCLIP_IN_LOOP", None)
        else:
            os.environ["AUTOCLIP_IN_LOOP"] = prev_in_loop
        st.pool.shutdown(wait=False, cancel_futures=True)
        st.research_pool.shutdown(wait=False, cancel_futures=True)
        conn.close()
        if owned_pid is not None:
            try:
                from . import appbridge

                appbridge.clear_loop_pid_if_owner(cfg, owned_pid)
            except Exception:  # noqa: BLE001
                pass
        lock.release()
    return exit_code
