"""Phase 3A mutant-killer behavioral tests for post/pacing.py and submit/_profile_auth.py.

Every test targets real surviving mutants and uncovered branches using genuine
behavioral assertions against SQLite, pacing state, HTTP adapters, and DPAPI/AES-GCM
decryption boundaries.
"""

from __future__ import annotations

import base64
import ctypes
import json
import random
import shutil
import sqlite3
import sys
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from autoclip import connections, db
from autoclip.post import pacing
from autoclip.submit import _profile_auth, session_keepalive
from conftest import CREATED, DEFAULT_ACCOUNTS, at, iso


# ===========================================================================
# Helpers
# ===========================================================================


class _FixedUniformRng:
    """Deterministic RNG whose .uniform(a, b) returns a + frac * (b - a)."""

    def __init__(self, frac: float) -> None:
        self._frac = frac

    def uniform(self, a: float, b: float) -> float:
        return a + self._frac * (b - a)

    def randint(self, a: int, b: int) -> int:
        return a if self._frac <= 0.0 else b


def _make_account(
    *,
    account_id: str = "acct1",
    platform: str = "tiktok",
    created_at: date | datetime | None = CREATED.date(),
    active: bool = True,
    active_hours: str = "09:00-23:00",
    warmup_until: date | datetime | None = None,
    caps: dict[str, Any] | None = None,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=account_id,
        platform=platform,
        created_at=created_at,
        active=active,
        active_hours=active_hours,
        warmup_until=warmup_until,
        caps=caps,
    )


