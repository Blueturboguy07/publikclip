"""Posting caps and spacing, per SPEC section 4 with platform-aware warmup ramps.

  * Instagram (and default non-YouTube, including TikTok): days 0 to 2 after account creation: no posts;
    Instagram then ramps 1/day for the first 4 posting days and 2/day steady state;
    TikTok and other non-YouTube platforms: new account days 3 to 7: at most 2 per day (1 to 2/day), days 8+: 2 to 3 per day
  * YouTube: days 0 to 2: 1 per day; days 3 to 6: 1 to 2 per day (cap 2);
    days 7+: 2 to 3 per day (cap 3), hard max 5 (only with min_daily_cap 5)
  * at least 3 h between posts on one account
  * at least 15 min between any two posts machine-wide (cfg.min_gap_between_posts_min)
  * random human spacing: a jitter is drawn ONCE per account per slot (the binding spacing floor, and the day's
    window start) and stored in kv, so the real post time is floor + jitter whatever the polling cadence (a 30 s
    loop tick must not turn the slot back into the exact floor); repeated calls for the same state return the same slot
  * daily volume and slot times vary inside the cap: plan_allows() draws, once per account per day (kv), how many
    posts that day (days 3 to 7: 1 or 2, days 8 on: 2 or 3, never above the cap) and spreads that many slot times
    at random across the active window with at least the 3 h spacing between them. next_slot() stays the hard
    permission floor (caps, spacing, blocks); the loop posts only when next_slot AND the day's plan both allow it
  * after a challenge, action block, CAPTCHA or login page (account_events): stop 48 h (cfg.block_hours), then
    half volume for HALF_VOLUME_DAYS days
  * an account with a `schedule_start` follows autoclip.post.schedule instead of the day limits above (PS1 to PS4 in
    docs/INVARIANTS.md): its limit counts posts per calendar day, and half volume means 1 a day on every platform.
    caps.min_daily_cap does not apply to it. Spacing, active hours, stops and the overrides below apply to it unchanged
  * caps.min_daily_cap (owner decision) lifts the ramp's cap and the day's plan to that many posts; caps.daily_cap, the
    hard max, the spacing, stops and half volume still apply on top, and on Instagram (which has no half volume) it is
    ignored for the week after a challenge, captcha or action block
  * the other per account overrides can only tighten: caps.daily_cap lowers the cap, caps.min_gap_minutes raises the gap
    above 180, warmup_until delays the first post, active_hours is the posting window in the pacing zone (settings.timezone, default UTC)

next_slot() returns the earliest permitted datetime at or after `now`, or None when the account cannot post
(inactive, no created_at). It does not look at the PAUSE file; post() does that.
next_slot() returns tz-aware UTC and None when the earliest slot is not today (core-lane contract).
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any

from autoclip.post import schedule
from autoclip.db import HALF_VOLUME_DAYS  # (prior) how long half volume lasts after a stop ends; one value, in db

try:
    from autoclip.config import BLOCKING_EVENTS
except Exception:  # pragma: no cover
    BLOCKING_EVENTS = ("challenge", "captcha", "login_required", "action_block")

NO_POST_DAYS = 3  # days 0..2 inclusive (Instagram and default non-YouTube)
WARMUP_END_DAY = 7  # days 3..7: 1 to 2 per day (default non-YouTube)
YT_NO_POST_DAYS = 0  # YouTube allows posting starting on day 0
YT_SINGLE_POST_END_DAY = 2  # YouTube days 0..2: 1 post/day
YT_WARMUP_END_DAY = 6  # YouTube days 3..6: 1 to 2 per day (days 7+: 2 to 3 per day)
HARD_MAX_PER_DAY = 5  # owner 2026-12-30: 3 to 5 a day; an account reaches 5 only with min_daily_cap 5
IG_SINGLE_POST_DAYS = 4
IG_STEADY_PER_DAY = 2
MIN_GAP_ACCOUNT_MIN = 180.0
MAX_JITTER = timedelta(seconds=1200)  # upper end of the spacing jitter
COUNTED_STATUSES = ("published", "unknown", "lost")  # failed_safe never reached Share; lost may have (counts that day)
_UNSET: Any = object()


# ---------------------------------------------------------------------------------------------------
# time helpers: everything is computed in local naive datetimes, results converted back to the caller's style
# ---------------------------------------------------------------------------------------------------


def zone(cfg: Any) -> tzinfo | None:
    """The pacing time zone: day buckets, account age and active hours are all read in it.

    settings.timezone in accounts.yaml: "UTC" (default, deterministic on every machine), "local" (the machine's
    zone, what you normally want on the operating PC), or an IANA name such as "America/Los_Angeles".
    Returns None for the machine zone (datetime.astimezone(None) means local).
    """
    name = str(((getattr(cfg, "settings", None) or {}).get("timezone")) or "utc").strip()
    if name.lower() in ("utc", "z", "gmt"):
        return timezone.utc
    if name.lower() == "local":
        return None
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # unknown name or no tzdata on Windows
        return timezone.utc


def now_naive(cfg: Any) -> datetime:
    """Current time as a naive datetime in the pacing zone (the same style block_state returns)."""
    return datetime.now(timezone.utc).astimezone(zone(cfg)).replace(tzinfo=None)


def _to_local_naive(dt: datetime, tz: tzinfo | None) -> datetime:
    if dt.tzinfo is None:
        return dt  # naive input is taken as already in the pacing zone
    return dt.astimezone(tz).replace(tzinfo=None)


def _from_naive(dt: datetime, tz: tzinfo | None) -> datetime:
    """Naive pacing-zone datetime to aware."""
    return dt.astimezone() if tz is None else dt.replace(tzinfo=tz)


def _parse_ts(v: Any, tz: tzinfo | None) -> datetime | None:
    """DB timestamps are ISO 8601 (UTC, per config.iso). Returns local naive, or None."""
    if v in (None, ""):
        return None
    try:
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(float(v), tz=timezone.utc).astimezone(tz).replace(tzinfo=None)
        s = str(v).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz).replace(tzinfo=None)


def _window(active_hours: str, d: date) -> tuple[datetime, datetime]:
    """Posting window that STARTS on local date d. Overnight windows end the next day. Bad strings: 09:00-23:00."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", str(active_hours or ""))
    sh, sm, eh, em = (9, 0, 23, 0) if not m else (int(m[1]) % 24, int(m[2]), int(m[3]) % 24, int(m[4]))
    start = datetime(d.year, d.month, d.day, sh, sm)
    end = datetime(d.year, d.month, d.day, eh, em)
    if end <= start:
        end += timedelta(days=1)
    return start, end


# ---------------------------------------------------------------------------------------------------
# block and half volume state from account_events
# ---------------------------------------------------------------------------------------------------


def schedule_start(account: Any) -> date | None:
    """Day 1 of the account's posting schedule, or None when it has none (then the platform ramps apply)."""
    start = getattr(account, "schedule_start", None)
    return start.date() if isinstance(start, datetime) else start


def _targets(account: Any, d: date) -> dict[str, int]:
    return schedule.day_targets(schedule_start(account), d, getattr(account, "paid_per_day", 2))


def _ig_ramp(account: Any) -> bool:
    """Instagram's own ramp (and its exemption from half volume) applies: only without a schedule."""
    return _is_instagram(account) and schedule_start(account) is None


def _day_windows(account: Any, d: date) -> list[tuple[datetime, datetime]]:
    """The posting windows counted toward day d. Without a schedule: the window that starts on d. With one, limits
    are per calendar day (PS2), so an overnight window is split at midnight."""
    if schedule_start(account) is None:
        return [_window(account.active_hours, d)]
    lo = datetime(d.year, d.month, d.day)
    hi = lo + timedelta(days=1)
    parts = [(max(ws, lo), min(we, hi)) for ws, we in (_window(account.active_hours, x) for x in (d - timedelta(days=1), d))]
    return [(ws, we) for ws, we in parts if ws < we]


def _is_instagram(account: Any) -> bool:
    return str(getattr(account, "platform", "") or "").strip().lower() == "instagram"


TIKTOK_NEW_ACCOUNT_CAP = 2  # at most 2 posts/day for a new TikTok account (days 3 to 7; days 0 to 2 stay at 0)


def _is_youtube(account: Any) -> bool:
    return str(getattr(account, "platform", "") or "").strip().lower() == "youtube"


def _is_tiktok(account: Any) -> bool:
    return str(getattr(account, "platform", "") or "").strip().lower() == "tiktok"