def _create_cookies_db(
    db_path: Path,
    rows: list[tuple[Any, ...]],
    *,
    with_expires: bool = True,
    wal_mode: bool = False,
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    if wal_mode:
        conn.execute("PRAGMA journal_mode=WAL")
    if with_expires:
        conn.execute(
            "CREATE TABLE cookies("
            "host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, "
            "last_access_utc INTEGER, expires_utc INTEGER)"
        )
        conn.executemany("INSERT INTO cookies VALUES (?, ?, ?, ?, ?, ?)", rows)
    else:
        conn.execute(
            "CREATE TABLE cookies("
            "host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, "
            "last_access_utc INTEGER)"
        )
        conn.executemany("INSERT INTO cookies VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


# ===========================================================================
# TARGET 1: src/autoclip/post/pacing.py
# ===========================================================================


class TestPacingTimeAndWindowHelpers:
    def test_zone_variants(self):
        assert pacing.zone(types.SimpleNamespace(settings={})) is timezone.utc
        assert pacing.zone(types.SimpleNamespace(settings={"timezone": "  UTC  "})) is timezone.utc
        assert pacing.zone(types.SimpleNamespace(settings={"timezone": "Z"})) is timezone.utc
        assert pacing.zone(types.SimpleNamespace(settings={"timezone": "gmt"})) is timezone.utc
        assert pacing.zone(types.SimpleNamespace(settings={"timezone": " local "})) is None
        assert pacing.zone(types.SimpleNamespace(settings={"timezone": "America/Los_Angeles"})) == ZoneInfo(
            "America/Los_Angeles"
        )
        assert pacing.zone(types.SimpleNamespace(settings={"timezone": "Invalid/Not_A_Zone"})) is timezone.utc
        assert pacing.zone(types.SimpleNamespace(settings=None)) is timezone.utc

    def test_now_naive_and_conversions(self):
        cfg = types.SimpleNamespace(settings={"timezone": "UTC"})
        n = pacing.now_naive(cfg)
        assert n.tzinfo is None
        utc_now = datetime.now(timezone.utc).replace(tzinfo=None)
        assert abs((utc_now - n).total_seconds()) < 10

        naive = datetime(2026, 11, 5, 10, 30)
        assert pacing._to_local_naive(naive, timezone.utc) == naive
        aware_plus2 = datetime(2026, 11, 5, 12, 30, tzinfo=timezone(timedelta(hours=2)))
        assert pacing._to_local_naive(aware_plus2, timezone.utc) == datetime(2026, 11, 5, 10, 30)

        re_aware = pacing._from_naive(naive, timezone.utc)
        assert re_aware.tzinfo is timezone.utc and re_aware.hour == 10
        re_local = pacing._from_naive(naive, None)
        assert re_local.tzinfo is not None

    def test_parse_ts_and_parse_utc_edge_cases(self):
        assert pacing._parse_ts(None, timezone.utc) is None
        assert pacing._parse_ts("", timezone.utc) is None
        assert pacing._parse_ts("not-a-timestamp", timezone.utc) is None
        assert pacing._parse_utc(None) is None
        assert pacing._parse_utc("") is None
        assert pacing._parse_utc("not-a-timestamp") is None

        epoch = datetime(2026, 11, 5, 15, 0, tzinfo=timezone.utc).timestamp()
        assert pacing._parse_ts(epoch, timezone.utc) == datetime(2026, 11, 5, 15, 0)
        assert pacing._parse_ts(int(epoch), timezone.utc) == datetime(2026, 11, 5, 15, 0)
        assert pacing._parse_utc(epoch) == datetime(2026, 11, 5, 15, 0, tzinfo=timezone.utc)

        # Naive ISO treated as UTC; Z and explicit offset converted to target zone
        la = ZoneInfo("America/Los_Angeles")  # UTC-8 on 2026-11-05
        assert pacing._parse_ts("2026-11-05T15:00:00", la) == datetime(2026, 11, 5, 7, 0)
        assert pacing._parse_ts("  2026-11-05T15:00:00Z  ", la) == datetime(2026, 11, 5, 7, 0)
        assert pacing._parse_utc("2026-11-05T17:00:00+02:00") == datetime(2026, 11, 5, 15, 0, tzinfo=timezone.utc)
        assert pacing._parse_utc("2026-11-05T15:00:00") == datetime(2026, 11, 5, 15, 0, tzinfo=timezone.utc)

    def test_window_overnight_equal_and_malformed(self):
        """Survivor #8: overnight window '22:00-04:00' MUST end next day 04:00 (kills end -= 1d)."""
        d = date(2026, 11, 10)
        ws, we = pacing._window("22:00-04:00", d)
        assert ws == datetime(2026, 11, 10, 22, 0)
        assert we == datetime(2026, 11, 11, 4, 0)
        assert we > ws
        assert we - ws == timedelta(hours=6)

        # Equal start & end => end <= start triggers +1 day (kills <= vs <)
        ws_eq, we_eq = pacing._window("09:00-09:00", d)
        assert ws_eq == datetime(2026, 11, 10, 9, 0)
        assert we_eq == datetime(2026, 11, 11, 9, 0)

        # Whitespace + single-digit hour
        ws_sp, we_sp = pacing._window("  8:30 - 17:45  ", d)
        assert ws_sp == datetime(2026, 11, 10, 8, 30)
        assert we_sp == datetime(2026, 11, 10, 17, 45)

        # Bad/empty active_hours defaults to 09:00-23:00
        for bad in ("", "garbage", "25:99", None):
            b_start, b_end = pacing._window(bad, d)  # type: ignore[arg-type]
            assert b_start == datetime(2026, 11, 10, 9, 0)
            assert b_end == datetime(2026, 11, 10, 23, 0)


class TestPacingDailyCapAndBlockState:
    def test_daily_cap_created_at_none_returns_zero(self):
        """Survivor #1: account.created_at is None -> daily_cap MUST return 0."""
        acct = _make_account(platform="tiktok", created_at=None)
        assert pacing.daily_cap(acct, date(2026, 11, 20)) == 0
        yt_acct = _make_account(platform="youtube", created_at=None)
        assert pacing.daily_cap(yt_acct, date(2026, 11, 20)) == 0
        ig_acct = _make_account(platform="instagram", created_at=None)
        assert pacing.daily_cap(ig_acct, date(2026, 11, 20)) == 0

    def test_daily_cap_mature_non_ig_non_yt_platform_returns_3(self):
        """Survivor #2: mature non-IG/non-YT (e.g. tiktok) age > WARMUP_END_DAY MUST return 3."""
        created = date(2026, 11, 1)
        acct = _make_account(platform="tiktok", created_at=created)
        # Days 0..2: 0
        for age in (0, 1, 2):
            assert pacing.daily_cap(acct, created + timedelta(days=age)) == 0
        # Days 3..7 (<= WARMUP_END_DAY): 2
        for age in (3, 7):
            assert pacing.daily_cap(acct, created + timedelta(days=age)) == 2
        # Day 8+ (> WARMUP_END_DAY): 3 (not frozen at 2)
        assert pacing.daily_cap(acct, created + timedelta(days=pacing.WARMUP_END_DAY + 1)) == 3
        assert pacing.daily_cap(acct, created + timedelta(days=30)) == 3

    def test_daily_cap_youtube_and_instagram_boundaries(self):
        created = date(2026, 11, 1)
        yt = _make_account(platform=" YouTube ", created_at=created)
        assert pacing.daily_cap(yt, created - timedelta(days=1)) == 0
        assert pacing.daily_cap(yt, created) == 1
        assert pacing.daily_cap(yt, created + timedelta(days=2)) == 1
        assert pacing.daily_cap(yt, created + timedelta(days=3)) == 2
        assert pacing.daily_cap(yt, created + timedelta(days=6)) == 2
        assert pacing.daily_cap(yt, created + timedelta(days=7)) == 3

        ig = _make_account(platform=" Instagram ", created_at=created)
        assert pacing.daily_cap(ig, created + timedelta(days=2), posting_days=10) == 0
        assert pacing.daily_cap(ig, created + timedelta(days=3), posting_days=0) == 1
        assert pacing.daily_cap(ig, created + timedelta(days=3), posting_days=3) == 1
        assert pacing.daily_cap(ig, created + timedelta(days=3), posting_days=4) == 2
        # With conn=None and posting_days=None, falls back to 0 posting days -> cap 1
        assert pacing.daily_cap(ig, created + timedelta(days=10), conn=None) == 1

    def test_daily_cap_warmup_until_and_overrides(self):
        created = date(2026, 11, 1)
        # warmup_until as datetime and as date
        acct_dt = _make_account(
            platform="tiktok", created_at=created, warmup_until=datetime(2026, 11, 12, 15, 0)
        )
        assert pacing.daily_cap(acct_dt, date(2026, 11, 11)) == 0
        assert pacing.daily_cap(acct_dt, date(2026, 11, 12)) == 3

        # caps.daily_cap lowers, clamps negative to 0, ignores invalid, cannot raise above base
        assert pacing.daily_cap(_make_account(platform="tiktok", created_at=created, caps={"daily_cap": 1}), created + timedelta(days=10)) == 1
        assert pacing.daily_cap(_make_account(platform="tiktok", created_at=created, caps={"daily_cap": 0}), created + timedelta(days=10)) == 0
        assert pacing.daily_cap(_make_account(platform="tiktok", created_at=created, caps={"daily_cap": -3}), created + timedelta(days=10)) == 0
        assert pacing.daily_cap(_make_account(platform="tiktok", created_at=created, caps={"daily_cap": 99}), created + timedelta(days=10)) == 3
        assert pacing.daily_cap(_make_account(platform="tiktok", created_at=created, caps={"daily_cap": "invalid"}), created + timedelta(days=10)) == 3

    def test_daily_cap_half_pacing_non_ig_and_ig_exempt(self, monkeypatch):
        """Survivor #3: post-block half-pacing divides by 2 for non-IG (including cap=4 -> 2, not 4//3==1)."""
        created = date(2026, 11, 1)
        d_mature = created + timedelta(days=10)
        tiktok = _make_account(platform="tiktok", created_at=created)
        yt = _make_account(platform="youtube", created_at=created)
        ig = _make_account(platform="instagram", created_at=created)

        # Normal cap=3 halved -> int 1 (kills cap / 2 float 1.5, cap // 1 == 3, max(2, ...))
        res_tt = pacing.daily_cap(tiktok, d_mature, half=True)
        assert type(res_tt) is int and res_tt == 1
        res_yt = pacing.daily_cap(yt, d_mature, half=True)
        assert type(res_yt) is int and res_yt == 1

        # cap=0 with half=True MUST stay 0 (kills cap > 0 -> cap >= 0)
        tt_zero = _make_account(platform="tiktok", created_at=created, caps={"daily_cap": 0})
        assert pacing.daily_cap(tt_zero, d_mature, half=True) == 0

        # Instagram is EXEMPT from half-volume (uses its own ramp reset instead)
        assert pacing.daily_cap(ig, d_mature, half=True, posting_days=4) == 2

        # Half is cap // 2, not cap // 3 (the two differ at a cap of 5: 2 against 1).
        # Without min_daily_cap a non-IG base never gets past 3, so 3 and 2 are checked here.
        # Note: in daily_cap, base is 1/2/3 on non-IG, so cap=3 -> 1 and cap=2 -> 1.
        # Verify cap=2 (warmup day) with half=True -> 1, and without half -> 2.
        d_warm = created + timedelta(days=5)
        assert pacing.daily_cap(tiktok, d_warm, half=False) == 2
        assert pacing.daily_cap(tiktok, d_warm, half=True) == 1

    def test_account_gap_minutes_boundaries(self):
        assert pacing.account_gap_minutes(_make_account(caps=None)) == 180.0
        assert pacing.account_gap_minutes(_make_account(caps={})) == 180.0
        assert pacing.account_gap_minutes(_make_account(caps={"min_gap_minutes": ""})) == 180.0
        assert pacing.account_gap_minutes(_make_account(caps={"min_gap_minutes": "bad"})) == 180.0
        # Can only tighten (raise above 180), never loosen below 180
        assert pacing.account_gap_minutes(_make_account(caps={"min_gap_minutes": 60})) == 180.0
        assert pacing.account_gap_minutes(_make_account(caps={"min_gap_minutes": 240})) == 240.0

    def test_block_state_instagram_clears_half_end_while_non_ig_keeps_it(self, make_env):
        """Survivor #9: block_state on IG MUST return half_end=None (kills _is_instagram(None))."""
        env = make_env(
            [
                dict(DEFAULT_ACCOUNTS[0]),  # ig1 (instagram)
                dict(DEFAULT_ACCOUNTS[2]),  # yt1 (youtube)
                {"id": "tt1", "platform": "tiktok", "niche": "x", "created_at": iso(CREATED)},
            ]
        )
        t_ev = at(5, 10)
        for acct_id in ("ig1", "yt1", "tt1"):
            env.conn.execute(
                "INSERT INTO account_events(account_id, kind, ts, detail) VALUES (?,?,?,?)",
                (acct_id, "challenge", iso(t_ev), "test block"),
            )
        env.conn.commit()

        ig_stop, ig_half = pacing.block_state(env.conn, env.cfg, "ig1")
        assert ig_stop == datetime(2026, 11, 8, 10, 0)
        assert ig_half is None, "Instagram must never have half_end set"

        yt_stop, yt_half = pacing.block_state(env.conn, env.cfg, "yt1")
        assert yt_stop == datetime(2026, 11, 8, 10, 0)
        assert yt_half == yt_stop + timedelta(days=db.HALF_VOLUME_DAYS)

        tt_stop, tt_half = pacing.block_state(env.conn, env.cfg, "tt1")
        assert tt_stop == datetime(2026, 11, 8, 10, 0)
        assert tt_half == tt_stop + timedelta(days=db.HALF_VOLUME_DAYS)

        # Custom block_hours respected
        env.cfg.block_hours = 24.0
        ig_stop24, ig_half24 = pacing.block_state(env.conn, env.cfg, "ig1")
        assert ig_stop24 == datetime(2026, 11, 7, 10, 0)
        assert ig_half24 is None

    def test_resumed_times_filters_only_blocking_and_resumed_events(self, make_env):
        """Survivor #7: ONLY blocking events + 'resumed' create IG ramp resets (kills not-in BLOCKING_EVENTS)."""
        env = make_env()
        t_note = at(4, 10)
        t_info = at(5, 10)
        t_block1 = at(6, 10)  # no resume before t_block1 + 48h -> emits day 8 10:00
        t_block2 = at(10, 10)  # resumed 12h later -> only emits resume (day 10 22:00), NOT day 12 10:00
        t_resume2 = at(10, 22)
        t_other_acct = at(7, 10)

        rows = [
            ("ig1", "note", iso(t_note), "harmless note"),
            ("ig1", "info", iso(t_info), "harmless info"),
            ("ig1", "login_required", iso(t_block1), "block 1"),
            ("ig1", "challenge", iso(t_block2), "block 2"),
            ("ig1", "resumed", iso(t_resume2), "manual resume"),
            ("ig1", "note", "invalid-ts", "bad timestamp"),
            ("ig2", "challenge", iso(t_other_acct), "other account must not leak"),
        ]
        for acct_id, kind, ts_s, detail in rows:
            env.conn.execute(
                "INSERT INTO account_events(account_id, kind, ts, detail) VALUES (?,?,?,?)",
                (acct_id, kind, ts_s, detail),
            )
        env.conn.commit()

        rtimes = pacing._resumed_times(env.conn, "ig1", timezone.utc, env.cfg)
        assert rtimes == [
            datetime(2026, 11, 9, 10, 0),  # t_block1 (Nov 7 10:00) + 48h
            datetime(2026, 11, 11, 22, 0),  # t_resume2 (Nov 11 22:00)
        ]

        # Exact boundary: resume at exact end_utc (t_block + 48h) keeps BOTH end_utc and resume
        t_b3 = at(14, 0)
        t_r3 = at(16, 0)
        env.conn.execute(
            "INSERT INTO account_events(account_id, kind, ts, detail) VALUES (?,?,?,?)",
            ("ig2", "captcha", iso(t_b3), "b3"),
        )
        env.conn.execute(
            "INSERT INTO account_events(account_id, kind, ts, detail) VALUES (?,?,?,?)",
            ("ig2", "resumed", iso(t_r3), "r3"),
        )
        env.conn.commit()
        rtimes_ig2 = pacing._resumed_times(env.conn, "ig2", timezone.utc, env.cfg)
        assert datetime(2026, 11, 10, 10, 0) in rtimes_ig2  # other_acct + 48h
        assert rtimes_ig2.count(datetime(2026, 11, 17, 0, 0)) == 2

    def test_ig_posting_days_counts_distinct_prior_dates_since_reset(self, make_env):
        env = make_env()
        acct = env.cfg.account("ig1")
        # Two posts on day 3, one on day 4, one on day 5, one on day 6 (same as query date d -> excluded)
        env.seed.post("ig1", at(3, 10))
        env.seed.post("ig1", at(3, 15))
        env.seed.post("ig1", at(4, 12))
        env.seed.post("ig1", at(5, 12))
        env.seed.post("ig1", at(6, 10))  # on date d itself -> must NOT be counted
        assert pacing._ig_posting_days(env.conn, acct, at(6, 0).date(), timezone.utc, cfg=env.cfg) == 3

        # Non-blocking event on day 4 does NOT reset posting days
        env.conn.execute(
            "INSERT INTO account_events(account_id, kind, ts, detail) VALUES (?,?,?,?)",
            ("ig1", "note", iso(at(4, 18)), "just a note"),
        )
        env.conn.commit()
        assert pacing._ig_posting_days(env.conn, acct, at(6, 0).date(), timezone.utc, cfg=env.cfg) == 3

        # Blocking event on day 3 + resumed on day 5 00:00 resets count to only days >= day 5 and < day 6 (=1)
        env.conn.execute(
            "INSERT INTO account_events(account_id, kind, ts, detail) VALUES (?,?,?,?)",
            ("ig1", "resumed", iso(at(5, 0)), "resumed"),
        )
        env.conn.commit()
        assert pacing._ig_posting_days(env.conn, acct, at(6, 0).date(), timezone.utc, cfg=env.cfg) == 1

        # created_at None -> 0
        assert pacing._ig_posting_days(env.conn, _make_account(platform="instagram", created_at=None), at(6, 0).date(), timezone.utc) == 0


class TestPacingSpreadDayPlanAndPlanAllows:
    def test_spread_three_plus_slots_invariants_and_boundaries(self):
        """Survivor #6: _spread with n >= 3 enforces out[i] >= out[i-1] + gap, >= start, <= end."""
        start = datetime(2026, 11, 10, 9, 0)
        end = datetime(2026, 11, 10, 22, 0)  # 13h window
        gap = timedelta(hours=3)

        # Deterministic extremes (frac=0.0, 0.5, 1.0) + seeded RNGs, both anchored & unanchored
        for anchored in (False, True):
            for rng in (
                _FixedUniformRng(0.0),
                _FixedUniformRng(0.5),
                _FixedUniformRng(1.0),
                random.Random(12345),
                random.Random(99999),
            ):
                for n in (3, 4):
                    out = pacing._spread(n, start, end, gap, rng, anchored=anchored)
                    assert len(out) == n
                    assert out[0] >= start
                    assert out[-1] <= end
                    for i in range(1, len(out)):
                        assert out[i] >= out[i - 1] + gap, f"gap violated at {i}: {out}"
                        assert out[i] <= out[i - 1] + gap + pacing.MAX_EXTRA_GAP

        # Unanchored vs anchored first-slot behavior with frac=1.0
        unanch = pacing._spread(1, start, end, gap, _FixedUniformRng(1.0), anchored=False)
        assert unanch == [end]
        anch = pacing._spread(1, start, end, gap, _FixedUniformRng(1.0), anchored=True)
        assert anch == [start + pacing.MAX_EXTRA_GAP]

        # Window shorter than (r-1)*gap shrinks r: 5h window with 3h gap holds 2 slots (not 3)
        short_end = start + timedelta(hours=5)
        short_out = pacing._spread(3, start, short_end, gap, _FixedUniformRng(0.5))
        assert len(short_out) == 2
        assert short_out[0] >= start and short_out[1] <= short_end
        assert short_out[1] >= short_out[0] + gap

        # Exact fit boundary: (r-1)*gap == end - start keeps all 3 slots (kills < vs <=)
        exact_end = start + timedelta(hours=6)
        exact_out = pacing._spread(3, start, exact_end, gap, _FixedUniformRng(0.5))
        assert len(exact_out) == 3
        assert exact_out == [start, start + gap, start + 2 * gap]

        # Non-positive r returns []
        assert pacing._spread(0, start, end, gap, _FixedUniformRng(0.5)) == []
        assert pacing._spread(-2, start, end, gap, _FixedUniformRng(0.5)) == []

    def test_day_plan_with_done_today_enforces_forward_gap(self, make_env):
        """Survivor #5: day_plan with done_today populated MUST place next slot >= done_today[-1] + gap."""
        env = make_env(
            [
                {
                    "id": "tt1",
                    "platform": "tiktok",
                    "niche": "x",
                    "created_at": iso(CREATED),
                    "active_hours": "09:00-23:00",
                }
            ]
        )
        acct = env.cfg.account("tt1")
        d = at(10, 0).date()  # mature day 10 -> cap=3, lo=2 so n in {2, 3} -> always >= 2 slots
        first_done = datetime(d.year, d.month, d.day, 10, 0)
        now_local = datetime(d.year, d.month, d.day, 10, 30)
        gap = timedelta(minutes=pacing.account_gap_minutes(acct))

        # Run multiple days to eliminate any chance of random luck (and verify kv caching too)
        for offset in range(5):
            day = d + timedelta(days=offset)
            done = [datetime(day.year, day.month, day.day, 10, 0)]
            now_l = datetime(day.year, day.month, day.day, 10, 30)
            slots = pacing.day_plan(env.conn, env.cfg, acct, day, now_l, done)
            assert slots is not None
            assert len(slots) >= 2
            assert slots[0] == done[0]
            assert slots[1] >= done[-1] + gap, f"Next slot must be >= done_today[-1] + gap, got {slots}"
            assert slots[-1] <= datetime(day.year, day.month, day.day, 23, 0) - pacing.PLAN_END_MARGIN
            # Second call hits kv cache verbatim
            assert pacing.day_plan(env.conn, env.cfg, acct, day, now_l + timedelta(hours=2), done) == slots

        # When now_local > done_today[-1] + gap, next slot >= now_local
        day_late = d + timedelta(days=6)
        done_early = [datetime(day_late.year, day_late.month, day_late.day, 9, 30)]
        now_after_gap = datetime(day_late.year, day_late.month, day_late.day, 15, 0)
        slots_after = pacing.day_plan(env.conn, env.cfg, acct, day_late, now_after_gap, done_early)
        assert slots_after is not None and len(slots_after) >= 2
        assert slots_after[1] >= now_after_gap

    def test_day_plan_late_start_and_corrupt_kv_recovery(self, make_env):
        env = make_env(
            [
                {
                    "id": "tt1",
                    "platform": "tiktok",
                    "niche": "x",
                    "created_at": iso(CREATED),
                    "active_hours": "09:00-23:00",
                }
            ]
        )
        acct = env.cfg.account("tt1")
        d = at(12, 0).date()
        # Seed corrupt kv JSON -> must recover and generate valid plan
        db.kv_set(env.conn, f"pacing:plan:tt1:{d.isoformat()}", "{not-valid-json")
        # Late start: now_local > ws + 60m -> first slot is due immediately at now_local
        now_late = datetime(d.year, d.month, d.day, 11, 30)
        slots = pacing.day_plan(env.conn, env.cfg, acct, d, now_late, [])
        assert slots is not None and len(slots) >= 2
        assert slots[0] == now_late
        assert slots[1] >= now_late + timedelta(hours=3)

        # Day with cap == 0 returns None
        d0 = CREATED.date()
        assert pacing.day_plan(env.conn, env.cfg, acct, d0, datetime(d0.year, d0.month, d0.day, 12, 0), []) is None

    def test_plan_allows_does_not_leak_posts_from_other_accounts(self, make_env):
        """Survivor #4: posts on other_acct MUST NOT leak into account_id's plan_allows count."""
        env = make_env(
            [
                {
                    "id": "ig1",
                    "platform": "instagram",
                    "niche": "a",
                    "created_at": iso(CREATED),
                    "active_hours": "09:00-23:00",
                },
                {
                    "id": "other_acct",
                    "platform": "instagram",
                    "niche": "b",
                    "created_at": iso(CREATED),
                    "active_hours": "09:00-23:00",
                },
            ]
        )
        d = at(5, 0).date()  # day 5 -> ig1 cap is 1
        # Pre-seed ig1's plan with 1 slot at 11:00
        slot_time = datetime(d.year, d.month, d.day, 11, 0)
        db.kv_set(
            env.conn,
            f"pacing:plan:ig1:{d.isoformat()}",
            json.dumps({"n": 1, "slots": [slot_time.isoformat()]}),
        )
        # Record 3 published posts today on other_acct (all inside 09:00-23:00 window)
        env.seed.post("other_acct", at(5, 9, 30))
        env.seed.post("other_acct", at(5, 10, 0))
        env.seed.post("other_acct", at(5, 10, 30))

        # Before ig1's planned slot (10:59) -> False
        assert pacing.plan_allows(env.conn, env.cfg, "ig1", at(5, 10, 59)) is False
        # At exact planned slot (11:00) -> MUST be True (other_acct's posts must NOT block ig1!)
        assert pacing.plan_allows(env.conn, env.cfg, "ig1", at(5, 11, 0)) is True

        # Once ig1 itself posts inside today's window -> k == len(plan) -> False
        env.seed.post("ig1", at(5, 11, 5))
        assert pacing.plan_allows(env.conn, env.cfg, "ig1", at(5, 12, 0)) is False

        # Outside active window -> True (no say); unknown account -> True
        assert pacing.plan_allows(env.conn, env.cfg, "ig1", at(5, 23, 30)) is True
        assert pacing.plan_allows(env.conn, env.cfg, "nonexistent", at(5, 12, 0)) is True

    def test_plan_allows_overnight_window_uses_previous_day_plan(self, make_env):
        env = make_env(
            [
                {
                    "id": "night1",
                    "platform": "instagram",
                    "niche": "a",
                    "created_at": iso(CREATED),
                    "active_hours": "22:00-04:00",
                }
            ]
        )
        d_prev = at(5, 0).date()
        slot_after_midnight = datetime(d_prev.year, d_prev.month, d_prev.day, 22, 0) + timedelta(hours=4)  # next day 02:00
        db.kv_set(
            env.conn,
            f"pacing:plan:night1:{d_prev.isoformat()}",
            json.dumps({"n": 1, "slots": [slot_after_midnight.isoformat()]}),
        )
        # At 01:30 next day (inside yesterday's 22:00-04:00 window, before 02:00 slot) -> False
        assert pacing.plan_allows(env.conn, env.cfg, "night1", at(6, 1, 30)) is False
        # At 02:00 next day -> True
        assert pacing.plan_allows(env.conn, env.cfg, "night1", at(6, 2, 0)) is True

    def test_decided_clamping_and_corrupt_recovery(self, make_env):
        env = make_env()
        v1 = pacing._decided(env.conn, "pacing:test:k1", 10.0, 20.0)
        assert 10.0 <= v1 <= 20.0
        assert pacing._decided(env.conn, "pacing:test:k1", 10.0, 20.0) == pytest.approx(v1, abs=0.11)

        db.kv_set(env.conn, "pacing:test:low", "1.0")
        assert pacing._decided(env.conn, "pacing:test:low", 10.0, 20.0) == 10.0
        db.kv_set(env.conn, "pacing:test:high", "999.0")
        assert pacing._decided(env.conn, "pacing:test:high", 10.0, 20.0) == 20.0
        db.kv_set(env.conn, "pacing:test:bad", "nan-not-float")
        v_rec = pacing._decided(env.conn, "pacing:test:bad", 10.0, 20.0)
        assert 10.0 <= v_rec <= 20.0

    def test_post_times_filters_counted_statuses_and_sorts(self, make_env):
        env = make_env()
        env.seed.post("ig1", at(5, 14), status="published")
        env.seed.post("ig1", at(5, 10), status="unknown")
        env.seed.post("ig1", at(5, 12), status="lost")
        env.seed.post("ig1", at(5, 11), status="failed_safe")  # MUST be excluded
        env.seed.post("ig1", None, status="published")  # NULL posted_at excluded
        env.seed.post("ig2", at(5, 9), status="published")

        ig1_times = pacing._post_times(env.conn, "ig1", timezone.utc)
        assert ig1_times == [
            datetime(2026, 11, 6, 10, 0),
            datetime(2026, 11, 6, 12, 0),
            datetime(2026, 11, 6, 14, 0),
        ]
        all_times = pacing._post_times(env.conn, None, timezone.utc)
        assert len(all_times) == 4 and all_times[0] == datetime(2026, 11, 6, 9, 0)

    def test_explain_next_slot_reasons_and_aware_naive_parity(self, make_env):
        env = make_env(
            [
                {
                    "id": "ig1",
                    "platform": "instagram",
                    "niche": "a",
                    "created_at": iso(CREATED),
                    "active_hours": "09:00-23:00",
                },
                {
                    "id": "ig2",
                    "platform": "instagram",
                    "niche": "b",
                    "created_at": iso(CREATED),
                    "active_hours": "09:00-23:00",
                },
                {
                    "id": "inactive1",
                    "platform": "instagram",
                    "niche": "c",
                    "created_at": iso(CREATED),
                    "active": False,
                    "active_hours": "09:00-23:00",
                },
                {
                    "id": "nocreated",
                    "platform": "instagram",
                    "niche": "d",
                    "created_at": None,
                    "active_hours": "09:00-23:00",
                },
            ]
        )
        assert pacing.explain_next_slot(env.conn, env.cfg, "missing", at(5, 12)) == (None, "unknown account")
        assert pacing.explain_next_slot(env.conn, env.cfg, "inactive1", at(5, 12)) == (None, "account inactive")
        s_nc, why_nc = pacing.explain_next_slot(env.conn, env.cfg, "nocreated", at(5, 12))
        assert s_nc is None and "created_at" in why_nc

        # Naive input -> naive output; aware input -> aware output
        naive_now = datetime(2026, 11, 6, 12, 0)
        s_naive, why_naive = pacing.explain_next_slot(env.conn, env.cfg, "ig1", naive_now)
        assert s_naive is not None and s_naive.tzinfo is None and why_naive == "now"

        # Machine-wide 15-min spacing binds when ig2 posted 5 min ago
        env.seed.post("ig2", at(5, 11, 55))
        s_m, why_m = pacing.explain_next_slot(env.conn, env.cfg, "ig1", at(5, 12, 0))
        assert s_m is not None and s_m.tzinfo is timezone.utc
        assert "15 min machine spacing" in why_m
        assert s_m >= at(5, 12, 10)

        # Next-day slot returns None from next_slot()
        assert pacing.next_slot(env.conn, env.cfg, "ig1", at(5, 23, 30)) is None


# ===========================================================================
# TARGET 2: src/autoclip/submit/_profile_auth.py
# ===========================================================================


class TestInferPlatformFromUrl:
    @pytest.mark.parametrize(
        "url, expected",
        [
            ("https://www.instagram.com/reel/ABC123/", "instagram"),
            ("https://instagram.com/p/XYZ999/", "instagram"),
            ("HTTPS://M.INSTAGRAM.COM/reel/1", "instagram"),
            ("https://www.tiktok.com/@creator/video/7123456789", "tiktok"),
            ("https://vm.tiktok.com/ZM8abc/", "tiktok"),
            ("https://www.youtube.com/shorts/abc123", "youtube"),
            ("https://www.youtube.com/watch?v=abc123", "youtube"),
            ("https://youtu.be/abc123", "youtube"),
            ("https://x.com/user/status/12345", "x"),
            ("https://twitter.com/user/status/12345", "x"),
            ("https://example.com/watch?v=1", ""),
            ("https://notinstagram.org/reel/1", ""),
            ("", ""),
            (None, ""),
            ("not-a-valid-url", ""),
        ],
    )
    def test_infer_platform_from_url_all_cases(self, url, expected):
        assert _profile_auth.infer_platform_from_url(url) == expected


class TestCopyAndOpenCookieDbReadonly:
    def test_try_copy_file_fallback_and_cleanup(self, tmp_path, monkeypatch):
        src = tmp_path / "src.bin"
        dst = tmp_path / "dst.bin"
        src.write_bytes(b"hello-cookie-bytes")

        # Happy path
        assert _profile_auth._try_copy_file(src, dst) is True
        assert dst.read_bytes() == b"hello-cookie-bytes"

        # copy2 fails with PermissionError -> copyfile fallback succeeds
        dst2 = tmp_path / "dst2.bin"

        def _fail_copy2(*_a, **_k):
            raise PermissionError("locked metadata")

        monkeypatch.setattr(_profile_auth.shutil, "copy2", _fail_copy2)
        assert _profile_auth._try_copy_file(src, dst2) is True
        assert dst2.read_bytes() == b"hello-cookie-bytes"

        # Both copy2 and copyfile fail -> returns False and removes partial dst
        dst3 = tmp_path / "dst3.bin"
        dst3.write_bytes(b"partial")

        def _fail_copyfile(*_a, **_k):
            raise OSError("WinError 32")

        monkeypatch.setattr(_profile_auth.shutil, "copyfile", _fail_copyfile)
        assert _profile_auth._try_copy_file(src, dst3) is False
        assert not dst3.exists()

    def test_copy_cookie_files_readonly_copies_into_temp_dir_with_sidecars(self, tmp_path):
        """Survivor #9: existing Cookies file MUST be copied into tmp (NOT profile_dir), with WAL/SHM & Local State."""
        profile_dir = tmp_path / "chrome_profile"
        cookies_src = profile_dir / "Default" / "Network" / "Cookies"
        cookies_src.parent.mkdir(parents=True)
        cookies_src.write_bytes(b"sqlite-main-bytes")
        (cookies_src.parent / "Cookies-wal").write_bytes(b"wal-bytes")
        (cookies_src.parent / "Cookies-shm").write_bytes(b"shm-bytes")
        (profile_dir / "Local State").write_text('{"os_crypt":{"encrypted_key":"abc"}}', encoding="utf-8")

        tmp_dir, copied = _profile_auth._copy_cookie_files_readonly(profile_dir)
        try:
            assert tmp_dir.is_dir()
            assert tmp_dir.name.startswith("autoclip-cookies-")
            assert len(copied) == 1
            copied_file = copied[0]
            assert copied_file.parent == tmp_dir
            assert copied_file.parent != profile_dir
            assert copied_file.name == "Default__Network__Cookies"
            assert copied_file.read_bytes() == b"sqlite-main-bytes"
            assert (tmp_dir / "Default__Network__Cookies-wal").read_bytes() == b"wal-bytes"
            assert (tmp_dir / "Default__Network__Cookies-shm").read_bytes() == b"shm-bytes"
            assert (tmp_dir / "Local State").read_text(encoding="utf-8") == '{"os_crypt":{"encrypted_key":"abc"}}'
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_open_cookie_db_readonly_wal_visibility_for_immutable_flag(self, tmp_path):
        """Survivor #8: immutable=False opens ?mode=ro (sees WAL writes) while immutable=True opens ?mode=ro&immutable=1 (ignores WAL)."""
        db_file = tmp_path / "Cookies"
        writer = sqlite3.connect(str(db_file))
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("CREATE TABLE cookies(name TEXT, value TEXT)")
            writer.execute("INSERT INTO cookies VALUES ('base', 'v1')")
            writer.commit()
            # Flush v1 to main DB file, then write v2 exclusively into the -wal file
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            writer.execute("INSERT INTO cookies VALUES ('wal_tx', 'v2')")
            writer.commit()

            ro_conn = _profile_auth._open_cookie_db_readonly(db_file, immutable=False)
            imm_conn = _profile_auth._open_cookie_db_readonly(db_file, immutable=True)
            try:
                ro_rows = ro_conn.execute("SELECT name, value FROM cookies ORDER BY name").fetchall()
                imm_rows = imm_conn.execute("SELECT name, value FROM cookies ORDER BY name").fetchall()
                assert ro_rows == [("base", "v1"), ("wal_tx", "v2")]
                assert imm_rows == [("base", "v1")]

                # Both connections must reject writes (mode=ro)
                with pytest.raises(sqlite3.OperationalError):
                    ro_conn.execute("INSERT INTO cookies VALUES ('x', 'y')")
                with pytest.raises(sqlite3.OperationalError):
                    imm_conn.execute("INSERT INTO cookies VALUES ('x', 'y')")
            finally:
                ro_conn.close()
                imm_conn.close()
        finally:
            writer.close()


class TestReadCookieSqlite:
    def test_encrypted_value_invokes_dpapi_and_stores_decrypted_cookie(self, tmp_path, monkeypatch):
        """Survivor #4: encrypted_value MUST call _try_decrypt_windows_dpapi(bytes(enc_val), local_state) and store result."""
        profile = tmp_path / "prof"
        (profile / "Local State").parent.mkdir(parents=True, exist_ok=True)
        (profile / "Local State").write_text('{"os_crypt":{"encrypted_key":"k"}}', encoding="utf-8")
        future_us = int((time_now := 1_700_000_000.0) + _profile_auth._CHROME_EPOCH_OFFSET_S + 3600) * 1_000_000
        monkeypatch.setattr(_profile_auth.time, "time", lambda: time_now)

        _create_cookies_db(
            profile / "Default" / "Network" / "Cookies",
            [
                (".clipster.com", "enc_ok", "", b"v10\x01\x02\x03ciphertext", 200, future_us),
                (".clipster.com", "enc_none", "   ", b"v10\x09\x08bad", 190, future_us),
                (".clipster.com", "plain_ok", "  raw-val  ", b"v10should_not_decrypt", 180, future_us),
            ],
        )

        calls: list[tuple[bytes, Path]] = []

        def fake_decrypt(enc_bytes: bytes, local_state_path: Path) -> str | None:
            calls.append((enc_bytes, local_state_path))
            if enc_bytes == b"v10\x01\x02\x03ciphertext":
                return "decrypted-secret-tok"
            return None

        monkeypatch.setattr(_profile_auth, "_try_decrypt_windows_dpapi", fake_decrypt)

        found = _profile_auth._read_cookie_sqlite(
            profile, "clipster.com", ("enc_ok", "enc_none", "plain_ok")
        )
        assert found == {"enc_ok": "decrypted-secret-tok", "plain_ok": "raw-val"}
        assert len(calls) == 2
        assert calls[0][0] == b"v10\x01\x02\x03ciphertext"
        assert calls[0][1].name == "Local State" and calls[0][1].parent != profile
        assert calls[1][0] == b"v10\x09\x08bad"

    def test_connection_close_always_called_in_finally(self, tmp_path, monkeypatch):
        """Survivor #5: sqlite connection .close() MUST be called on both success and query error (kills if conn is None:)."""
        profile = tmp_path / "prof"
        future_us = int((1_700_000_000.0 + _profile_auth._CHROME_EPOCH_OFFSET_S + 3600) * 1_000_000)
        monkeypatch.setattr(_profile_auth.time, "time", lambda: 1_700_000_000.0)
        _create_cookies_db(
            profile / "Cookies",
            [(".clipster.com", "session_token", "tok1", b"", 100, future_us)],
        )

        orig_open = _profile_auth._open_cookie_db_readonly
        close_events: list[tuple[bool, bool]] = []  # (immutable, closed)

        class SpyConn:
            def __init__(self, real: sqlite3.Connection, immutable: bool, fail_query: bool) -> None:
                self._real = real
                self._immutable = immutable
                self._fail_query = fail_query
                self.closed = False

            def execute(self, *args, **kwargs):
                if self._fail_query:
                    raise sqlite3.OperationalError("simulated query failure")
                return self._real.execute(*args, **kwargs)

            def close(self) -> None:
                self.closed = True
                close_events.append((self._immutable, True))
                self._real.close()

        # First attempt (immutable=False) fails during execute; second attempt (immutable=True) succeeds.
        # BOTH connections must have .close() invoked in finally!
        def spy_open(db_file: Path, *, immutable: bool = False):
            real = orig_open(db_file, immutable=immutable)
            return SpyConn(real, immutable=immutable, fail_query=(not immutable))

        monkeypatch.setattr(_profile_auth, "_open_cookie_db_readonly", spy_open)

        found = _profile_auth._read_cookie_sqlite(profile, "clipster.com", ("session_token",))
        assert found == {"session_token": "tok1"}
        assert close_events == [(False, True), (True, True)]

    def test_legacy_cookies_table_without_expires_utc_column(self, tmp_path):
        """Survivor #6: legacy cookies table WITHOUT expires_utc column MUST still extract valid cookies."""
        profile = tmp_path / "legacy_prof"
        _create_cookies_db(
            profile / "Default" / "Cookies",
            [
                (".whop.com", "whop_session", "legacy-cookie-val", b"", 500),
                (".other.com", "whop_session", "wrong-host", b"", 999),
            ],
            with_expires=False,
        )

        found = _profile_auth._read_cookie_sqlite(profile, "whop.com", ("whop_session",))
        assert found == {"whop_session": "legacy-cookie-val"}

    def test_exact_expiration_boundary_expires_utc_equals_chrome_now_us(self, tmp_path, monkeypatch):
        """Survivor #7: expires_utc == chrome_now_us MUST be treated as expired (kills <= vs <); +1 kept; 0 kept."""
        fixed_epoch = 1_700_000_000.0
        monkeypatch.setattr(_profile_auth.time, "time", lambda: fixed_epoch)
        chrome_now_us = int((fixed_epoch + _profile_auth._CHROME_EPOCH_OFFSET_S) * 1_000_000)

        profile = tmp_path / "boundary_prof"
        _create_cookies_db(
            profile / "Default" / "Network" / "Cookies",
            [
                (".clipster.com", "exact_now", "must-skip", b"", 500, chrome_now_us),
                (".clipster.com", "one_us_future", "must-keep", b"", 400, chrome_now_us + 1),
                (".clipster.com", "session_zero", "session-keep", b"", 300, 0),
                # Duplicate name: newer row expired, older row valid -> must fall through to valid older row
                (".clipster.com", "dup_tok", "newer-expired", b"", 900, chrome_now_us),
                (".clipster.com", "dup_tok", "older-valid", b"", 100, chrome_now_us + 100),
                # Duplicate name: both valid -> most recently accessed (highest last_access_utc) wins
                (".clipster.com", "recency_tok", "older-val", b"", 100, chrome_now_us + 100),
                (".clipster.com", "recency_tok", "newer-val", b"", 900, chrome_now_us + 100),
            ],
        )

        found = _profile_auth._read_cookie_sqlite(
            profile,
            "clipster.com",
            ("exact_now", "one_us_future", "session_zero", "dup_tok", "recency_tok"),
        )
        assert "exact_now" not in found
        assert found == {
            "one_us_future": "must-keep",
            "session_zero": "session-keep",
            "dup_tok": "older-valid",
            "recency_tok": "newer-val",
        }


class TestExtractMarketplaceAuth:
    def test_missing_or_empty_profile_dir_returns_none(self, make_env):
        env = make_env()
        pdir = Path(connections.profile_dir_for(env.cfg, "clipster"))
        # Does not exist
        assert (
            _profile_auth.extract_marketplace_auth(
                env.cfg,
                "clipster",
                host_suffix="clipster.com",
                cookie_names=("session_token",),
                probe_url="https://www.clipster.com/discover",
            )
            is None
        )
        # Exists but completely empty (no Default/Local State/Cookies/Network)
        pdir.mkdir(parents=True, exist_ok=True)
        assert (
            _profile_auth.extract_marketplace_auth(
                env.cfg,
                "clipster",
                host_suffix="clipster.com",
                cookie_names=("session_token",),
                probe_url="https://www.clipster.com/discover",
            )
            is None
        )

    def test_hydration_ok_false_with_non_empty_auth_returns_none(self, make_env, monkeypatch):
        """Survivor #1: res.ok == False WITH non-empty res.auth={'token': 'bad'} MUST return None (kills res.ok or ...)."""
        env = make_env()
        pdir = Path(connections.profile_dir_for(env.cfg, "clipster"))
        (pdir / "Default").mkdir(parents=True, exist_ok=True)

        def fake_refresh(*_args, **_kwargs):
            return session_keepalive.KeepaliveResult(
                ok=False,
                marketplace="clipster",
                status="failed",
                auth={"token": "bad"},
                reason="session expired",
            )

        monkeypatch.setattr(session_keepalive, "refresh_marketplace_session", fake_refresh)
        res = _profile_auth.extract_marketplace_auth(
            env.cfg,
            "clipster",
            host_suffix="clipster.com",
            cookie_names=("session_token",),
            probe_url="https://www.clipster.com/discover",
        )
        assert res is None

        # Also verify ok=True with empty dict or non-dict auth returns None
        for bad_auth in ({}, None, ["not", "a", "dict"]):
            monkeypatch.setattr(
                session_keepalive,
                "refresh_marketplace_session",
                lambda *_a, _ba=bad_auth, **_k: session_keepalive.KeepaliveResult(
                    ok=True, marketplace="clipster", status="ok", auth=_ba
                ),
            )
            assert (
                _profile_auth.extract_marketplace_auth(
                    env.cfg,
                    "clipster",
                    host_suffix="clipster.com",
                    cookie_names=("session_token",),
                    probe_url="https://www.clipster.com/discover",
                )
                is None
            )

    def test_hydration_kwargs_pass_headless_true_and_attempt_google_oauth_false(self, make_env, monkeypatch):
        """Survivor #2: spy on hydration kwargs -> MUST pass headless=True AND attempt_google_oauth=False + all params."""
        env = make_env()
        pdir = Path(connections.profile_dir_for(env.cfg, "clipster"))
        (pdir / "Default").mkdir(parents=True, exist_ok=True)

        captured: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        sentinel_opener = object()
        returned_auth = {"session_token": "hydrated-ok"}

        def spy_refresh(*args, **kwargs):
            captured.append((args, kwargs))
            return session_keepalive.KeepaliveResult(
                ok=True, marketplace="clipster", status="ok", auth=returned_auth
            )

        monkeypatch.setattr(session_keepalive, "refresh_marketplace_session", spy_refresh)
        res = _profile_auth.extract_marketplace_auth(
            env.cfg,
            "clipster",
            host_suffix="clipster.com",
            cookie_names=("session_token", "access_token"),
            probe_url="https://www.clipster.com/discover",
            hydrate_timeout_ms=4321,
            lock_timeout_s=2.5,
            opener=sentinel_opener,  # type: ignore[arg-type]
        )
        assert res == {"session_token": "hydrated-ok"}
        assert res is not returned_auth  # returned as fresh dict copy
        assert len(captured) == 1
        args, kwargs = captured[0]
        assert args == ("clipster", pdir)
        assert kwargs["cfg"] is env.cfg
        assert kwargs["headless"] is True
        assert kwargs["attempt_google_oauth"] is False
        assert kwargs["hydrate_timeout_ms"] == 4321
        assert kwargs["lock_timeout_s"] == 2.5
        assert kwargs["opener"] is sentinel_opener
        assert kwargs["host_suffix"] == "clipster.com"
        assert kwargs["cookie_names"] == ("session_token", "access_token")
        assert kwargs["probe_url"] == "https://www.clipster.com/discover"

    def test_fast_path_returns_sqlite_cookie_without_calling_hydration(self, make_env, monkeypatch):
        """Survivor #3: when SQLite already has a valid cookie, return fast WITHOUT calling hydration."""
        env = make_env()
        pdir = Path(connections.profile_dir_for(env.cfg, "clipster"))
        future_us = int((1_700_000_000.0 + _profile_auth._CHROME_EPOCH_OFFSET_S + 3600) * 1_000_000)
        monkeypatch.setattr(_profile_auth.time, "time", lambda: 1_700_000_000.0)
        _create_cookies_db(
            pdir / "Default" / "Network" / "Cookies",
            [(".clipster.com", "session_token", "fast-sqlite-tok", b"", 100, future_us)],
        )

        hydration_called = False

        def forbid_refresh(*_a, **_k):
            nonlocal hydration_called
            hydration_called = True
            raise AssertionError("Hydration must NOT be called when valid SQLite cookie exists")

        monkeypatch.setattr(session_keepalive, "refresh_marketplace_session", forbid_refresh)

        # Pass two cookie names where only the second is present -> verifies `any(cookies.get(n) for n in cookie_names)`
        auth = _profile_auth.extract_marketplace_auth(
            env.cfg,
            "clipster",
            host_suffix="clipster.com",
            cookie_names=("missing_name", "session_token"),
            probe_url="https://www.clipster.com/discover",
        )
        assert auth == {"session_token": "fast-sqlite-tok"}
        assert hydration_called is False


class TestWindowsDpapiDecryption:
    def _install_fake_dpapi_and_aesgcm(
        self,
        monkeypatch,
        *,
        unprotect_ok: bool = True,
        master_key: bytes = b"0123456789abcdef0123456789abcdef",
        decrypt_return: bytes = b"decrypted-cookie",
    ) -> dict[str, Any]:
        """Install fake ctypes.windll and cryptography AESGCM to exercise every Windows DPAPI branch."""
        trace: dict[str, Any] = {
            "in_bytes": None,
            "local_free_called": False,
            "aes_key": None,
            "aes_nonce": None,
            "aes_ct": None,
            "aes_aad": "UNSET",
        }
        # Keep buffer alive for ctypes.string_at
        key_buf = ctypes.create_string_buffer(master_key, len(master_key))

        class _Crypt32:
            @staticmethod
            def CryptUnprotectData(p_in, _desc, _ent, _res, _prompt, _flags, p_out):
                in_struct = p_in._obj
                trace["in_bytes"] = ctypes.string_at(in_struct.pbData, in_struct.cbData)
                if not unprotect_ok:
                    return 0
                out_struct = p_out._obj
                out_struct.cbData = len(master_key)
                out_struct.pbData = ctypes.cast(key_buf, ctypes.POINTER(ctypes.c_char))
                return 1

        class _Kernel32:
            @staticmethod
            def LocalFree(_ptr):
                trace["local_free_called"] = True
                return 0

        fake_windll = types.SimpleNamespace(crypt32=_Crypt32(), kernel32=_Kernel32())
        monkeypatch.setattr(_profile_auth.os, "name", "nt")
        monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)

        class _FakeAESGCM:
            def __init__(self, key: bytes) -> None:
                trace["aes_key"] = key

            def decrypt(self, nonce: bytes, ct: bytes, aad: Any) -> bytes:
                trace["aes_nonce"] = nonce
                trace["aes_ct"] = ct
                trace["aes_aad"] = aad
                return decrypt_return

        crypto_mod = types.ModuleType("cryptography")
        hazmat_mod = types.ModuleType("cryptography.hazmat")
        prim_mod = types.ModuleType("cryptography.hazmat.primitives")
        ciphers_mod = types.ModuleType("cryptography.hazmat.primitives.ciphers")
        aead_mod = types.ModuleType("cryptography.hazmat.primitives.ciphers.aead")
        aead_mod.AESGCM = _FakeAESGCM  # type: ignore[attr-defined]
        for name, mod in (
            ("cryptography", crypto_mod),
            ("cryptography.hazmat", hazmat_mod),
            ("cryptography.hazmat.primitives", prim_mod),
            ("cryptography.hazmat.primitives.ciphers", ciphers_mod),
            ("cryptography.hazmat.primitives.ciphers.aead", aead_mod),
        ):
            monkeypatch.setitem(sys.modules, name, mod)
        return trace

    def test_non_windows_empty_missing_and_bad_local_state_return_none(self, tmp_path, monkeypatch):
        ls = tmp_path / "Local State"
        ls.write_text('{"os_crypt":{"encrypted_key":"RFBBUElrZXk="}}', encoding="utf-8")

        # Non-Windows returns None immediately
        monkeypatch.setattr(_profile_auth.os, "name", "posix")
        assert _profile_auth._try_decrypt_windows_dpapi(b"v10" + b"x" * 20, ls) is None

        # On Windows: empty encrypted_value or missing Local State -> None
        monkeypatch.setattr(_profile_auth.os, "name", "nt")
        assert _profile_auth._try_decrypt_windows_dpapi(b"", ls) is None
        assert _profile_auth._try_decrypt_windows_dpapi(b"v10" + b"x" * 20, tmp_path / "missing") is None

        # Bad JSON -> None
        ls.write_text("{broken json", encoding="utf-8")
        assert _profile_auth._try_decrypt_windows_dpapi(b"v10" + b"x" * 20, ls) is None

        # Missing os_crypt / empty encrypted_key -> None
        ls.write_text('{"os_crypt":{}}', encoding="utf-8")
        assert _profile_auth._try_decrypt_windows_dpapi(b"v10" + b"x" * 20, ls) is None

    def test_v10_v11_v20_aesgcm_paths_and_dpapi_prefix_stripping(self, tmp_path, monkeypatch):
        ls = tmp_path / "Local State"
        raw_blob = b"DPAPIwrapped_master_key"
        ls.write_text(
            json.dumps({"os_crypt": {"encrypted_key": base64.b64encode(raw_blob).decode("ascii")}}),
            encoding="utf-8",
        )
        nonce = b"123456789012"  # 12 bytes
        ct = b"CIPHERTEXT_PAYLOAD"

        # v10 success: DPAPI prefix stripped, AESGCM receives master_key, nonce[3:15], ct[15:], None
        trace = self._install_fake_dpapi_and_aesgcm(
            monkeypatch, master_key=b"M" * 32, decrypt_return=b"  cookie-v10-val  "
        )
        out_v10 = _profile_auth._try_decrypt_windows_dpapi(b"v10" + nonce + ct, ls)
        assert out_v10 == "cookie-v10-val"
        assert trace["in_bytes"] == b"wrapped_master_key"
        assert trace["local_free_called"] is True
        assert trace["aes_key"] == b"M" * 32
        assert trace["aes_nonce"] == nonce
        assert trace["aes_ct"] == ct
        assert trace["aes_aad"] is None

        # v11 success
        self._install_fake_dpapi_and_aesgcm(monkeypatch, decrypt_return=b"cookie-v11-val")
        assert _profile_auth._try_decrypt_windows_dpapi(b"v11" + nonce + ct, ls) == "cookie-v11-val"

        # v20 strips 32-byte domain hash when len(pt) > 32
        domain_hash = b"H" * 32
        self._install_fake_dpapi_and_aesgcm(monkeypatch, decrypt_return=domain_hash + b"v20-real-cookie")
        assert _profile_auth._try_decrypt_windows_dpapi(b"v20" + nonce + ct, ls) == "v20-real-cookie"

        # v20 with len(pt) == 32 (not > 32) keeps full plaintext
        short_pt = b"A" * 32
        self._install_fake_dpapi_and_aesgcm(monkeypatch, decrypt_return=short_pt)
        assert _profile_auth._try_decrypt_windows_dpapi(b"v20" + nonce + ct, ls) == "A" * 32

        # Whitespace-only decrypted plaintext -> None
        self._install_fake_dpapi_and_aesgcm(monkeypatch, decrypt_return=b"   ")
        assert _profile_auth._try_decrypt_windows_dpapi(b"v10" + nonce + ct, ls) is None

        # Unknown prefix (not v10/v11/v20) -> None
        self._install_fake_dpapi_and_aesgcm(monkeypatch, decrypt_return=b"ignored")
        assert _profile_auth._try_decrypt_windows_dpapi(b"v99" + nonce + ct, ls) is None

        # CryptUnprotectData returns 0 -> None
        trace_fail = self._install_fake_dpapi_and_aesgcm(monkeypatch, unprotect_ok=False)
        assert _profile_auth._try_decrypt_windows_dpapi(b"v10" + nonce + ct, ls) is None
        assert trace_fail["local_free_called"] is False


class TestJsonApiAdapter:
    def test_init_full_url_and_set_bearer(self):
        orig_headers = {"X-Init": "1"}
        adapter = _profile_auth.JsonApiAdapter(object(), "https://api.example.com///", default_headers=orig_headers)
        # Mutating caller's dict must not affect adapter
        orig_headers["X-Init"] = "mutated"
        assert adapter._headers == {"X-Init": "1"}

        assert adapter._full_url("/v1/campaigns") == "https://api.example.com/v1/campaigns"
        assert adapter._full_url("v1/campaigns") == "https://api.example.com/v1/campaigns"
        assert adapter._full_url("https://other.host/path") == "https://other.host/path"
        assert adapter._full_url("http://other.host/path") == "http://other.host/path"

        adapter.set_bearer("secret-jwt")
        assert adapter._headers["Authorization"] == "Bearer secret-jwt"

    def test_httpx_client_200_json_headers_and_non_json_error(self):
        seen_requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append(request)
            if request.url.path == "/v1/submit":
                return httpx.Response(201, json={"ok": True, "echo": json.loads(request.content)})
            if request.url.path == "/v1/error":
                return httpx.Response(502, text="Bad Gateway")
            return httpx.Response(200, json={"items": [1, 2]})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            adapter = _profile_auth.JsonApiAdapter(
                client, "https://api.clipster.test/", default_headers={"X-Client": "autoclip"}
            )
            adapter.set_bearer("tok-abc")

            status, body = adapter.request_json(
                "POST",
                "/v1/submit",
                json_body={"url": "https://youtu.be/1"},
                headers={"X-Extra": "yes", "Accept": "application/vnd.custom+json"},
            )
            assert status == 201
            assert body == {"ok": True, "echo": {"url": "https://youtu.be/1"}}
            req = seen_requests[0]
            assert req.headers["authorization"] == "Bearer tok-abc"
            assert req.headers["x-client"] == "autoclip"
            assert req.headers["x-extra"] == "yes"
            assert req.headers["accept"] == "application/vnd.custom+json"

            # GET with default Accept header & no json_body
            st_get, body_get = adapter.request_json("GET", "v1/list")
            assert st_get == 200 and body_get == {"items": [1, 2]}
            assert seen_requests[1].headers["accept"] == "application/json"

            # Non-JSON error response falls back to response text
            st_err, body_err = adapter.request_json("GET", "/v1/error")
            assert st_err == 502 and body_err == "Bad Gateway"

    def test_duck_typed_clients_missing_method_and_response_shapes(self):
        # Missing HTTP method raises RuntimeError
        adapter_empty = _profile_auth.JsonApiAdapter(object(), "https://api.test")
        with pytest.raises(RuntimeError, match="patch"):
            adapter_empty.request_json("PATCH", "/x")

        # Duck-typed client accepting headers and returning (status, body) tuple
        calls_hdr: list[tuple[str, dict[str, str], Any]] = []

        class HeaderClient:
            def post(self, url, *, headers=None, json=None):
                calls_hdr.append((url, headers, json))
                return 202, {"queued": True}

        a1 = _profile_auth.JsonApiAdapter(HeaderClient(), "https://api.test")
        a1.set_bearer("b1")
        assert a1.request_json("POST", "/jobs", json_body={"a": 1}) == (202, {"queued": True})
        assert calls_hdr[0][0] == "https://api.test/jobs"
        assert calls_hdr[0][1]["Authorization"] == "Bearer b1"
        assert calls_hdr[0][1]["Accept"] == "application/json"
        assert calls_hdr[0][2] == {"a": 1}

        # Duck-typed client rejecting `headers` (TypeError) AND KeyError on full URL -> falls back to path_or_url
        class PathOnlyClient:
            def get(self, url_or_path):
                if url_or_path.startswith("https://"):
                    raise KeyError(url_or_path)
                return {"raw_path": url_or_path}

        a2 = _profile_auth.JsonApiAdapter(PathOnlyClient(), "https://api.test")
        assert a2.request_json("GET", "/only-path") == (200, {"raw_path": "/only-path"})

        # Duck-typed client returning object with status_code whose .json() raises and has no .text
        class NoTextResp:
            status_code = 500

            def json(self):
                raise ValueError("not json")

        class RespClient:
            def get(self, _url, **_kw):
                return NoTextResp()

        a3 = _profile_auth.JsonApiAdapter(RespClient(), "https://api.test")
        assert a3.request_json("GET", "/boom") == (500, "")


# ===========================================================================
# ROUND 2 HARDENING: Deep branch & boundary killers for pacing.py
# ===========================================================================


class TestPacingRound2Killers:
    def test_window_24_00_modulo_and_warmup_end_day_and_age_days(self):
        d = date(2026, 11, 10)
        # 24 % 24 == 0 whereas 24 % 25 == 24 (ValueError)
        ws1, we1 = pacing._window("24:00-12:00", d)
        assert ws1 == datetime(2026, 11, 10, 0, 0) and we1 == datetime(2026, 11, 10, 12, 0)
        ws2, we2 = pacing._window("09:00-24:00", d)
        assert ws2 == datetime(2026, 11, 10, 9, 0) and we2 == datetime(2026, 11, 11, 0, 0)

        assert pacing._warmup_end_day(_make_account(platform="tiktok")) == pacing.WARMUP_END_DAY
        assert pacing._warmup_end_day(_make_account(platform="youtube")) == pacing.YT_WARMUP_END_DAY
        assert pacing._age_days(datetime(2026, 11, 1, 15, 30), date(2026, 11, 6)) == 5

    def test_block_state_and_resumed_times_defaults_dict_rows_and_tiebreak(self, make_env):
        env = make_env()
        t_ev = at(5, 10)
        env.conn.execute(
            "INSERT INTO account_events(account_id, kind, ts, detail) VALUES (?,?,?,?)",
            ("yt1", "challenge", iso(t_ev), "block"),
        )
        env.conn.commit()

        # cfg without .account and without block_hours -> defaults to 48.0h and keeps half_end
        bare_cfg = types.SimpleNamespace(settings={"timezone": "UTC"})
        stop, half = pacing.block_state(env.conn, bare_cfg, "yt1")
        assert stop == datetime(2026, 11, 8, 10, 0)
        assert half == stop + timedelta(days=db.HALF_VOLUME_DAYS)

        # cfg with block_hours=0 -> falls back to 48.0h (not 49.0h)
        zero_cfg = types.SimpleNamespace(settings={"timezone": "UTC"}, block_hours=0)
        stop0, _ = pacing.block_state(env.conn, zero_cfg, "yt1")
        assert stop0 == datetime(2026, 11, 8, 10, 0)
        assert pacing._resumed_times(env.conn, "yt1", timezone.utc, None) == [datetime(2026, 11, 8, 10, 0)]
        assert pacing._resumed_times(env.conn, "yt1", timezone.utc, zero_cfg) == [datetime(2026, 11, 8, 10, 0)]

        # Fake connection returning dict rows AND identical timestamps with resumed BEFORE challenge
        # Insertion order: row 0 = resumed, row 1 = challenge at same ts.
        # Sorting by (t_utc, idx) keeps resumed first -> challenge sees next_resume=None -> emits both t and t+48h.
        # Sorting by (t_utc, kind) would put challenge ('c') before resumed ('r') -> suppresses t+48h!
        same_ts = "2026-11-06T10:00:00Z"

        class _DictConn:
            def execute(self, _sql, _params):
                return types.SimpleNamespace(
                    fetchall=lambda: [
                        {"ts": same_ts, "kind": "resumed"},
                        {"ts": same_ts, "kind": "challenge"},
                    ]
                )

        rtimes = pacing._resumed_times(_DictConn(), "ig1", timezone.utc, None)  # type: ignore[arg-type]
        assert rtimes == [datetime(2026, 11, 6, 10, 0), datetime(2026, 11, 8, 10, 0)]

    def test_ig_posting_days_overnight_window_boundary_and_overrides(self, make_env):
        env = make_env()
        # Account with created_at as datetime and overnight window 22:00-04:00
        d = date(2026, 11, 10)
        overnight_ig = _make_account(
            account_id="ig_night",
            platform="instagram",
            created_at=datetime(2026, 11, 1, 8, 0),
            active_hours="22:00-04:00",
        )
        posts = [datetime(2026, 11, 5, 10, 0), datetime(2026, 11, 6, 10, 0)]
        # Resume at d+1 02:00 is INSIDE overnight window ending d+1 04:00 -> resets posting days to 0
        assert (
            pacing._ig_posting_days(
                env.conn,
                overnight_ig,
                d,
                timezone.utc,
                post_times=posts,
                resumed_times=[datetime(2026, 11, 11, 2, 0)],
            )
            == 0
        )
        # Resume at exact end_of_d (d+1 04:00) is NOT < end_of_d -> does NOT reset (kills <=)
        assert (
            pacing._ig_posting_days(
                env.conn,
                overnight_ig,
                d,
                timezone.utc,
                post_times=posts,
                resumed_times=[datetime(2026, 11, 11, 4, 0)],
            )
            == 2
        )

        # Normal daytime window 09:00-23:00: end_of_d is midnight d+1 00:00 (max of midnight and 23:00)
        day_ig = types.SimpleNamespace(id="ig_bare", platform="instagram", created_at=date(2026, 11, 1))
        # Resume at d 23:30 (< d+1 00:00) resets to 0; resume at d+1 00:00 does NOT reset
        assert (
            pacing._ig_posting_days(
                env.conn, day_ig, d, timezone.utc, post_times=posts, resumed_times=[datetime(2026, 11, 10, 23, 30)]
            )
            == 0
        )
        assert (
            pacing._ig_posting_days(
                env.conn, day_ig, d, timezone.utc, post_times=posts, resumed_times=[datetime(2026, 11, 11, 0, 0)]
            )
            == 2
        )

        # Timezone sensitivity: resume at 2026-11-11 02:00 UTC is 2026-11-10 18:00 in America/Los_Angeles (< d+1 00:00 LA!)
        env.conn.execute(
            "INSERT INTO account_events(account_id, kind, ts, detail) VALUES (?,?,?,?)",
            ("ig_tz", "resumed", "2026-11-11T02:00:00Z", "tz-test"),
        )
        env.conn.commit()
        tz_ig = _make_account(account_id="ig_tz", platform="instagram", created_at=date(2026, 11, 1))
        la = ZoneInfo("America/Los_Angeles")
        assert pacing._ig_posting_days(env.conn, tz_ig, d, la, post_times=posts) == 0
        assert pacing._ig_posting_days(env.conn, tz_ig, d, timezone.utc, post_times=posts) == 2

    def test_daily_cap_minimal_account_and_explicit_tz(self, make_env):
        env = make_env()
        # Account missing warmup_until and caps attributes
        bare = types.SimpleNamespace(id="bare1", platform="tiktok", created_at=date(2026, 11, 1))
        assert pacing.daily_cap(bare, date(2026, 11, 15)) == 3
        assert pacing.account_gap_minutes(bare) == 180.0

        # Explicit tz overrides cfg's UTC timezone in daily_cap for IG posting_days lookup
        # Seed 4 posts on Nov 5 01:00 UTC, Nov 6 01:00 UTC, Nov 7 01:00 UTC, Nov 8 01:00 UTC.
        # In UTC, on d=Nov 8, only Nov 5, 6, 7 are < Nov 8 (3 days -> cap=1).
        # In America/Los_Angeles (UTC-8), those 4 posts are on Nov 4, 5, 6, 7 (< Nov 8 -> 4 days -> cap=2!).
        for day_num in (5, 6, 7, 8):
            env.seed.post("ig1", datetime(2026, 11, day_num, 1, 0, tzinfo=timezone.utc))
        ig1 = env.cfg.account("ig1")
        la = ZoneInfo("America/Los_Angeles")
        assert pacing.daily_cap(ig1, date(2026, 11, 8), env.conn, env.cfg, tz=timezone.utc) == 1
        assert pacing.daily_cap(ig1, date(2026, 11, 8), env.conn, env.cfg, tz=la) == 2

    def test_spread_default_unanchored_shrink_2_to_1_and_room_formula(self):
        start = datetime(2026, 11, 10, 9, 0)
        end = datetime(2026, 11, 10, 22, 0)
        gap = timedelta(hours=3)

        # Default anchored=False -> unanchored single slot with frac=1.0 reaches `end`
        assert pacing._spread(1, start, end, gap, _FixedUniformRng(1.0)) == [end]

        # r=2 in 1h window (< 3h gap) MUST shrink to r=1 (kills r > 2)
        shrunk = pacing._spread(2, start, start + timedelta(hours=1), gap, _FixedUniformRng(0.5))
        assert len(shrunk) == 1

        # Verify `room = end - (r - 1 - i) * gap` (kills `r - 1 + i`):
        # For r=3, start=09:00, end=22:00, gap=3h:
        # i=0 draws 0.0 -> 09:00; i=1 draws 1.0 -> lo=12:00, hi=min(19:00, 16:00)=16:00 (with r-1+i room=13:00!)
        seq = iter([0.0, 1.0, 1.0])

        class _SeqRng:
            def uniform(self, a: float, b: float) -> float:
                return a + next(seq) * (b - a)

        out = pacing._spread(3, start, end, gap, _SeqRng(), anchored=False)  # type: ignore[arg-type]
        assert out[0] == datetime(2026, 11, 10, 9, 0)
        assert out[1] == datetime(2026, 11, 10, 16, 0)
        assert out[2] == datetime(2026, 11, 10, 22, 0)

    def test_day_plan_exact_boundaries_late_anchored_gap_and_half(self, make_env, monkeypatch):
        env = make_env(
            [
                {
                    "id": "tt1",
                    "platform": "tiktok",
                    "niche": "x",
                    "created_at": iso(CREATED),
                    "active_hours": "06:00-23:00",
                    "caps": {"min_gap_minutes": 300},  # 5h gap
                }
            ]
        )
        acct = env.cfg.account("tt1")

        # 1. Exact boundary: now_local == ws + PLAN_LATE_START (07:00) is NOT late (kills >= and ws - PLAN_LATE_START)
        monkeypatch.setattr(pacing.random, "SystemRandom", lambda: _FixedUniformRng(0.0))
        d1 = date(2026, 11, 12)
        slots_ontime = pacing.day_plan(env.conn, env.cfg, acct, d1, datetime(2026, 11, 12, 7, 0), [])
        assert slots_ontime is not None
        # Not late + frac=0.0 => slots[0] == ws (06:00), NOT now_local (07:00)!
        assert slots_ontime[0] == datetime(2026, 11, 12, 6, 0)
        # Custom 5h gap from account_gap_minutes(acct) enforced
        assert slots_ontime[1] - slots_ontime[0] >= timedelta(hours=5)

        # 2. Late start anchored=True with frac=1.0: slots[1] capped at base + gap + MAX_EXTRA_GAP (not end=22:00)
        monkeypatch.setattr(pacing.random, "SystemRandom", lambda: _FixedUniformRng(1.0))
        d2 = date(2026, 11, 13)
        # Use 3h gap account on wide window 06:00-23:00 so end=22:00 > 08:00 + 3h + 4h = 15:00
        wide_acct = _make_account(account_id="tt_wide", platform="tiktok", created_at=CREATED.date(), active_hours="06:00-23:00")
        slots_late = pacing.day_plan(env.conn, env.cfg, wide_acct, d2, datetime(2026, 11, 13, 8, 0), [])
        assert slots_late is not None and len(slots_late) == 3
        assert slots_late[0] == datetime(2026, 11, 13, 8, 0)
        # Anchored=True: slots[1] <= 08:00 + 3h + 4h = 15:00 (unanchored would push to 22:00 - 3h = 19:00)
        assert slots_late[1] == datetime(2026, 11, 13, 15, 0)

        # 3. Non-late with k=1 (done_today=[06:30]), frac=1.0 -> anchored=True caps slots[1] at 06:30 + 3h + 4h = 13:30
        d3 = date(2026, 11, 14)
        slots_k1 = pacing.day_plan(
            env.conn, env.cfg, wide_acct, d3, datetime(2026, 11, 14, 6, 45), [datetime(2026, 11, 14, 6, 30)]
        )
        assert slots_k1 is not None and len(slots_k1) == 3
        assert slots_k1[1] == datetime(2026, 11, 14, 13, 30)

        # 4. Exact half_until boundary: ws == half_until -> NOT half volume (kills ws <= half_until)
        # Block at Nov 10 06:00 with block_hours=24 -> stop_end = Nov 11 06:00 -> half_until = Nov 11 + HALF_VOLUME_DAYS at 06:00
        env.cfg.block_hours = 24.0
        env.conn.execute(
            "INSERT INTO account_events(account_id, kind, ts, detail) VALUES (?,?,?,?)",
            ("tt1", "challenge", "2026-11-10T06:00:00Z", "half-boundary"),
        )
        env.conn.commit()
        half_end_date = date(2026, 11, 11) + timedelta(days=db.HALF_VOLUME_DAYS)
        # On half_end_date, ws == 06:00 == half_until => half MUST be False => cap=3 => len(plan)==3 with frac=1.0
        slots_after_half = pacing.day_plan(
            env.conn, env.cfg, acct, half_end_date, datetime.combine(half_end_date, datetime.min.time()) + timedelta(hours=6), []
        )
        assert slots_after_half is not None and len(slots_after_half) >= 2
        # One day earlier, ws < half_until => half MUST be True => cap=1 => len(plan)==1
        prev_day = half_end_date - timedelta(days=1)
        slots_during_half = pacing.day_plan(
            env.conn, env.cfg, acct, prev_day, datetime.combine(prev_day, datetime.min.time()) + timedelta(hours=6), []
        )
        assert slots_during_half is not None and len(slots_during_half) == 1

    def test_plan_allows_exact_window_edges_and_none_plan(self, make_env):
        env = make_env(
            [
                {
                    "id": "ig1",
                    "platform": "instagram",
                    "niche": "a",
                    "created_at": iso(CREATED),
                    "active_hours": "09:00-23:00",
                }
            ]
        )
        # cfg without .account -> True
        assert pacing.plan_allows(env.conn, types.SimpleNamespace(settings={}), "ig1", at(5, 12)) is True
        # Day 0 (cap==0 -> day_plan returns None) -> plan_allows MUST return True
        assert pacing.plan_allows(env.conn, env.cfg, "ig1", at(0, 12)) is True

        d = at(5, 0).date()
        ws = datetime(d.year, d.month, d.day, 9, 0)
        we = datetime(d.year, d.month, d.day, 23, 0)
        db.kv_set(
            env.conn,
            f"pacing:plan:ig1:{d.isoformat()}",
            json.dumps({"n": 1, "slots": [(ws + timedelta(hours=5)).isoformat()]}),
        )
        # Exact ws boundary is INSIDE window (before 14:00 slot) -> False (kills ws < t0)
        assert pacing.plan_allows(env.conn, env.cfg, "ig1", ws.replace(tzinfo=timezone.utc)) is False

        # Post at exact ws counts toward done -> at exact we (inside window) k == len(plan) -> False (kills t0 < we & ws < t)
        env.seed.post("ig1", ws.replace(tzinfo=timezone.utc))
        assert pacing.plan_allows(env.conn, env.cfg, "ig1", we.replace(tzinfo=timezone.utc)) is False

        # Post at exact we counts toward done as well (kills t < we)
        d2 = at(6, 0).date()
        ws2 = datetime(d2.year, d2.month, d2.day, 9, 0)
        we2 = datetime(d2.year, d2.month, d2.day, 23, 0)
        db.kv_set(
            env.conn,
            f"pacing:plan:ig1:{d2.isoformat()}",
            json.dumps({"n": 1, "slots": [ws2.isoformat()]}),
        )
        env.seed.post("ig1", we2.replace(tzinfo=timezone.utc))
        assert pacing.plan_allows(env.conn, env.cfg, "ig1", we2.replace(tzinfo=timezone.utc)) is False

    def test_explain_next_slot_and_next_slot_round2_killers(self, make_env):
        env = make_env(
            [
                {
                    "id": "ig1",
                    "platform": "tiktok",
                    "niche": "a",
                    "created_at": iso(CREATED),
                    "active_hours": "09:00-23:00",
                    "caps": {"min_gap_minutes": 300},
                },
                {
                    "id": "ig2",
                    "platform": "instagram",
                    "niche": "b",
                    "created_at": iso(CREATED),
                    "active_hours": "09:00-23:00",
                },
            ]
        )
        # cfg without .account -> unknown account
        assert pacing.explain_next_slot(env.conn, types.SimpleNamespace(), "ig1", at(5, 12)) == (None, "unknown account")

        # Exact reason strings for no created_at, active default True, 3h/5h account spacing, 15m machine spacing, block stop
        bare_active_acct = types.SimpleNamespace(
            id="bare_a", platform="instagram", created_at=CREATED.date(), active_hours="09:00-23:00", caps=None
        )
        bare_cfg = types.SimpleNamespace(
            settings={"timezone": "America/Los_Angeles"},
            account=lambda aid: bare_active_acct if aid == "bare_a" else None,
        )
        # Without min_gap_between_posts_min on cfg -> default 15.0m; tz=America/Los_Angeles
        s_la, why_la = pacing.explain_next_slot(env.conn, bare_cfg, "bare_a", datetime(2026, 11, 6, 18, 0, tzinfo=timezone.utc))
        assert s_la is not None and s_la.tzinfo == ZoneInfo("America/Los_Angeles") and why_la == "now"

        # next_slot MUST return UTC aware even when cfg timezone is America/Los_Angeles
        ns = pacing.next_slot(env.conn, bare_cfg, "bare_a", datetime(2026, 11, 6, 18, 0, tzinfo=timezone.utc))
        assert ns is not None and ns.tzinfo is timezone.utc

        # Seed post on ig2 5 min ago with cfg missing min_gap_between_posts_min -> default 15.0m exact check
        env.seed.post("ig2", at(5, 11, 55))
        db.kv_set(env.conn, "pacing:jitter:bare_a:all:2026-11-06T11:55:00", "15.0")
        bare_utc_cfg = types.SimpleNamespace(
            settings={"timezone": "UTC"},
            account=lambda aid: bare_active_acct if aid == "bare_a" else None,
        )
        s_15, why_15 = pacing.explain_next_slot(env.conn, bare_utc_cfg, "bare_a", at(5, 12, 0))
        assert s_15 == at(5, 12, 10) + timedelta(seconds=15)
        assert why_15 == "15 min machine spacing"

        # Custom min_gap_between_posts_min = 30.0 respected
        bare_utc_cfg.min_gap_between_posts_min = 30.0
        s_30, _ = pacing.explain_next_slot(env.conn, bare_utc_cfg, "bare_a", at(5, 12, 0))
        assert s_30 >= at(5, 12, 25)

        # Jittered bound already passed (jittered <= t0) -> reason resets to "now"
        s_passed, why_passed = pacing.explain_next_slot(
            env.conn, bare_utc_cfg, "bare_a", at(5, 12, 26)
        )
        assert why_passed == "now" and s_passed == at(5, 12, 26)

        # Account spacing uses account_gap_minutes(account) = 300m (5h) & exact reason string
        env.seed.post("ig1", at(6, 10, 0))
        s_acct, why_acct = pacing.explain_next_slot(env.conn, env.cfg, "ig1", at(6, 11, 0))
        assert why_acct == "3 h account spacing"
        assert s_acct is not None and s_acct >= at(6, 15, 0)

        # Block stop reason exact check + IG ramp reset after block_hours=24
        env.cfg.block_hours = 24.0
        env.conn.execute(
            "INSERT INTO account_events(account_id, kind, ts, detail) VALUES (?,?,?,?)",
            ("ig2", "challenge", iso(at(8, 12, 0)), "blk"),
        )
        env.conn.commit()
        s_blk, why_blk = pacing.explain_next_slot(env.conn, env.cfg, "ig2", at(8, 13, 0))
        assert why_blk == "blocked (48 h stop)"
        assert s_blk is not None and s_blk >= at(9, 12, 0)


# ===========================================================================
# ROUND 2 HARDENING: Deep branch & boundary killers for _profile_auth.py
# ===========================================================================


class TestProfileAuthRound2Killers:
    def test_open_cookie_db_readonly_default_arg_is_immutable_false(self, tmp_path):
        db_file = tmp_path / "Cookies"
        w = sqlite3.connect(str(db_file))
        try:
            w.execute("PRAGMA journal_mode=WAL")
            w.execute("PRAGMA wal_autocheckpoint=0")
            w.execute("CREATE TABLE t(v TEXT)")
            w.execute("INSERT INTO t VALUES ('base')")
            w.commit()
            w.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            w.execute("INSERT INTO t VALUES ('wal')")
            w.commit()
            # Call WITHOUT immutable kwarg -> default MUST be False (sees WAL row)
            conn = _profile_auth._open_cookie_db_readonly(db_file)
            try:
                assert conn.execute("SELECT v FROM t ORDER BY v").fetchall() == [("base",), ("wal",)]
            finally:
                conn.close()
        finally:
            w.close()

    def test_copy_cookie_files_readonly_continues_when_first_rel_path_missing(self, tmp_path):
        """Only the last _COOKIE_REL_PATHS entry ('Cookies') exists -> loop MUST continue (kills break)."""
        profile = tmp_path / "only_root_cookies"
        profile.mkdir()
        (profile / "Cookies").write_bytes(b"root-cookies-db")
        tmp_dir, copied = _profile_auth._copy_cookie_files_readonly(profile)
        try:
            assert len(copied) == 1
            assert copied[0].name == "Cookies"
            assert copied[0].read_bytes() == b"root-cookies-db"
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_read_cookie_sqlite_round2_fallback_local_state_locked_second_db_and_edges(self, tmp_path, monkeypatch):
        fixed_epoch = 1_700_000_000.0
        monkeypatch.setattr(_profile_auth.time, "time", lambda: fixed_epoch)
        future_us = int((fixed_epoch + _profile_auth._CHROME_EPOCH_OFFSET_S + 3600) * 1_000_000)

        profile = tmp_path / "multi_db_prof"
        (profile / "Local State").parent.mkdir(parents=True, exist_ok=True)
        (profile / "Local State").write_text('{"os_crypt":{"encrypted_key":"k"}}', encoding="utf-8")

        # DB 1 (Default/Network/Cookies): empty table (0 matching rows -> must CONTINUE to next DB, kills break!)
        _create_cookies_db(profile / "Default" / "Network" / "Cookies", [])
        # DB 2 (Default/Cookies): has duplicate cookie, expires_utc==1 (expired!), empty enc_val, valid enc_val
        _create_cookies_db(
            profile / "Default" / "Cookies",
            [
                (".clipster.com", "dup", "first-wins", b"", 900, future_us),
                (".clipster.com", "dup", "second-skipped", b"", 800, future_us),
                (".clipster.com", "after_dup", "must-still-be-read", b"", 700, future_us),
                (".clipster.com", "exp_one", "expired-1601", b"", 600, 1),
                (".clipster.com", "empty_enc", "", b"", 500, future_us),
                (".clipster.com", "real_enc", "", b"v10payload", 400, future_us),
            ],
        )

        # Simulate Local State failing to copy into tmp -> forces fallback to `profile_dir / "Local State"`!
        orig_try_copy = _profile_auth._try_copy_file

        def fail_local_state_and_second_db(src: Path, dst: Path) -> bool:
            if src.name == "Local State" or src == profile / "Default" / "Cookies":
                return False
            return orig_try_copy(src, dst)

        monkeypatch.setattr(_profile_auth, "_try_copy_file", fail_local_state_and_second_db)

        open_calls: list[tuple[str, bool]] = []
        orig_open = _profile_auth._open_cookie_db_readonly

        def spy_open(db_file: Path, *, immutable: bool = False):
            open_calls.append((db_file.name, immutable))
            return orig_open(db_file, immutable=immutable)

        monkeypatch.setattr(_profile_auth, "_open_cookie_db_readonly", spy_open)

        decrypt_calls: list[tuple[bytes, Path]] = []

        def spy_decrypt(enc: bytes, ls_path: Path) -> str | None:
            decrypt_calls.append((enc, ls_path))
            return "dec-ok" if enc == b"v10payload" else None

        monkeypatch.setattr(_profile_auth, "_try_decrypt_windows_dpapi", spy_decrypt)

        found = _profile_auth._read_cookie_sqlite(
            profile,
            "clipster.com",
            ("dup", "after_dup", "exp_one", "empty_enc", "real_enc"),
        )
        assert found == {
            "dup": "first-wins",
            "after_dup": "must-still-be-read",
            "real_enc": "dec-ok",
        }
        # Only `real_enc` (non-empty enc_val) called decrypt, NOT `empty_enc` (kills `or enc_val`)
        assert decrypt_calls == [(b"v10payload", profile / "Local State")]
        # Uncopied DB 2 (`Cookies`) MUST be attempted with immutable=True ONLY (kills attempts=(False,) & False-first!)
        assert open_calls == [("Default__Network__Cookies", False), ("Cookies", True)]

    @pytest.mark.parametrize("marker", ["Local State", "Cookies", "Network"])
    def test_extract_marketplace_auth_recognizes_each_profile_data_marker(self, make_env, monkeypatch, marker):
        env = make_env()
        pdir = Path(connections.profile_dir_for(env.cfg, "clipster"))
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / marker).write_text("x", encoding="utf-8")

        called = False

        def spy_refresh(*_a, **_k):
            nonlocal called
            called = True
            return session_keepalive.KeepaliveResult(
                ok=True, marketplace="clipster", status="ok", auth={"session_token": f"from-{marker}"}
            )

        monkeypatch.setattr(session_keepalive, "refresh_marketplace_session", spy_refresh)
        res = _profile_auth.extract_marketplace_auth(
            env.cfg,
            "clipster",
            host_suffix="clipster.com",
            cookie_names=("session_token",),
            probe_url="https://www.clipster.com/discover",
        )
        assert called is True
        assert res == {"session_token": f"from-{marker}"}

    def test_dpapi_round2_guards_flags_localfree_v20_len33_and_invalid_utf8(self, tmp_path, monkeypatch):
        ls = tmp_path / "Local State"
        ls.write_text(
            json.dumps({"os_crypt": {"encrypted_key": base64.b64encode(b"DPAPIkeydata").decode("ascii")}}),
            encoding="utf-8",
        )

        called = {"unprotect": 0, "flags": None, "freed_ptr": None}
        master = b"K" * 32
        key_buf = ctypes.create_string_buffer(master, len(master))

        class _Crypt32:
            @staticmethod
            def CryptUnprotectData(p_in, _d, _e, _r, _p, flags, p_out):
                called["unprotect"] += 1
                called["flags"] = flags
                out_struct = p_out._obj
                out_struct.cbData = len(master)
                out_struct.pbData = ctypes.cast(key_buf, ctypes.POINTER(ctypes.c_char))
                return 1

        class _Kernel32:
            @staticmethod
            def LocalFree(ptr):
                called["freed_ptr"] = ptr
                return 0

        monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(crypt32=_Crypt32(), kernel32=_Kernel32()), raising=False)

        decrypt_box = {"ret": b"H" * 32 + b"Z"}  # len == 33 for v20 (> 32, NOT > 33!)

        class _AES:
            def __init__(self, _k):
                pass

            def decrypt(self, _n, _ct, _aad):
                return decrypt_box["ret"]

        for name in (
            "cryptography",
            "cryptography.hazmat",
            "cryptography.hazmat.primitives",
            "cryptography.hazmat.primitives.ciphers",
        ):
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
        aead = types.ModuleType("cryptography.hazmat.primitives.ciphers.aead")
        aead.AESGCM = _AES  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.ciphers.aead", aead)

        # Guards MUST short-circuit BEFORE CryptUnprotectData is ever touched (kills `and` mutations)
        monkeypatch.setattr(_profile_auth.os, "name", "posix")
        assert _profile_auth._try_decrypt_windows_dpapi(b"v10" + b"0" * 20, ls) is None
        monkeypatch.setattr(_profile_auth.os, "name", "nt")
        assert _profile_auth._try_decrypt_windows_dpapi(b"", ls) is None
        assert _profile_auth._try_decrypt_windows_dpapi(b"v10" + b"0" * 20, tmp_path / "missing") is None
        assert called["unprotect"] == 0

        # v20 with len == 33 strips 32-byte hash -> returns "Z"; checks flags == 0 and LocalFree got non-None ptr
        out33 = _profile_auth._try_decrypt_windows_dpapi(b"v20" + b"N" * 12 + b"CT", ls)
        assert out33 == "Z"
        assert called["flags"] == 0
        assert called["freed_ptr"] is not None

        # Invalid UTF-8 bytes ignored via errors="ignore"
        decrypt_box["ret"] = b"\xff\xfevalid-tok"
        assert _profile_auth._try_decrypt_windows_dpapi(b"v10" + b"N" * 12 + b"CT", ls) == "valid-tok"

    def test_json_api_adapter_strip_x_and_duck_typed_json_kw_forwarding(self):
        # Kills rstrip("XX/XX") and lstrip("XX/XX")
        adapter = _profile_auth.JsonApiAdapter(object(), "https://api.example.com/X/")
        assert adapter._full_url("/X/items") == "https://api.example.com/X/X/items"

        # Duck-typed client rejecting `headers` (TypeError) MUST still receive `json=` kwarg on POST
        seen_no_hdr: list[tuple[str, Any]] = []

        class NoHeadersPostClient:
            def post(self, url, json=None):
                seen_no_hdr.append((url, json))
                return 201, {"echo": json}

        a1 = _profile_auth.JsonApiAdapter(NoHeadersPostClient(), "https://api.test")
        assert a1.request_json("POST", "/items", json_body={"n": 42}) == (201, {"echo": {"n": 42}})
        assert seen_no_hdr == [("https://api.test/items", {"n": 42})]

        # Duck-typed client raising KeyError on full URL MUST still receive `json=` kwarg on path fallback
        seen_path_fb: list[tuple[str, Any]] = []

        class KeyErrorPostClient:
            def post(self, url_or_path, json=None):
                if url_or_path.startswith("https://"):
                    raise KeyError(url_or_path)
                seen_path_fb.append((url_or_path, json))
                return 200, {"fallback": json}

        a2 = _profile_auth.JsonApiAdapter(KeyErrorPostClient(), "https://api.test")
        assert a2.request_json("POST", "/items", json_body={"m": 7}) == (200, {"fallback": {"m": 7}})
        assert seen_path_fb == [("/items", {"m": 7})]