def _no_post_days(account: Any) -> int:
    return YT_NO_POST_DAYS if _is_youtube(account) else NO_POST_DAYS


def _warmup_end_day(account: Any) -> int:
    return YT_WARMUP_END_DAY if _is_youtube(account) else WARMUP_END_DAY


def _min_daily_cap(account: Any) -> int:
    """caps.min_daily_cap of an account, 0 when not set or not a number."""
    try:
        return max(0, int((getattr(account, "caps", None) or {}).get("min_daily_cap") or 0))
    except (TypeError, ValueError):
        return 0


def block_state(conn: sqlite3.Connection, cfg: Any, account_id: str) -> tuple[datetime | None, datetime | None]:
    """Return (blocked_until, half_volume_until), both local naive in the pacing zone, or None.

    The reading of account_events lives in db.block_windows (the loop's gate uses the same one): events oldest
    first, a blocking event stops the account for cfg.block_hours (default 48), a later blocking event re-blocks,
    a later 'resumed' ends the stop and starts half volume, which runs HALF_VOLUME_DAYS days.
    """
    from autoclip import db

    hours = float(getattr(cfg, "block_hours", 48.0) or 48.0)
    stop_end, half_end = db.block_windows(conn, account_id, hours)
    account = cfg.account(account_id) if hasattr(cfg, "account") else None
    if _ig_ramp(account):
        half_end = None
    tz = zone(cfg)

    def local(dt: datetime | None) -> datetime | None:
        return None if dt is None else dt.astimezone(tz).replace(tzinfo=None)

    return local(stop_end), local(half_end)


# ---------------------------------------------------------------------------------------------------
# caps
# ---------------------------------------------------------------------------------------------------


def _age_days(created: date | datetime, d: date) -> int:
    created_date = created.date() if isinstance(created, datetime) else created
    return (d - created_date).days


def _parse_utc(v: Any) -> datetime | None:
    if v in (None, ""):
        return None
    try:
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(float(v), tz=timezone.utc)
        dt = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _resumed_times(conn: sqlite3.Connection, account_id: str, tz: tzinfo | None, cfg: Any = None) -> list[datetime]:
    hours = float(getattr(cfg, "block_hours", 48.0) or 48.0)
    span = timedelta(hours=hours)
    rows = conn.execute(
        "SELECT ts, kind FROM account_events WHERE account_id=? ORDER BY rowid ASC",
        (account_id,),
    ).fetchall()
    events: list[tuple[datetime, int, str]] = []
    for idx, r in enumerate(rows):
        raw_ts = r["ts"] if isinstance(r, dict) else r[0]
        kind = str((r["kind"] if isinstance(r, dict) else r[1]) or "")
        if (t_utc := _parse_utc(raw_ts)) is not None:
            events.append((t_utc, idx, kind))
    events.sort(key=lambda e: (e[0], e[1]))
    out_utc: list[datetime] = []
    next_resume: datetime | None = None
    for t_utc, _idx, kind in reversed(events):
        if kind == "resumed":
            out_utc.append(t_utc)
            next_resume = t_utc
        elif kind in BLOCKING_EVENTS:
            end_utc = t_utc + span
            if next_resume is None or end_utc <= next_resume:
                out_utc.append(end_utc)
    return [t.astimezone(tz).replace(tzinfo=None) for t in reversed(out_utc)]


def _ig_posting_days(
    conn: sqlite3.Connection,
    account: Any,
    d: date,
    tz: tzinfo | None,
    post_times: list[datetime] | None = None,
    resumed_times: list[datetime] | None = None,
    cfg: Any = None,
) -> int:
    created = account.created_at
    if created is None:
        return 0
    created_date = created.date() if isinstance(created, datetime) else created
    end_of_d = max(
        datetime(d.year, d.month, d.day) + timedelta(days=1),
        _window(getattr(account, "active_hours", ""), d)[1],
    )
    rtimes = _resumed_times(conn, account.id, tz, cfg) if resumed_times is None else resumed_times
    created_start = datetime.combine(created_date, datetime.min.time())
    start = max([created_start, *(t for t in rtimes if t < end_of_d)])
    times = _post_times(conn, account.id, tz) if post_times is None else post_times
    return len({t.date() for t in times if t >= start and t.date() < d})


def daily_cap(
    account: Any,
    d: date,
    conn: sqlite3.Connection | None = None,
    cfg: Any = None,
    *,
    half: bool = False,
    tz: tzinfo | None = _UNSET,
    posting_days: int | None = None,
) -> int:
    """Number of posts allowed on local date d. Stable per (account, date)."""
    start = schedule_start(account)
    created: date | None = account.created_at
    if start is None:
        if created is None:
            return 0
        age = _age_days(created, d)
        if age < _no_post_days(account):
            return 0
    warm = getattr(account, "warmup_until", None)
    if warm is not None and d < (warm.date() if isinstance(warm, datetime) else warm):
        return 0
    ig = _ig_ramp(account)
    if start is not None:
        base = sum(_targets(account, d).values())  # PS2: the total holds whatever kinds were posted
    elif ig:
        if posting_days is None:
            tz_val = zone(cfg) if tz is _UNSET else tz
            posting_days = _ig_posting_days(conn, account, d, tz_val, cfg=cfg) if conn is not None else 0
        base = 1 if posting_days < IG_SINGLE_POST_DAYS else IG_STEADY_PER_DAY
        floor = _min_daily_cap(account)
        if floor > base and conn is not None:
            from autoclip import db

            careful = db.hard_half_until(conn, account.id, float(getattr(cfg, "block_hours", 48.0) or 48.0))
            if careful is None or d > careful.astimezone(zone(cfg) if tz is _UNSET else tz).date():
                base = floor
    elif _is_youtube(account):
        if age <= YT_SINGLE_POST_END_DAY:
            base = 1
        elif age <= YT_WARMUP_END_DAY:
            base = 2
        else:
            base = 3
        base = max(base, _min_daily_cap(account))
    elif _is_tiktok(account):
        base = max(TIKTOK_NEW_ACCOUNT_CAP if age <= WARMUP_END_DAY else 3, _min_daily_cap(account))
    else:
        # The SPEC ranges (1 to 2, 2 to 3) are upper bounds; human variety comes from the jittered spacing and window
        # start, not from a random cap (a random cap could refuse a second post that the band allows).
        base = 2 if age <= WARMUP_END_DAY else 3
    cap = min(base, HARD_MAX_PER_DAY)
    override = (getattr(account, "caps", None) or {}).get("daily_cap")
    if override not in (None, ""):
        try:
            cap = min(cap, max(0, int(override)))
        except (TypeError, ValueError):
            pass
    if not ig and half and cap > 0:
        cap = max(1, cap // 2)
    return cap


def account_gap_minutes(account: Any) -> float:
    gap = MIN_GAP_ACCOUNT_MIN
    override = (getattr(account, "caps", None) or {}).get("min_gap_minutes")
    if override not in (None, ""):
        try:
            gap = max(gap, float(override))
        except (TypeError, ValueError):
            pass
    return gap


# ---------------------------------------------------------------------------------------------------
# post history
# ---------------------------------------------------------------------------------------------------


def _post_times(conn: sqlite3.Connection, account_id: str | None, tz: tzinfo | None) -> list[datetime]:
    q = "SELECT posted_at FROM posts WHERE status IN (%s) AND posted_at IS NOT NULL" % ",".join("?" * len(COUNTED_STATUSES))
    args: list[Any] = list(COUNTED_STATUSES)
    if account_id is not None:
        q += " AND account_id=?"
        args.append(account_id)
    out = []
    for r in conn.execute(q, args).fetchall():
        t = _parse_ts(r["posted_at"], tz)
        if t is not None:
            out.append(t)
    return sorted(out)


def day_kinds(conn: sqlite3.Connection, account_id: str, d: date, tz: tzinfo | None) -> list[str]:
    """Kinds ("warmup" or "paid") of the posts the account made on calendar day d, oldest first."""
    q = ("SELECT p.posted_at, EXISTS(SELECT 1 FROM warmups w WHERE w.clip_id=p.clip_id) is_warmup FROM posts p "
         "WHERE p.account_id=? AND p.posted_at IS NOT NULL AND p.status IN (%s)" % ",".join("?" * len(COUNTED_STATUSES)))
    rows = [(_parse_ts(r["posted_at"], tz), r["is_warmup"]) for r in conn.execute(q, (account_id, *COUNTED_STATUSES))]
    done = sorted((t, bool(w)) for t, w in rows if t is not None and t.date() == d)
    return [schedule.WARMUP if w else schedule.PAID for _t, w in done]


def _scheduled_day_limit(conn: sqlite3.Connection, cfg: Any, account: Any, d: date) -> int:
    """daily_cap of day d for an account with a schedule, with the half volume explain_next_slot applies."""
    half_until = block_state(conn, cfg, account.id)[1]
    half = half_until is not None and _day_windows(account, d)[0][0] < half_until
    return daily_cap(account, d, conn, cfg, half=half)


def schedule_state(conn: sqlite3.Connection, cfg: Any, account: Any, now: datetime) -> dict[str, Any] | None:
    """Where a scheduled account stands on the day of `now`: {phase, targets, done, next_kind, open}. `open` lists the
    kinds with room left, warm-up first; it is empty once the day's limit is reached. None without a schedule."""
    start = schedule_start(account)
    if start is None:
        return None
    tz = zone(cfg)
    d = _to_local_naive(now, tz).date()
    done = day_kinds(conn, account.id, d, tz)
    targets = _targets(account, d)
    full = len(done) >= _scheduled_day_limit(conn, cfg, account, d)  # the targets, or less (half volume, caps)
    room = [] if full else [k for k in targets if done.count(k) < targets[k]]
    return {"phase": schedule.phase(start, d), "targets": targets, "done": done, "open": room,
            "next_kind": schedule.next_kind(start, d, done, getattr(account, "paid_per_day", 2)) if room else None}


def schedule_note(conn: sqlite3.Connection, cfg: Any, account: Any, now: datetime) -> str:
    """Why a scheduled account has no slot at `now`, for the post plan and the status output."""
    st = schedule_state(conn, cfg, account, now)
    if st is None:
        return ""
    if st["phase"] == "none":
        return f"schedule starts {schedule_start(account)}"
    made = ", ".join(f"{st['done'].count(k)} of {st['targets'][k]} {k}" for k in (schedule.WARMUP, schedule.PAID))
    tz = zone(cfg)
    t0 = _to_local_naive(now, tz)
    slot, why = explain_next_slot(conn, cfg, account.id, now)
    if slot is None:
        return f"{made} posted today; {why}"
    slot = _to_local_naive(slot, tz)
    if slot <= t0:  # allowed by the rules, so the day's own plan is what holds it
        plan = day_plan(conn, cfg, account, t0.date(), t0, _done_on(conn, account, t0.date(), tz)) or []
        slot = plan[len(st["done"])] if len(plan) > len(st["done"]) else None
        why = "the day's plan"
        if slot is None:
            return f"{made} posted today; no more planned today"
    return f"{made} posted today; next slot {slot:%Y-%m-%d %H:%M} ({why})"


# ---------------------------------------------------------------------------------------------------
# main entry points
# ---------------------------------------------------------------------------------------------------


def _decided(conn: sqlite3.Connection, key: str, lo: float, hi: float) -> float:
    """A random number in [lo, hi] drawn the first time `key` is asked and stored in kv, so every later call (the
    loop polls every 30 s) sees the same value. Falls back to a seeded draw if the database refuses the write."""
    from autoclip import db

    raw = db.kv_get(conn, key)
    try:
        if raw is not None:
            return min(max(float(raw), lo), hi)
    except ValueError:
        pass
    val = random.SystemRandom().uniform(lo, hi)
    try:
        db.kv_set(conn, key, f"{val:.1f}")
    except sqlite3.Error:  # pragma: no cover
        val = random.Random(key).uniform(lo, hi)
    return val


PLAN_END_MARGIN = timedelta(minutes=60)  # the last planned slot sits this far before the window closes: spacing jitter and
# the day-start offset can push the real post back
PLAN_LATE_START = timedelta(minutes=60)  # a plan first drawn this long after the window opened is a late start


MAX_EXTRA_GAP = timedelta(hours=4)  # a planned gap is the 3 h spacing plus up to this much, so no 10 h holes in a day


def _spread(r: int, start: datetime, end: datetime, gap: timedelta, rng: random.Random,
            anchored: bool = False) -> list[datetime]:
    """r times in [start, end], at least `gap` apart and at most gap + MAX_EXTRA_GAP apart. The first one is
    uniform over everything that still leaves room for the rest (so the day's first post lands anywhere in the
    window), or, when `anchored`, within MAX_EXTRA_GAP of `start` (a post just before it fixes the day's rhythm).
    Fewer than r when the window is too short to hold them."""
    r = max(0, r)
    while r > 1 and (end - start) < (r - 1) * gap:
        r -= 1
    out: list[datetime] = []
    for i in range(r):
        room = end - (r - 1 - i) * gap  # the latest this slot can be and still leave space for the rest
        if i == 0 and not anchored:
            lo, hi = start, max(start, room)
        else:
            lo = start if i == 0 else out[-1] + gap
            hi = max(lo, min(room, lo + MAX_EXTRA_GAP))
        out.append(lo + timedelta(seconds=rng.uniform(0, (hi - lo).total_seconds())))
    return out


def _done_on(conn: sqlite3.Connection, account: Any, d: date, tz: tzinfo | None) -> list[datetime]:
    """Post times already used up from the plan of day d."""
    times = _post_times(conn, account.id, tz)
    if schedule_start(account) is not None:
        return [t for t in times if t.date() == d]
    ws, we = _window(account.active_hours, d)
    return [t for t in times if ws <= t <= we]


def day_plan(conn: sqlite3.Connection, cfg: Any, account: Any, d: date, now_local: datetime,
             done_today: list[datetime]) -> list[datetime] | None:
    """The slot times (local naive) for the posting window that starts on date d, one per post of that day (the
    first len(done_today) entries are the posts already made). Drawn the first time it is asked and stored in kv,
    so polling never changes it, except that a plan shorter than min_daily_cap may gain slots while they still fit; no
    slot ever moves later (PT1). None when the account may not post that day (no cap).

    Volume: days 3 to 7 one or two posts, day 8 on two or three, at most the day's cap (daily_cap, which already
    carries caps.daily_cap, half volume and the hard max). Times: spread at random over the window with the account
    spacing between them. A plan first drawn well after the window opened (the loop was started late) makes the
    first remaining post due at once, the rest are spread over what is left of the window."""
    from autoclip import db

    start = schedule_start(account)
    key = f"pacing:plan:{account.id}:{d.isoformat()}"
    if start is not None:
        key += ":schedule"  # a plan drawn earlier the same day under the old limits must not cap the first day
    raw = db.kv_get(conn, key)
    wanted = _min_daily_cap(account) if start is None else 0  # the schedule's own targets take over
    stored: list[datetime] | None = None
    if raw:
        try:
            stored = [datetime.fromisoformat(x) for x in json.loads(raw)["slots"]]
        except (ValueError, KeyError, TypeError):
            pass
    if stored is not None and len(stored) >= wanted:
        return stored
    windows = _day_windows(account, d)
    ws, we = windows[0][0], windows[-1][1]
    _blocked, half_until = block_state(conn, cfg, account.id)
    ig = _ig_ramp(account)
    half = not ig and half_until is not None and ws < half_until
    cap = daily_cap(account, d, conn, cfg, half=half)
    if stored is not None and (len(stored) >= cap or max(now_local, ws) + PLAN_END_MARGIN >= we):
        return stored  # a plan drawn before min_daily_cap was set is drawn again only when it can still grow today
    if cap <= 0:
        return None
    rng = random.SystemRandom()
    k = len(done_today)
    if ig or (start is not None and schedule.phase(start, d) != "paid"):
        n = max(k, cap)  # the exact number of the ramp or of the schedule's warm-up days
    elif start is not None:
        n = max(k, rng.randint(1, cap))
    else:
        lo = min(cap, 1 if _age_days(account.created_at, d) <= _warmup_end_day(account) else 2)
        lo = min(cap, max(lo, wanted))
        n = max(k, rng.randint(lo, cap))
    gap = timedelta(minutes=account_gap_minutes(account))
    end = we - PLAN_END_MARGIN
    base = ws if not done_today else max(ws, done_today[-1] + gap)
    late = k == 0 and now_local > ws + PLAN_LATE_START
    if late:
        base = max(base, now_local)
    if late:
        rest = [base] + _spread(n - k - 1, base + gap, end, gap, rng, anchored=True)
    else:
        rest = _spread(n - k, max(base, now_local) if k else base, end, gap, rng, anchored=bool(k))
    slots = list(done_today) + [s for s in rest if s <= we]  # a slot after the hours end could never be posted (DC5)
    if stored is not None:
        if len(slots) <= len(stored):
            return stored  # nothing gained: a new draw would only push the next slot past `now` again (PT1)
        slots = slots[:k] + [min(s, stored[i]) if i < len(stored) else s for i, s in enumerate(slots[k:], k)]
    try:
        db.kv_set(conn, key, json.dumps({"n": len(slots), "slots": [x.isoformat() for x in slots]}))
    except sqlite3.Error:  # pragma: no cover
        pass
    return slots


def draw_today(conn: sqlite3.Connection, cfg: Any, now: datetime) -> None:
    """PT6. Store today's plan of every active account before its window opens, so the next time shown is the time the
    post goes out and not the earliest time it might."""
    tz = zone(cfg)
    t0 = _to_local_naive(now, tz)
    for account in cfg.active_accounts():
        if account.created_at is None and schedule_start(account) is None:
            continue
        windows = _day_windows(account, t0.date())
        if t0 < windows[-1][0] and not any(ws <= t0 <= we for ws, we in windows):
            day_plan(conn, cfg, account, t0.date(), t0, _done_on(conn, account, t0.date(), tz))
            next_slot(conn, cfg, account.id, now)  # stores the day's random start, which the time shown rests on too


def plan_allows(conn: sqlite3.Connection, cfg: Any, account_id: str, now: datetime) -> bool:
    """True when the day's plan has a post due at `now`: fewer posts made so far today than planned and the next
    planned slot time reached. True (no say) outside the window or when the account has no plan (no cap today);
    next_slot() and the loop's own gates handle those."""
    account = cfg.account(account_id) if hasattr(cfg, "account") else None
    if account is None or (account.created_at is None and schedule_start(account) is None):
        return True
    tz = zone(cfg)
    t0 = _to_local_naive(now, tz)
    for d in (t0.date(), t0.date() - timedelta(days=1)):
        if any(ws <= t0 <= we for ws, we in _day_windows(account, d)):
            break
    else:
        return True
    done = _done_on(conn, account, d, tz)
    plan = day_plan(conn, cfg, account, d, t0, done)
    if plan is None:
        return True
    k = len(done)
    return k < len(plan) and t0 >= plan[k]


def explain_next_slot(conn: sqlite3.Connection, cfg: Any, account_id: str, now: datetime, *,
                      by_hand: bool = False) -> tuple[datetime | None, str]:
    """Like next_slot but also says why. Result datetime is in local time, aware if `now` was aware. `by_hand`: a
    person pressed Post now, so the bot's own random start of the day does not count (AH5)."""
    account = cfg.account(account_id) if hasattr(cfg, "account") else None
    if account is None:
        return None, "unknown account"
    if not getattr(account, "active", True):
        return None, "account inactive"
    sched = schedule_start(account)
    if account.created_at is None and sched is None:
        return None, "account has no created_at in accounts.yaml"

    aware = now.tzinfo is not None
    tz = zone(cfg)
    t0 = _to_local_naive(now, tz)
    blocked_until, half_until = block_state(conn, cfg, account_id)

    acct_times = _post_times(conn, account_id, tz)
    all_times = _post_times(conn, None, tz)
    gap_acct = timedelta(minutes=account_gap_minutes(account))
    gap_all = timedelta(minutes=float(getattr(cfg, "min_gap_between_posts_min", 15.0)))

    # The binding rule is the latest of the stop end and the two spacing floors, whether or not `now` has already
    # passed it: the jitter belongs to the rule, not to the moment of asking.
    bound: datetime | None = None
    reason = "now"
    binding_seed = ""
    jlo, jhi = 120.0, 1200.0  # 2 to 20 minutes of slack on the stop end and the account spacing
    if blocked_until is not None:
        bound, reason, binding_seed = blocked_until, "blocked (48 h stop)", f"block:{blocked_until.isoformat()}"
    if acct_times:
        f = acct_times[-1] + gap_acct
        if bound is None or f > bound:
            bound, reason, binding_seed = f, "3 h account spacing", f"acct:{acct_times[-1].isoformat()}"
            jlo, jhi = 120.0, 1200.0
    if all_times:
        f = all_times[-1] + gap_all
        if bound is None or f > bound:
            # the other account is only held back a little: 15 to 19 minutes after the last post machine-wide
            bound, reason, binding_seed = f, "15 min machine spacing", f"all:{all_times[-1].isoformat()}"
            jlo, jhi = 15.0, 240.0
    floor = t0
    if bound is not None and bound + MAX_JITTER > t0:  # older rules cannot reach `now` any more
        # 2 to 20 minutes of human slack, decided once per binding rule (kv) and kept after `now` passes the bare
        # floor: the old code added it only while floor > now, so a polling loop posted at the exact floor
        jittered = bound + timedelta(seconds=_decided(conn, f"pacing:jitter:{account_id}:{binding_seed}", jlo, jhi))
        if jittered > t0:
            floor = jittered
        else:
            reason = "now"
    else:
        reason = "now"

    counts: dict[date, int] = {}
    for t in acct_times:
        counts[t.date()] = counts.get(t.date(), 0) + 1

    ig = _ig_ramp(account)
    rtimes = _resumed_times(conn, account.id, tz, cfg) if ig else None

    start_day = floor.date() - timedelta(days=1)  # an overnight window may still be open
    days = [(i, start_day + timedelta(days=i)) for i in range(0, 90)]
    for i, d, day_start, ws, we in ((i, d, w[0][0], ws, we) for i, d in days for w in [_day_windows(account, d)] for ws, we in w):
        if we <= floor:
            continue
        half = not ig and half_until is not None and day_start < half_until
        pdays = _ig_posting_days(conn, account, d, tz, acct_times, rtimes, cfg) if ig else None
        cap = daily_cap(account, d, conn, cfg, half=half, tz=tz, posting_days=pdays)
        if cap == 0:
            continue
        if counts.get(d, 0) >= cap:
            continue
        slot = floor
        why = reason
        # the day's first post never goes out at the bare window start: each day gets its own 0 to 45 min offset
        start = ws if by_hand else ws + timedelta(minutes=_decided(conn, f"pacing:start:{account_id}:{d.isoformat()}", 0, 45))
        if slot < start:
            slot = start
            why = "window start" if reason in ("now", "window start") else reason + " then window start"
            if i == 0 or d > floor.date():
                day = f"schedule day {(d - sched).days + 1}" if sched else f"day {_age_days(account.created_at, d)}"
                why += f", {day} cap {cap}" + (" (half volume)" if half else "")
        if slot >= we:
            continue
        if aware:
            slot = _from_naive(slot, tz)  # naive pacing zone -> aware
        return slot, why
    return None, "no slot within 90 days"


def next_slot(conn: sqlite3.Connection, cfg: Any, account_id: str, now: datetime, *,
              by_hand: bool = False) -> datetime | None:
    """Core-lane contract: a tz-aware UTC datetime, or None when there is no slot today.

    `now` may be tz-aware (UTC or any zone) or naive (taken as local time). The result is never before `now`;
    a result equal to `now` means "post now". A slot that would fall on a later local day returns None, the loop
    asks again tomorrow. Use explain_next_slot() to see the next slot beyond today and the reason.
    """
    slot, _ = explain_next_slot(conn, cfg, account_id, now, by_hand=by_hand)
    if slot is None:
        return None
    tz = zone(cfg)
    local_now = _to_local_naive(now, tz)
    local_slot = _to_local_naive(slot, tz)
    if local_slot.date() != local_now.date():
        return None
    return _from_naive(local_slot, tz).astimezone(timezone.utc)  # naive pacing zone -> aware -> UTC


def due_by(conn: sqlite3.Connection, cfg: Any, account: Any, now: datetime, deadline: datetime) -> bool:
    """Whether both pacing and the daily plan can allow a post by deadline."""
    slot, _ = explain_next_slot(conn, cfg, account.id, now)
    if slot is None or slot > deadline:
        return False
    tz = zone(cfg)
    local_slot = _to_local_naive(slot, tz)
    for day in (local_slot.date(), local_slot.date() - timedelta(days=1)):
        window_end = next((end for start, end in _day_windows(account, day) if start <= local_slot < end), None)
        if window_end is None:
            continue
        done = _done_on(conn, account, day, tz)
        plan = day_plan(conn, cfg, account, day, _to_local_naive(now, tz), done)
        if plan is None:
            return True
        if len(done) < len(plan):
            return plan[len(done)] <= _to_local_naive(deadline, tz)
        if window_end > _to_local_naive(deadline, tz):
            return False
    return True  # a later posting window can still start before the deadline
