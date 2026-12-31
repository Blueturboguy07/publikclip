"""Zero-context adversarial test suite for autoclip (Phase 2A Mass Swarm).

Independently attacks the six behavioral contracts with boundary cases, fault injection,
concurrency torture, cross-repo pipeline compatibility checks, and Hypothesis property tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings as h_settings, strategies as st

from autoclip import clip as clipmod
from autoclip import clipsterbrief
from autoclip import config as cfgmod
from autoclip import db, janitor, loop, memberrules, niche as nichemod
from autoclip.config import Account, Config, iso, log_event, _append_jsonl_line
from autoclip.post import pacing
from autoclip.submit import _profile_auth
from autoclip.types import Campaign, ClipRecord, Source

# Make ~/publikclip-addon/pipeline importable for cross-repo adversarial check #5
_PIPELINE_DIR = Path.home() / "publikclip-addon" / "pipeline"
if _PIPELINE_DIR.is_dir() and str(_PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(_PIPELINE_DIR))


# ---------------------------------------------------------------------------
# Shared minimal fixtures (fresh, zero dependency on existing test files)
# ---------------------------------------------------------------------------

def _make_cfg(tmp_path: Path, accounts: list[Account], *, clip_buffer: int = 12,
              top_n_campaigns: int = 6, tz: str = "UTC") -> Config:
    home = tmp_path / "autoclip_home"
    home.mkdir(parents=True, exist_ok=True)
    return Config(
        home=home,
        data_dir=home,
        accounts=accounts,
        clip_buffer=clip_buffer,
        top_n_campaigns=top_n_campaigns,
        settings={"timezone": tz},
    )


def _make_account(
    tmp_path: Path,
    account_id: str,
    platform: str,
    *,
    niche: str = "",
    handle: str = "",
    created_at: date | datetime | None = date(2026, 12, 1),
    active_hours: str = "09:00-23:00",
    caps: dict[str, Any] | None = None,
    warmup_until: date | datetime | None = None,
    active: bool = True,
    only_campaigns: tuple[str, ...] = (),
) -> Account:
    pdir = tmp_path / "profiles" / account_id
    pdir.mkdir(parents=True, exist_ok=True)
    return Account(
        id=account_id,
        platform=platform,
        profile_dir=pdir,
        niche=niche,
        handle=handle or f"@{account_id}",
        created_at=created_at,  # type: ignore[arg-type]
        active_hours=active_hours,
        caps=dict(caps or {}),
        warmup_until=warmup_until,  # type: ignore[arg-type]
        active=active,
        only_campaigns=only_campaigns,
    )


def _insert_post(
    conn: sqlite3.Connection,
    *,
    clip_id: str,
    account_id: str,
    platform: str,
    status: str,
    posted_at: str | None = None,
    idempotency_key: str | None = None,
    error: str | None = None,
) -> int:
    key = idempotency_key or f"idem:{clip_id}:{account_id}:{status}:{posted_at or 'none'}:{time.monotonic_ns()}"
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at, error) "
        "VALUES(?,?,?,?,?,?,?)",
        (clip_id, account_id, platform, key, status, posted_at, error),
    )
    conn.commit()
    return int(cur.lastrowid)


def _make_clip_file(tmp_path: Path, name: str) -> str:
    p = tmp_path / "clips" / f"{name}.mp4"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 128)
    return str(p)


def _make_source_file(tmp_path: Path, name: str) -> str:
    p = tmp_path / "sources" / f"{name}.mp4"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"S" * 128)
    return str(p)


def _seed_ready_clip(
    conn: sqlite3.Connection,
    tmp_path: Path,
    *,
    clip_id: str,
    campaign_id: str,
    sha: str,
    idx: int,
    score: float = 80.0,
    best_platform: str = "",
) -> ClipRecord:
    mp4 = _make_clip_file(tmp_path, clip_id)
    # Distinct 16-hex-char phash far apart in Hamming distance
    phash = f"{(idx * 0x1111_0001_0001_0001) & ((1 << 64) - 1):016x}"
    rec = ClipRecord(
        id=clip_id,
        campaign_id=campaign_id,
        source_sha256=sha,
        path=mp4,
        duration_s=24.0,
        score=score,
        best_platform=best_platform,
        originality=["hook_overlay", "captions"],
        caption_preset="viral_gold",
        card_style="headline",
        phash=phash,
        caption_text=f"Clean highlight moment #{idx}",
        hashtags=["#clips", "#highlights", "#moments"],
        title=f"Moment #{idx}",
        hook_archetype="curiosity_gap",
        segments=[{"start": float(idx * 30), "end": float(idx * 30 + 24)}],
    )
    db.save_clip(conn, rec, status="ready")
    camp = db.get_campaign(conn, campaign_id)
    if camp is not None and camp.source == "clipster":
        ev_path = Path(mp4).with_suffix(".evidence.json")
        ev = {
            "clipster_brief_revision": clipsterbrief.revision(camp),
            "clip_sha256": hashlib.sha256(Path(mp4).read_bytes()).hexdigest(),
        }
        ev_path.write_text(json.dumps(ev), encoding="utf-8")
    return rec


def _make_6_account_fleet(tmp_path: Path) -> list[Account]:
    base_created = date(2026, 11, 1)
    return [
        _make_account(tmp_path, "yt_gaming", "youtube", niche="gaming", handle="@yt_gaming_clips", created_at=base_created),
        _make_account(tmp_path, "yt_music", "youtube", niche="music and podcasts", handle="@yt_music_clips", created_at=base_created),
        _make_account(tmp_path, "yt_extra2", "youtube", niche="gaming", handle="@yt_extra2_gg", created_at=base_created),
        _make_account(
            tmp_path,
            "yt_pebblo",
            "youtube",
            niche="gaming",
            handle="@yt_pebblo_fan",
            created_at=base_created,
            only_campaigns=("cr_pebblo",),
        ),
        _make_account(tmp_path, "ig_gaming", "instagram", niche="gaming", handle="@ig_gaming_reels", created_at=base_created),
        _make_account(tmp_path, "ig_music", "instagram", niche="music and podcasts", handle="@ig_music_reels", created_at=base_created),
    ]


# ===========================================================================
# 1. YOUTUBE VS INSTAGRAM PACING (autoclip.post.pacing)
# ===========================================================================

class TestPacingContract:
    def test_constants_contract(self) -> None:
        assert pacing.MIN_GAP_ACCOUNT_MIN == 180.0
        assert pacing.HARD_MAX_PER_DAY == 5
        assert pacing.NO_POST_DAYS == 3
        assert pacing.YT_NO_POST_DAYS == 0

    @pytest.mark.parametrize("created_factory", [
        lambda d: d,
        lambda d: datetime(d.year, d.month, d.day, 14, 30, 0),
        lambda d: datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc),
    ], ids=["date", "naive_dt", "utc_dt"])
    def test_instagram_ramp_days_0_to_steady(self, tmp_path: Path, created_factory) -> None:
        base = date(2026, 12, 1)
        acct = _make_account(tmp_path, "ig1", "instagram", created_at=created_factory(base))
        cfg = _make_cfg(tmp_path, [acct])
        conn = db.connect(cfg)
        try:
            # Days -1, 0, 1, 2 MUST be 0
            for age in (-2, -1, 0, 1, 2):
                d = base + timedelta(days=age)
                assert pacing.daily_cap(acct, d, conn, cfg) == 0, f"IG age={age} must have cap 0"

            # First 4 posting days (days 3, 4, 5, 6 with 1 post per day) -> cap == 1
            for idx in range(4):
                d = base + timedelta(days=3 + idx)
                assert pacing.daily_cap(acct, d, conn, cfg) == 1, f"IG posting_day={idx} must have cap 1"
                # Insert a failed_safe post on day d first — must NOT count as a posting day
                _insert_post(
                    conn,
                    clip_id=f"c_fail_{idx}",
                    account_id=acct.id,
                    platform="instagram",
                    status="failed_safe",
                    posted_at=datetime(d.year, d.month, d.day, 10, 0, tzinfo=timezone.utc).isoformat(),
                )
                # Insert a counted post for this posting day
                _insert_post(
                    conn,
                    clip_id=f"c_ok_{idx}",
                    account_id=acct.id,
                    platform="instagram",
                    status="published",
                    posted_at=datetime(d.year, d.month, d.day, 12, 0, tzinfo=timezone.utc).isoformat(),
                )

            # 5th posting day onward -> steady state 2/day
            steady_day = base + timedelta(days=7)
            assert pacing.daily_cap(acct, steady_day, conn, cfg) == 2
            assert pacing.daily_cap(acct, base + timedelta(days=60), conn, cfg) == 2
        finally:
            conn.close()

    def test_instagram_failed_safe_does_not_advance_ramp(self, tmp_path: Path) -> None:
        base = date(2026, 12, 1)
        acct = _make_account(tmp_path, "ig_fail", "instagram", created_at=base)
        cfg = _make_cfg(tmp_path, [acct])
        conn = db.connect(cfg)
        try:
            for idx in range(6):
                d = base + timedelta(days=3 + idx)
                _insert_post(
                    conn,
                    clip_id=f"cf_{idx}",
                    account_id=acct.id,
                    platform="instagram",
                    status="failed_safe",
                    posted_at=datetime(d.year, d.month, d.day, 12, 0, tzinfo=timezone.utc).isoformat(),
                )
            # Still 0 counted posting days -> must remain at 1/day
            assert pacing.daily_cap(acct, base + timedelta(days=10), conn, cfg) == 1
        finally:
            conn.close()

    @pytest.mark.parametrize("created_factory", [
        lambda d: d,
        lambda d: datetime(d.year, d.month, d.day, 8, 15, 0),
        lambda d: datetime(d.year, d.month, d.day, 22, 45, 0, tzinfo=timezone.utc),
    ], ids=["date", "naive_dt", "utc_dt"])
    def test_youtube_exact_ramp_and_day_plan_ranges(self, tmp_path: Path, created_factory) -> None:
        base = date(2026, 12, 1)
        acct = _make_account(tmp_path, "yt1", "youtube", created_at=created_factory(base))
        cfg = _make_cfg(tmp_path, [acct])
        conn = db.connect(cfg)
        try:
            # Negative age -> 0
            for age in (-10, -1):
                d = base + timedelta(days=age)
                assert pacing.daily_cap(acct, d, conn, cfg) == 0
                assert pacing.day_plan(conn, cfg, acct, d, datetime(d.year, d.month, d.day, 12, 0), []) is None

            # Days 0, 1, 2 -> cap 1, day_plan draws strictly 1
            for age in (0, 1, 2):
                d = base + timedelta(days=age)
                assert pacing.daily_cap(acct, d, conn, cfg) == 1
                conn.execute("DELETE FROM kv WHERE key LIKE 'pacing:plan:%'")
                slots = pacing.day_plan(conn, cfg, acct, d, datetime(d.year, d.month, d.day, 9, 10), [])
                assert slots is not None and len(slots) == 1

            # Days 3, 4, 5, 6 -> cap 2, day_plan draws 1..2
            for age in (3, 4, 5, 6):
                d = base + timedelta(days=age)
                assert pacing.daily_cap(acct, d, conn, cfg) == 2
                seen_counts: set[int] = set()
                for _ in range(30):
                    conn.execute("DELETE FROM kv WHERE key LIKE 'pacing:plan:%'")
                    slots = pacing.day_plan(conn, cfg, acct, d, datetime(d.year, d.month, d.day, 9, 10), [])
                    assert slots is not None
                    assert 1 <= len(slots) <= 2
                    seen_counts.add(len(slots))
                assert seen_counts <= {1, 2}

            # Days 7+ -> cap 3, day_plan draws 2..3
            for age in (7, 8, 30):
                d = base + timedelta(days=age)
                assert pacing.daily_cap(acct, d, conn, cfg) == 3
                seen_counts = set()
                for _ in range(30):
                    conn.execute("DELETE FROM kv WHERE key LIKE 'pacing:plan:%'")
                    slots = pacing.day_plan(conn, cfg, acct, d, datetime(d.year, d.month, d.day, 9, 10), [])
                    assert slots is not None
                    assert 2 <= len(slots) <= 3
                    seen_counts.add(len(slots))
                assert seen_counts <= {2, 3}
        finally:
            conn.close()

    def test_youtube_warmup_until_caps_tightening_half_volume_and_gap(self, tmp_path: Path) -> None:
        base = date(2026, 12, 1)
        # warmup_until blocks days before Dec 12
        acct_warm = _make_account(
            tmp_path,
            "yt_warm",
            "youtube",
            created_at=base,
            warmup_until=datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc),
            caps={"daily_cap": 10, "min_gap_minutes": 60},  # attempts to LOOSEN — must be ignored!
        )
        cfg = _make_cfg(tmp_path, [acct_warm])
        conn = db.connect(cfg)
        try:
            assert pacing.daily_cap(acct_warm, date(2026, 12, 11), conn, cfg) == 0
            # Day 11 (>= 7), caps.daily_cap=10 cannot loosen above 3 or HARD_MAX=5
            assert pacing.daily_cap(acct_warm, date(2026, 12, 12), conn, cfg) == 3
            # caps.min_gap_minutes=60 cannot loosen below 180.0
            assert pacing.account_gap_minutes(acct_warm) == 180.0

            # Tightening overrides MUST take effect
            acct_tight = _make_account(
                tmp_path,
                "yt_tight",
                "youtube",
                created_at=base,
                caps={"daily_cap": 2, "min_gap_minutes": 240},
            )
            assert pacing.daily_cap(acct_tight, date(2026, 12, 20), conn, cfg) == 2
            assert pacing.daily_cap(acct_tight, date(2026, 12, 20), conn, cfg, half=True) == 1
            assert pacing.account_gap_minutes(acct_tight) == 240.0

            # Tightening to 0 blocks all posts
            acct_zero = _make_account(tmp_path, "yt_zero", "youtube", created_at=base, caps={"daily_cap": 0})
            assert pacing.daily_cap(acct_zero, date(2026, 12, 20), conn, cfg) == 0
            assert pacing.daily_cap(acct_zero, date(2026, 12, 20), conn, cfg, half=True) == 0

            # Half-volume after actual challenge block in account_events
            acct_blk = _make_account(tmp_path, "yt_blk", "youtube", created_at=base)
            cfg_blk = _make_cfg(tmp_path, [acct_blk])
            conn_blk = db.connect(cfg_blk)
            try:
                blk_ts = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
                conn_blk.execute(
                    "INSERT INTO account_events(account_id, ts, kind, detail) VALUES(?,?,?,?)",
                    (acct_blk.id, iso(blk_ts), "challenge", "captcha challenge"),
                )
                conn_blk.commit()
                # During 48h block (Dec 16 12:00 UTC) -> next_slot returns None (no slot today)
                during_block = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
                assert pacing.next_slot(conn_blk, cfg_blk, acct_blk.id, during_block) is None
                # After 48h stop ends (Dec 18 12:00 UTC, within HALF_VOLUME_DAYS) -> half_volume caps YT day 17 from 3 -> 1
                after_block = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
                _stopped, half_until = pacing.block_state(conn_blk, cfg_blk, acct_blk.id)
                assert half_until is not None and half_until > after_block.replace(tzinfo=None)
                plan = pacing.day_plan(conn_blk, cfg_blk, acct_blk, date(2026, 12, 18), datetime(2026, 12, 18, 12, 0), [])
                assert plan is not None and len(plan) == 1
                # After 1 post on Dec 18, next_slot must return None (half-volume cap == 1 reached)
                _insert_post(
                    conn_blk,
                    clip_id="c_half_1",
                    account_id=acct_blk.id,
                    platform="youtube",
                    status="published",
                    posted_at=datetime(2026, 12, 18, 12, 5, tzinfo=timezone.utc).isoformat(),
                )
                assert pacing.next_slot(
                    conn_blk, cfg_blk, acct_blk.id, datetime(2026, 12, 18, 16, 0, tzinfo=timezone.utc)
                ) is None
            finally:
                conn_blk.close()
        finally:
            conn.close()

    @pytest.mark.parametrize("platform", ["youtube", "instagram"])
    @pytest.mark.parametrize("boundary_day", [-1, 0, 1, 2, 3, 6, 7, 8])
    @pytest.mark.parametrize("created_kind", ["date", "naive_dt", "aware_dt"])
    def test_next_slot_and_plan_allows_agree_across_every_boundary_day(
        self, tmp_path: Path, platform: str, boundary_day: int, created_kind: str
    ) -> None:
        base = date(2026, 12, 1)
        if created_kind == "date":
            created: date | datetime = base
        elif created_kind == "naive_dt":
            created = datetime(2026, 12, 1, 13, 45, 0)
        else:
            created = datetime(2026, 12, 1, 23, 30, 0, tzinfo=timezone.utc)

        acct = _make_account(tmp_path, f"{platform}_b{boundary_day}_{created_kind}", platform, created_at=created)
        cfg = _make_cfg(tmp_path, [acct])
        conn = db.connect(cfg)
        try:
            d = base + timedelta(days=boundary_day)
            # Ask at 12:00 UTC (inside 09:00-23:00 window, >60m after open so late-start makes 1st slot due immediately)
            now = datetime(d.year, d.month, d.day, 12, 0, tzinfo=timezone.utc)
            cap = pacing.daily_cap(acct, d, conn, cfg)
            slot = pacing.next_slot(conn, cfg, acct.id, now)
            plan = pacing.day_plan(conn, cfg, acct, d, now.replace(tzinfo=None), [])
            allows_now = pacing.plan_allows(conn, cfg, acct.id, now)

            if cap == 0:
                # Zero-cap days: next_slot MUST be None and day_plan MUST be None
                assert slot is None, f"{platform} day={boundary_day} ({created_kind}): next_slot must be None"
                assert plan is None, f"{platform} day={boundary_day} ({created_kind}): day_plan must be None"
            else:
                # Positive-cap days: next_slot MUST return a tz-aware UTC datetime today, and plan_allows MUST agree!
                assert slot is not None, f"{platform} day={boundary_day} ({created_kind}): expected slot today"
                assert slot.tzinfo == timezone.utc
                assert slot.date() == d
                assert slot >= now
                assert plan is not None and 1 <= len(plan) <= cap
                assert allows_now is True, f"{platform} day={boundary_day} ({created_kind}): late start at 12:00 must allow post 0"

                # Once `cap` posts have been published today, BOTH next_slot (None) AND plan_allows (False) MUST refuse!
                for idx in range(cap):
                    post_dt = datetime(d.year, d.month, d.day, 9, 5, tzinfo=timezone.utc) + timedelta(minutes=190 * idx)
                    _insert_post(
                        conn,
                        clip_id=f"c_{idx}",
                        account_id=acct.id,
                        platform=platform,
                        status="published",
                        posted_at=post_dt.isoformat(),
                    )
                check_after = datetime(d.year, d.month, d.day, 21, 0, tzinfo=timezone.utc)
                assert pacing.next_slot(conn, cfg, acct.id, check_after) is None
                assert pacing.plan_allows(conn, cfg, acct.id, check_after) is False
        finally:
            conn.close()

    @h_settings(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    @given(
        platform=st.sampled_from(["youtube", "instagram"]),
        age=st.integers(min_value=-30, max_value=365),
        override=st.one_of(st.none(), st.integers(min_value=0, max_value=12)),
        half=st.booleans(),
        posting_days=st.integers(min_value=0, max_value=20),
        use_dt=st.booleans(),
    )
    def test_property_daily_cap_invariants(
        self,
        tmp_path: Path,
        platform: str,
        age: int,
        override: int | None,
        half: bool,
        posting_days: int,
        use_dt: bool,
    ) -> None:
        base = date(2026, 12, 1)
        created: date | datetime = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc) if use_dt else base
        caps = {} if override is None else {"daily_cap": override}
        acct = Account(id="prop_a", platform=platform, profile_dir=tmp_path, created_at=created, caps=caps)  # type: ignore[arg-type]
        d = base + timedelta(days=age)
        cap = pacing.daily_cap(acct, d, half=half, posting_days=posting_days)

        assert 0 <= cap <= pacing.HARD_MAX_PER_DAY
        if override is not None:
            assert cap <= override
        if platform == "instagram":
            if age < 3:
                assert cap == 0
            else:
                expected_base = 1 if posting_days < 4 else 2
                expected = min(expected_base, override) if override is not None else expected_base
                assert cap == expected
        else:
            if age < 0:
                assert cap == 0
            else:
                expected_base = 1 if age <= 2 else (2 if age <= 6 else 3)
                expected = min(expected_base, override) if override is not None else expected_base
                if half and expected > 0:
                    expected = max(1, expected // 2)
                assert cap == expected


# ===========================================================================
# 2. WINDOWS COOKIE LOCK RESILIENCE (_profile_auth._read_cookie_sqlite)
# ===========================================================================

def _create_chrome_cookies_db(
    profile_dir: Path,
    rows: list[tuple[str, str, str, bytes, int, int]],
    *,
    rel_path: Path = Path("Default") / "Network" / "Cookies",
    include_expires_col: bool = True,
) -> Path:
    db_path = profile_dir / rel_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        if include_expires_col:
            conn.execute(
                "CREATE TABLE cookies("
                "host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, "
                "expires_utc INTEGER, last_access_utc INTEGER)"
            )
            conn.executemany("INSERT INTO cookies VALUES(?,?,?,?,?,?)", rows)
        else:
            conn.execute(
                "CREATE TABLE cookies("
                "host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, "
                "last_access_utc INTEGER)"
            )
            conn.executemany(
                "INSERT INTO cookies VALUES(?,?,?,?,?)",
                [(h, n, v, ev, la) for h, n, v, ev, _exp, la in rows],
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _chrome_now_us() -> int:
    return int((time.time() + _profile_auth._CHROME_EPOCH_OFFSET_S) * 1_000_000)


class TestWindowsCookieLockResilience:
    def _track_tmpdirs(self, monkeypatch: pytest.MonkeyPatch) -> list[Path]:
        created: list[Path] = []
        orig_mkdtemp = tempfile.mkdtemp

        def spy_mkdtemp(*args: Any, **kwargs: Any) -> str:
            path = orig_mkdtemp(*args, **kwargs)
            created.append(Path(path))
            return path

        monkeypatch.setattr(tempfile, "mkdtemp", spy_mkdtemp)
        return created

    def test_winerror32_on_copy2_and_copyfile_uses_immutable_fallback_and_cleans_temp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profile = tmp_path / "chrome_profile"
        future = _chrome_now_us() + 3600 * 1_000_000
        _create_chrome_cookies_db(
            profile,
            [
                (".whop.com", "whop_session", "tok_live_123", b"", future, 200),
                (".whop.com", "session_zero", "tok_sess_456", b"", 0, 150),
            ],
        )
        created_tmps = self._track_tmpdirs(monkeypatch)

        def win32_lock(*_a: Any, **_kw: Any) -> None:
            raise PermissionError(13, "The process cannot access the file because it is being used by another process (WinError 32)")

        monkeypatch.setattr(shutil, "copy2", win32_lock)
        monkeypatch.setattr(shutil, "copyfile", win32_lock)

        res = _profile_auth._read_cookie_sqlite(profile, "whop.com", ("whop_session", "session_zero"))
        assert res == {"whop_session": "tok_live_123", "session_zero": "tok_sess_456"}
        assert created_tmps, "expected temp dir creation"
        assert all(not p.exists() for p in created_tmps), f"leaked temp dirs: {created_tmps}"

    def test_completely_locked_cookie_db_returns_empty_and_cleans_temp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profile = tmp_path / "locked_profile"
        future = _chrome_now_us() + 3600 * 1_000_000
        _create_chrome_cookies_db(profile, [(".whop.com", "whop_session", "tok_locked", b"", future, 100)])
        created_tmps = self._track_tmpdirs(monkeypatch)

        def win32_lock(*_a: Any, **_kw: Any) -> None:
            raise PermissionError(13, "WinError 32")

        monkeypatch.setattr(shutil, "copy2", win32_lock)
        monkeypatch.setattr(shutil, "copyfile", win32_lock)
        monkeypatch.setattr(_profile_auth, "_open_cookie_db_readonly", win32_lock)

        res = _profile_auth._read_cookie_sqlite(profile, "whop.com", ("whop_session",))
        assert res == {}
        assert all(not p.exists() for p in created_tmps)

    @pytest.mark.parametrize("payload", [
        b"",
        b"NOT A SQLITE DATABASE AT ALL \xff\xfe\x00",
        b"SQLite format 3\x00" + b"\x00" * 40,  # truncated header
    ], ids=["empty_file", "garbage_bytes", "truncated_sqlite"])
    def test_corrupted_sqlite_file_never_raises_and_cleans_temp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: bytes
    ) -> None:
        profile = tmp_path / "corrupt_profile"
        db_file = profile / "Default" / "Network" / "Cookies"
        db_file.parent.mkdir(parents=True, exist_ok=True)
        db_file.write_bytes(payload)
        created_tmps = self._track_tmpdirs(monkeypatch)

        res = _profile_auth._read_cookie_sqlite(profile, "whop.com", ("whop_session",))
        assert res == {}
        assert all(not p.exists() for p in created_tmps)

    def test_expired_chrome_timestamps_excluded_and_valid_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profile = tmp_path / "expiry_profile"
        now_us = _chrome_now_us()
        _create_chrome_cookies_db(
            profile,
            [
                # Strictly expired -> MUST be skipped
                (".whop.com", "expired_old", "stale_1", b"", now_us - 60_000_000, 500),
                # Boundary expired (expires_utc <= chrome_now_us) -> MUST be skipped
                (".whop.com", "expired_edge", "stale_edge", b"", now_us - 1, 500),
                # Future valid -> MUST be returned
                (".whop.com", "valid_future", "fresh_val", b"", now_us + 7200_000_000, 400),
                # Session cookie (expires_utc == 0) -> MUST be returned
                (".whop.com", "session_cookie", "sess_val", b"", 0, 300),
                # Newest row expired, older row valid -> older valid MUST still be recovered
                (".whop.com", "rotated", "expired_newest", b"", now_us - 10_000_000, 900),
                (".whop.com", "rotated", "valid_older", b"", now_us + 7200_000_000, 100),
            ],
        )
        created_tmps = self._track_tmpdirs(monkeypatch)

        res = _profile_auth._read_cookie_sqlite(
            profile, "whop.com", ("expired_old", "expired_edge", "valid_future", "session_cookie", "rotated")
        )
        assert "expired_old" not in res
        assert "expired_edge" not in res
        assert res["valid_future"] == "fresh_val"
        assert res["session_cookie"] == "sess_val"
        assert res["rotated"] == "valid_older"
        assert all(not p.exists() for p in created_tmps)

    def test_empty_cookie_names_short_circuits_cleanly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        created_tmps = self._track_tmpdirs(monkeypatch)
        assert _profile_auth._read_cookie_sqlite(tmp_path / "missing", "whop.com", ()) == {}
        assert created_tmps == []

    def test_locked_local_state_never_crashes_and_preserves_plaintext_cookies(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profile = tmp_path / "ls_locked"
        ls_path = profile / "Local State"
        profile.mkdir(parents=True, exist_ok=True)
        ls_path.write_text('{"os_crypt":{"encrypted_key":"RFBBUEk="}}', encoding="utf-8")
        future = _chrome_now_us() + 3600 * 1_000_000
        _create_chrome_cookies_db(
            profile,
            [
                (".whop.com", "plain_tok", "plain_ok", b"", future, 200),
                (".whop.com", "enc_tok", "", b"v10" + b"\x00" * 32, future, 100),
            ],
        )
        created_tmps = self._track_tmpdirs(monkeypatch)

        orig_copy2 = shutil.copy2
        orig_copyfile = shutil.copyfile

        def lock_local_state_copy2(src: Any, dst: Any, *a: Any, **kw: Any) -> Any:
            if Path(src).name == "Local State":
                raise PermissionError(13, "WinError 32: Local State locked")
            return orig_copy2(src, dst, *a, **kw)

        def lock_local_state_copyfile(src: Any, dst: Any, *a: Any, **kw: Any) -> Any:
            if Path(src).name == "Local State":
                raise PermissionError(13, "WinError 32: Local State locked")
            return orig_copyfile(src, dst, *a, **kw)

        monkeypatch.setattr(shutil, "copy2", lock_local_state_copy2)
        monkeypatch.setattr(shutil, "copyfile", lock_local_state_copyfile)

        orig_read_text = Path.read_text

        def lock_ls_read(self: Path, *a: Any, **kw: Any) -> str:
            if self.name == "Local State":
                raise PermissionError(13, "WinError 32: Local State unreadable")
            return orig_read_text(self, *a, **kw)

        monkeypatch.setattr(Path, "read_text", lock_ls_read)

        # Even if _try_decrypt_windows_dpapi is called directly against locked Local State, must return None
        orig_decrypt = _profile_auth._try_decrypt_windows_dpapi

        def invoke_dpapi_with_locked_ls(enc: bytes, local_state_path: Path) -> str | None:
            # Verify reading local_state_path raises PermissionError and is swallowed safely
            try:
                _ = local_state_path.read_text(encoding="utf-8")
            except PermissionError:
                return None
            return orig_decrypt(enc, local_state_path)

        monkeypatch.setattr(_profile_auth, "_try_decrypt_windows_dpapi", invoke_dpapi_with_locked_ls)

        res = _profile_auth._read_cookie_sqlite(profile, "whop.com", ("plain_tok", "enc_tok"))
        assert res.get("plain_tok") == "plain_ok"
        assert "enc_tok" not in res
        assert all(not p.exists() for p in created_tmps)


# ===========================================================================
# 3. ATOMIC JSONL LOGGING (autoclip.config.log_event / _append_jsonl_line)
# ===========================================================================

class TestAtomicJsonlLogging:
    def test_concurrent_large_unicode_newline_writes_with_short_os_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = _make_cfg(tmp_path, [])
        real_write = os.write
        short_calls = 0
        calls_lock = threading.Lock()

        def partial_write(fd: int, data: Any) -> int:
            nonlocal short_calls
            buf = bytes(data)
            chunk = buf[:17]  # force 17-byte partial writes on >8KB payloads!
            with calls_lock:
                short_calls += 1
            return real_write(fd, chunk)

        monkeypatch.setattr(cfgmod.os, "write", partial_write)

        n_threads = 10
        per_thread = 12
        total_expected = n_threads * per_thread
        big_prefix = "🔥🎬日本語العربية🚀\nline2\r\nline3\t\"quoted\"\\"
        big_body = (big_prefix + ("X" * 1024)) * 9  # > 9 KB per record!
        assert len(big_body.encode("utf-8")) > 8192

        barrier = threading.Barrier(n_threads)
        errors: list[BaseException] = []

        def worker(tid: int) -> None:
            try:
                barrier.wait(timeout=10)
                for seq in range(per_thread):
                    log_event(
                        cfg,
                        "swarm_stress",
                        "info",
                        f"worker-{tid}-seq-{seq}\nnewline",
                        tid=tid,
                        seq=seq,
                        blob=f"{tid}:{seq}:{big_body}",
                    )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            futs = [pool.submit(worker, t) for t in range(n_threads)]
            for f in futs:
                f.result()

        assert not errors, f"worker errors: {errors}"
        assert short_calls > total_expected * 400, "expected short os.write to fragment large payloads"

        log_path = cfg.logs_dir / "swarm_stress.jsonl"
        raw_lines = log_path.read_bytes().splitlines(keepends=True)
        assert len(raw_lines) == total_expected, f"expected {total_expected} lines, got {len(raw_lines)}"

        seen: set[tuple[int, int]] = set()
        for idx, raw_line in enumerate(raw_lines):
            assert raw_line.endswith(b"\n"), f"line {idx} missing trailing newline"
            parsed = json.loads(raw_line.decode("utf-8"))
            tid, seq = parsed["tid"], parsed["seq"]
            assert (tid, seq) not in seen, f"duplicate record {(tid, seq)}"
            seen.add((tid, seq))
            assert parsed["msg"] == f"worker-{tid}-seq-{seq}\nnewline"
            assert parsed["blob"] == f"{tid}:{seq}:{big_body}"
        assert len(seen) == total_expected

    def test_append_jsonl_line_zero_write_raises_without_deadlock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "zero_write.jsonl"
        monkeypatch.setattr(cfgmod.os, "write", lambda _fd, _data: 0)
        with pytest.raises(OSError, match="short write"):
            _append_jsonl_line(target, b'{"ok":true}\n')
        # Subsequent call after restoring os.write MUST succeed (no leaked lock!)
        monkeypatch.undo()
        _append_jsonl_line(target, b'{"recovered":true}\n')
        assert json.loads(target.read_text(encoding="utf-8").strip()) == {"recovered": True}

    def test_log_event_never_raises_on_disk_full(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = _make_cfg(tmp_path, [])

        def enospc(*_a: Any, **_kw: Any) -> int:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(cfgmod.os, "write", enospc)
        log_event(cfg, "enospc_stage", "error", "disk full event", size=99999)

    @h_settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    @given(
        msg=st.text(alphabet=st.characters(blacklist_categories=("Cs",)), min_size=0, max_size=500),
        extra=st.text(alphabet=st.characters(blacklist_categories=("Cs",)), min_size=0, max_size=500),
    )
    def test_property_log_event_always_single_valid_jsonl_line(
        self, tmp_path: Path, msg: str, extra: str
    ) -> None:
        cfg = _make_cfg(tmp_path / f"hyp_{time.monotonic_ns()}", [])
        log_event(cfg, "hyp_stage", "info", msg, extra=extra)
        p = cfg.logs_dir / "hyp_stage.jsonl"
        lines = p.read_bytes().splitlines()
        assert len(lines) == 1
        rec = json.loads(lines[0].decode("utf-8"))
        assert rec["msg"] == msg
        assert rec["extra"] == extra


# ===========================================================================
# 4. PER-ACCOUNT CLIP ROUTING & STARVATION IMMUNITY (autoclip.loop)
# ===========================================================================

class TestPerAccountRoutingAndStarvationImmunity:
    def _build_stocked_vs_starved_fleet(
        self,
        tmp_path: Path,
        *,
        gaming_ready_count: int = 24,
        include_pebblo_clips: int = 0,
        music_status: str = "open",
        include_unclipped_gaming_src: bool = False,
        include_unclipped_music_src: bool = False,
        sound_block_music: bool = False,
        viral_boost_gaming: bool = False,
    ) -> tuple[Config, sqlite3.Connection, datetime, dict[str, Campaign]]:
        now = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)
        fleet = _make_6_account_fleet(tmp_path)
        cfg = _make_cfg(tmp_path, fleet, clip_buffer=12, top_n_campaigns=6)
        conn = db.connect(cfg)

        c_gaming = Campaign(
            id="cr_valorant",
            source="clipster",
            url="https://clipster.gg/c/valorant",
            title="Valorant Esports Gaming Highlights",
            kind="clipping",
            platforms=["youtube", "instagram"],
            score=95.0,
            status="joined",
            brief_text="Clip the best Valorant gameplay clutches.",
            score_factors={
                "clipster_brief": clipsterbrief.snapshot(
                    [clipsterbrief.row("overview", "Clip the best Valorant gameplay clutches.")],
                    complete=True,
                )
            },
        )
        c_pebblo = Campaign(
            id="cr_pebblo",
            source="clipster",
            url="https://clipster.gg/c/pebblo",
            title="Pebblo Gaming Minecraft Clips",
            kind="clipping",
            platforms=["youtube", "instagram"],
            score=70.0,
            status="joined",
            brief_text="Clip funny Pebblo Minecraft gaming moments.",
            score_factors={
                "clipster_brief": clipsterbrief.snapshot(
                    [clipsterbrief.row("overview", "Clip funny Pebblo Minecraft gaming moments.")],
                    complete=True,
                )
            },
        )
        c_music = Campaign(
            id="cr_podcast_20vc",
            source="clipster",
            url="https://clipster.gg/c/20vc",
            title="20VC Founder Podcast Highlights",
            kind="clipping",
            platforms=["youtube", "instagram"],
            score=15.0,  # deliberately MUCH lower score than gaming!
            status=music_status,
            brief_text="Clip the sharpest podcast founder interviews and conversation moments.",
            score_factors={
                "clipster_brief": clipsterbrief.snapshot(
                    [clipsterbrief.row("overview", "Clip the sharpest podcast founder interviews and conversation moments.")],
                    complete=True,
                )
            },
        )
        for camp in (c_gaming, c_pebblo, c_music):
            db.save_campaign(conn, camp, status=camp.status)

        # Stock yt_gaming (+ yt_extra2 + ig_gaming) with 24..35 ready clips from cr_valorant
        sha_g = "a" * 64
        db.save_source(conn, Source(c_gaming.id, _make_source_file(tmp_path, "src_gaming_done"), sha_g))
        db.kv_set(conn, f"clipped:{sha_g}", gaming_ready_count)
        for i in range(gaming_ready_count):
            _seed_ready_clip(
                conn,
                tmp_path,
                clip_id=f"clip_g_{i:02d}",
                campaign_id=c_gaming.id,
                sha=sha_g,
                idx=i + 1,
                score=90.0 - i * 0.1,
            )

        if include_pebblo_clips > 0:
            sha_s = "b" * 64
            db.save_source(conn, Source(c_pebblo.id, _make_source_file(tmp_path, "src_pebblo_done"), sha_s))
            db.kv_set(conn, f"clipped:{sha_s}", include_pebblo_clips)
            for i in range(include_pebblo_clips):
                _seed_ready_clip(
                    conn,
                    tmp_path,
                    clip_id=f"clip_ss_{i:02d}",
                    campaign_id=c_pebblo.id,
                    sha=sha_s,
                    idx=100 + i,
                )

        if include_unclipped_gaming_src:
            sha_g2 = "c" * 64
            db.save_source(conn, Source(c_gaming.id, _make_source_file(tmp_path, "src_gaming_open"), sha_g2))

        if include_unclipped_music_src:
            sha_m1 = "d" * 64
            db.save_source(conn, Source(c_music.id, _make_source_file(tmp_path, "src_music_open"), sha_m1))

        if sound_block_music:
            db.kv_set(conn, f"campaign_sound_blocked:{c_music.id}", "1")

        if viral_boost_gaming:
            (cfg.data_dir / "viral_seeds.json").write_text(
                json.dumps({"campaign_priority_overrides": {c_gaming.id: 1000.0}}),
                encoding="utf-8",
            )

        return cfg, conn, now, {"gaming": c_gaming, "pebblo": c_pebblo, "music": c_music}

    def test_starved_yt_music_beats_stocked_yt_gaming_even_with_viral_seeds_boost(self, tmp_path: Path) -> None:
        cfg, conn, now, camps = self._build_stocked_vs_starved_fleet(
            tmp_path,
            gaming_ready_count=28,
            include_pebblo_clips=15,
            music_status="joined",
            include_unclipped_gaming_src=True,
            include_unclipped_music_src=True,
            viral_boost_gaming=True,
        )
        try:
            counts = loop.account_ready_counts(conn, cfg, now)
            assert counts["yt_gaming"] >= 28
            assert counts["yt_extra2"] >= 28
            assert counts["ig_gaming"] >= 28
            assert counts["yt_pebblo"] == 15  # ONLY cr_pebblo clips!
            assert counts["yt_music"] == 0
            assert counts["ig_music"] == 0

            starved = loop.most_starved_accounts(conn, cfg, now, counts=counts)
            starved_ids = [a.id for a, _n in starved]
            assert starved_ids.index("yt_music") < starved_ids.index("yt_gaming")
            assert starved_ids.index("ig_music") < starved_ids.index("yt_gaming")
            assert starved[0][1] == 0 and starved[1][1] == 0

            order = loop.work_order(conn, cfg, now)
            ordered_ids = [c.id for _lane, _rank, c in order]
            assert camps["music"].id in ordered_ids
            assert camps["gaming"].id in ordered_ids
            assert ordered_ids.index(camps["music"].id) < ordered_ids.index(camps["gaming"].id), (
                f"Starved music campaign MUST outrank stocked gaming even with viral_seeds boost; got {ordered_ids}"
            )

            picked = loop.pick_heavy_job(conn, cfg, now)
            assert picked is not None
            kind, payload = picked
            assert kind == "clip"
            _src, picked_camp = payload
            assert picked_camp.id == camps["music"].id
        finally:
            conn.close()

    def test_heavy_job_never_returns_buffer_full_when_another_account_starved_no_open_srcs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg, conn, _now, _camps = self._build_stocked_vs_starved_fleet(
            tmp_path,
            gaming_ready_count=24,
            include_pebblo_clips=0,
            music_status="done",  # no actionable music campaign left
            include_unclipped_gaming_src=False,
            include_unclipped_music_src=False,
        )
        conn.close()
        monkeypatch.setattr(janitor, "disk_ok", lambda _conn, _cfg: True)
        res = loop.heavy_job(cfg)
        assert res != "buffer full", f"heavy_job falsely reported 'buffer full' while yt_music has 0 ready clips: {res!r}"

    def test_heavy_job_never_returns_buffer_full_when_stocked_lane_has_unclipped_src_but_yt_music_starved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Adversarial attack on `_buffer_blocked` in loop.heavy_job:
        yt_gaming has 24 ready clips (stocked >= buffer 12) AND an unclipped gaming source on disk
        (causing pick_heavy_job to set `_buffer_blocked = True`), while yt_music is STARVED at 0
        ready clips with no actionable music job. heavy_job MUST NOT falsely claim 'buffer full'!
        """
        cfg, conn, _now, _camps = self._build_stocked_vs_starved_fleet(
            tmp_path,
            gaming_ready_count=24,
            include_pebblo_clips=14,
            music_status="done",
            include_unclipped_gaming_src=True,  # triggers _buffer_blocked = True for gaming lane!
            include_unclipped_music_src=False,
        )
        conn.close()
        monkeypatch.setattr(janitor, "disk_ok", lambda _conn, _cfg: True)
        res = loop.heavy_job(cfg)
        assert res != "buffer full", (
            f"BUG: heavy_job falsely returned 'buffer full' because _buffer_blocked from stocked yt_gaming "
            f"masked starved yt_music (0 ready clips)!"
        )

    def test_only_campaigns_pinning_strict_isolation(self, tmp_path: Path) -> None:
        cfg, conn, now, camps = self._build_stocked_vs_starved_fleet(
            tmp_path,
            gaming_ready_count=30,
            include_pebblo_clips=0,
            music_status="done",
        )
        try:
            counts = loop.account_ready_counts(conn, cfg, now)
            # yt_pebblo is pinned strictly to cr_pebblo -> MUST see 0 ready clips despite 30 cr_valorant clips!
            assert counts["yt_gaming"] == 30
            assert counts["yt_pebblo"] == 0

            yt_pebblo = cfg.account("yt_pebblo")
            assert yt_pebblo is not None
            cands, _stats = loop.scan_clips(conn, yt_pebblo, now, mark=False, hold_stopped=False)
            assert cands == []

            # Add 2 cr_pebblo clips -> yt_pebblo sees ONLY those 2
            sha_s = "e" * 64
            for i in range(2):
                _seed_ready_clip(conn, tmp_path, clip_id=f"ss_only_{i}", campaign_id=camps["pebblo"].id, sha=sha_s, idx=200 + i)
            cands2, _ = loop.scan_clips(conn, yt_pebblo, now, mark=False, hold_stopped=False)
            assert len(cands2) == 2
            assert all(camp.id == "cr_pebblo" for _fit, _clip, camp in cands2)

            # lane_accounts excludes yt_pebblo from cr_valorant, includes it for cr_pebblo
            val_accts = {a.id for a in nichemod.lane_accounts(cfg.active_accounts(), camps["gaming"])}
            ss_accts = {a.id for a in nichemod.lane_accounts(cfg.active_accounts(), camps["pebblo"])}
            assert "yt_pebblo" not in val_accts
            assert "yt_pebblo" in ss_accts
        finally:
            conn.close()

    def test_campaign_sound_blocked_exclusion(self, tmp_path: Path) -> None:
        cfg, conn, now, camps = self._build_stocked_vs_starved_fleet(
            tmp_path,
            gaming_ready_count=5,
            music_status="joined",
            include_unclipped_music_src=True,
            sound_block_music=True,
        )
        try:
            # Add ready clips to the sound-blocked music campaign — they MUST NOT count toward yt_music ready count!
            sha_m = "f" * 64
            for i in range(5):
                _seed_ready_clip(conn, tmp_path, clip_id=f"blk_m_{i}", campaign_id=camps["music"].id, sha=sha_m, idx=300 + i)

            assert nichemod.campaign_lane(camps["music"]) == "music"
            assert loop.campaign_block(conn, camps["music"], now) == "required sound"
            order_ids = [c.id for _lane, _rank, c in loop.work_order(conn, cfg, now)]
            assert camps["music"].id not in order_ids
            # Quarantine helper must also exclude remaining ready clips
            quarantined = loop.quarantine_sound_blocked_campaign(conn, camps["music"].id, "must use approved sound")
            assert quarantined == 5

            counts = loop.account_ready_counts(conn, cfg, now)
            assert counts["yt_music"] == 0, "sound-blocked campaign clips must not inflate yt_music ready count"
            assert counts["ig_music"] == 0

            picked = loop.pick_heavy_job(conn, cfg, now)
            if picked is not None:
                _kind, payload = picked
                picked_camp = payload[1] if isinstance(payload, tuple) else payload
                assert picked_camp.id != camps["music"].id
        finally:
            conn.close()

    @h_settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    @given(
        counts_map=st.fixed_dictionaries({
            "yt_gaming": st.integers(min_value=1, max_value=40),
            "yt_music": st.just(0),
            "yt_extra2": st.integers(min_value=0, max_value=40),
            "yt_pebblo": st.integers(min_value=0, max_value=40),
            "ig_gaming": st.integers(min_value=0, max_value=40),
            "ig_music": st.integers(min_value=0, max_value=40),
        })
    )
    def test_property_most_starved_always_ranks_zero_before_positive(
        self, tmp_path: Path, counts_map: dict[str, int]
    ) -> None:
        fleet = _make_6_account_fleet(tmp_path)
        cfg = _make_cfg(tmp_path, fleet)
        conn = db.connect(cfg)
        try:
            ordered = loop.most_starved_accounts(conn, cfg, counts=counts_map)
            seen_positive = False
            for acct, n in ordered:
                assert n == counts_map[acct.id]
                if n > 0:
                    seen_positive = True
                else:
                    assert not seen_positive, f"0-ready account {acct.id} appeared after positive-ready account!"
            # Strict non-decreasing order
            nums = [n for _a, n in ordered]
            assert nums == sorted(nums)
        finally:
            conn.close()


# ===========================================================================
# 5. PER-ACCOUNT + CONNECTED YT CHANNEL CONTEXT INJECTION & PIPELINE SAFETY
# ===========================================================================

class TestClipContextInjectionAndPipelineSafety:
    def test_context_injection_and_secret_token_stripping(self, tmp_path: Path) -> None:
        fleet = _make_6_account_fleet(tmp_path)
        cfg = _make_cfg(tmp_path, fleet)
        conn = db.connect(cfg)
        try:
            camp = Campaign(
                id="cr_pebblo",
                source="clipster",
                url="https://clipster.gg/c/pebblo",
                title="Pebblo Gaming Highlights",
                kind="clipping",
                platforms=["youtube", "instagram"],
                score=85.0,
                status="joined",
                brief_text="Clip funny Minecraft clutch moments.",
                source_footage_urls=[
                    "https://www.youtube.com/@Pebblo/videos?token=SUPER_SECRET_1&key=LEAK",
                    "https://www.youtube.com/channel/UCabcdefghij0123456789-_?api_key=SECRET_2",
                    "https://www.youtube.com/watch?token=SECRET_3&v=dQw4w9WgXcQ&list=PL12345&sig=LEAK_4#t=42",
                    "https://drive.google.com/file/d/abc999/view?token=DRIVE_SECRET_5&usp=sharing",
                ],
            )
            db.save_campaign(conn, camp, status="joined")
            sha = "1" * 64
            src = Source(camp.id, _make_source_file(tmp_path, "pebblo_ep1"), sha)
            db.save_source(conn, src)
            conn.execute(
                "INSERT INTO source_origin(sha256, campaign_id, video_url, created_at) VALUES(?,?,?,?)",
                (sha, camp.id, "https://www.youtube.com/watch?token=ORIGIN_SECRET&v=abcXYZ98765&list=PL999&si=track", iso()),
            )
            conn.commit()

            # Preserve caller priority order (e.g. yt_pebblo first)
            ordered_targets = [cfg.account("yt_pebblo"), cfg.account("yt_gaming")]
            resolved_accts = clipmod.resolve_target_accounts(cfg, camp, target_accounts=ordered_targets)
            assert [a.id for a in resolved_accts] == ["yt_pebblo", "yt_gaming"]

            allowed = clipmod.resolve_allowed_sources(conn, camp, src, cfg=cfg)
            assert "@pebblo" in [c.lower() for c in allowed["channels"]]
            assert "UCabcdefghij0123456789-_" in allowed["channels"]
            assert any("https://www.youtube.com/@Pebblo" in c for c in allowed["channels"])
            assert "PL12345" in allowed["playlist_ids"] or any("list=PL12345" in u for u in allowed["source_urls"])
            # YouTube v= and list= MUST be preserved; secrets MUST be stripped!
            assert "v=abcXYZ98765" in allowed["source_origin_url"]
            assert "list=PL999" in allowed["source_origin_url"]
            assert "ORIGIN_SECRET" not in allowed["source_origin_url"]
            assert "si=" not in allowed["source_origin_url"]

            opts = clipmod.build_options(conn, cfg, camp, src, target_accounts=ordered_targets)
            serialized = json.dumps(opts)
            for secret in ("SUPER_SECRET_1", "SECRET_2", "SECRET_3", "LEAK_4", "DRIVE_SECRET_5", "ORIGIN_SECRET", "usp=sharing"):
                assert secret not in serialized, f"Secret token {secret!r} leaked into build_options output!"

            assert "v=dQw4w9WgXcQ" in serialized
            assert "list=PL12345" in serialized
            assert "v=abcXYZ98765" in serialized
            assert "[Autoclip Target Context]" in opts["brief_text"]
            assert "@yt_pebblo_fan" in opts["brief_text"]
            assert "platform=youtube" in opts["brief_text"]
            assert "niche=gaming" in opts["brief_text"]
            assert "only_campaigns=cr_pebblo" in opts["brief_text"]
            assert "Connected YouTube channels:" in opts["brief_text"]
            assert "Current source origin:" in opts["brief_text"]
            assert opts["target_accounts"][0]["account_id"] == "yt_pebblo"
        finally:
            conn.close()

    def test_critical_context_injection_never_triggers_false_music_mode_or_pollutes_track_label(
        self, tmp_path: Path
    ) -> None:
        """CRITICAL ADVERSARIAL CHECK against real publikclip_pipeline AutoclipOptions & music.mode.track_label."""
        from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
        from publikclip_pipeline.music.mode import fallback_for, track_label

        fleet = _make_6_account_fleet(tmp_path)
        cfg = _make_cfg(tmp_path, fleet)
        conn = db.connect(cfg)
        try:
            spoken_campaigns = [
                (
                    Campaign(
                        id="cr_20vc",
                        source="clipster",
                        url="https://clipster.gg/c/20vc",
                        title="20VC Founder Podcast Clipping",
                        kind="clipping",
                        platforms=["youtube", "instagram"],
                        score=90.0,
                        status="joined",
                        brief_text="Clip sharp venture capital and founder lessons from Harry Stebbings.",
                        source_footage_urls=["https://www.youtube.com/@20VC"],
                    ),
                    "podcast",
                ),
                (
                    Campaign(
                        id="cr_valorant_spoken",
                        source="clipster",
                        url="https://clipster.gg/c/val",
                        title="Valorant Streamer Highlights",
                        kind="clipping",
                        platforms=["youtube"],
                        score=88.0,
                        status="joined",
                        brief_text="Clip insane clutch plays and comms reactions.",
                        source_footage_urls=["https://www.youtube.com/@TenZ"],
                    ),
                    "gaming",
                ),
                (
                    Campaign(
                        id="cr_generic_spoken",
                        source="clipster",
                        url="https://clipster.gg/c/talk",
                        title="Clipping Campaign",
                        kind="clipping",
                        platforms=["youtube"],
                        score=75.0,
                        status="joined",
                        brief_text="Clip the clearest advice and strongest punchlines.",
                        source_footage_urls=["https://www.youtube.com/@FounderTalks"],
                    ),
                    "auto",
                ),
            ]

            for camp, expected_style in spoken_campaigns:
                db.save_campaign(conn, camp, status="joined")
                base_label = track_label(camp.title, camp.brief_text)
                opts = clipmod.build_options(conn, cfg, camp)

                # Must round-trip cleanly into AutoclipOptions without crashing on extra keys
                ao = AutoclipOptions.from_json(opts)
                assert ao.no_speech_fallback == "action", f"{camp.id}: spoken/gaming campaign got fallback={ao.no_speech_fallback!r}"

                # fallback_for MUST return "action", NEVER "music"!
                fake_settings = SimpleNamespace(profile="autoclip", autoclip=ao.to_json())
                fb = fallback_for(fake_settings)
                assert fb == "action", f"{camp.id}: false-positive music fallback={fb!r}"
                assert ao.resolved_niche_style() != "music", f"{camp.id}: misclassified niche_style as music"
                if expected_style != "auto":
                    assert ao.resolved_niche_style() == expected_style, (
                        f"{camp.id}: expected style {expected_style!r}, got {ao.resolved_niche_style()!r}"
                    )

                # track_label MUST NOT be polluted by the appended [Autoclip Target Context] block!
                enriched_label = track_label(opts["title"], opts["brief_text"])
                assert enriched_label == base_label, (
                    f"BUG: [Autoclip Target Context] polluted track_label for {camp.id}: "
                    f"base={base_label!r} vs enriched={enriched_label!r}\nbrief_text={opts['brief_text']!r}"
                )
        finally:
            conn.close()

    def test_adversarial_account_handle_with_by_or_possessive_in_context_block_track_label_pollution(
        self, tmp_path: Path
    ) -> None:
        """Adversarial attack: if a target account handle or connected YouTube channel contains
        'by <Cap>' or '<Name>'s <Title>' inside [Autoclip Target Context], does track_label get tricked
        into inventing a fake '<Artist> · <Song>' label for a spoken/generic campaign?
        """
        from publikclip_pipeline.music.mode import track_label

        acct = _make_account(
            tmp_path,
            "yt_podcast_by",
            "youtube",
            niche="Podcasts by Founders",
            handle="@ClipsByAlex",
            created_at=date(2026, 11, 1),
        )
        cfg = _make_cfg(tmp_path, [acct])
        conn = db.connect(cfg)
        try:
            camp = Campaign(
                id="cr_spoken_clean",
                source="clipster",
                url="https://clipster.gg/c/clean",
                title="Clipping Campaign",
                kind="clipping",
                platforms=["youtube"],
                score=80.0,
                status="joined",
                brief_text="Clip insightful spoken moments from the episode.",
                source_footage_urls=["https://www.youtube.com/@FoundersPodcast"],
            )
            db.save_campaign(conn, camp, status="joined")
            base_label = track_label(camp.title, camp.brief_text)
            assert base_label == ""
            opts = clipmod.build_options(conn, cfg, camp)
            enriched_label = track_label(opts["title"], opts["brief_text"])
            assert enriched_label == base_label, (
                f"BUG: [Autoclip Target Context] caused track_label pollution! "
                f"base={base_label!r} -> enriched={enriched_label!r}\nbrief:\n{opts['brief_text']}"
            )
        finally:
            conn.close()


# ===========================================================================
# 6. ORPHANED `posting` CLIP RECOVERY (autoclip.loop.recover_orphaned_posting_clips)
# ===========================================================================

class TestOrphanedPostingClipRecovery:
    def _insert_posting_clip(
        self,
        conn: sqlite3.Connection,
        tmp_path: Path,
        *,
        clip_id: str,
        created_at: datetime,
        create_file: bool = True,
        posting_since: str | None = None,
    ) -> str:
        path = _make_clip_file(tmp_path, clip_id) if create_file else str(tmp_path / "clips" / f"{clip_id}_missing.mp4")
        rec = ClipRecord(
            id=clip_id,
            campaign_id="camp_1",
            source_sha256="9" * 64,
            path=path,
            duration_s=22.0,
            score=75.0,
            originality=["hook_overlay"],
        )
        conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES(?,?,?,?,?,?, 'posting', ?)",
            (rec.id, rec.campaign_id, rec.source_sha256, rec.path, rec.to_json(), rec.score, iso(created_at)),
        )
        if posting_since is not None:
            db.kv_set(conn, f"posting_since:{clip_id}", posting_since)
        conn.commit()
        return path

    def test_all_six_adversarial_states_simultaneously(self, tmp_path: Path) -> None:
        cfg = _make_cfg(tmp_path, _make_6_account_fleet(tmp_path))
        conn = db.connect(cfg)
        now = datetime(2026, 12, 20, 16, 0, 0, tzinfo=timezone.utc)
        old = now - timedelta(minutes=45)
        fresh = now - timedelta(minutes=15)
        try:
            # (a) Old (>30m) posting clip + failed_safe post + .mp4 exists -> MUST become 'ready'
            self._insert_posting_clip(conn, tmp_path, clip_id="state_a", created_at=old, create_file=True, posting_since=iso(old))
            _insert_post(conn, clip_id="state_a", account_id="yt_gaming", platform="youtube", status="failed_safe", posted_at=None)

            # (b) Old (>30m) posting clip + pre-Share pending post (posted_at empty) + .mp4 exists -> 'ready' & post -> 'failed_safe'
            self._insert_posting_clip(conn, tmp_path, clip_id="state_b", created_at=old, create_file=True, posting_since=iso(old))
            pid_b = _insert_post(conn, clip_id="state_b", account_id="yt_gaming", platform="youtube", status="pending", posted_at="")

            # (c) Old (>30m) posting clip + missing .mp4 -> MUST become 'excluded'
            self._insert_posting_clip(conn, tmp_path, clip_id="state_c", created_at=old, create_file=False, posting_since=iso(old))
            pid_c = _insert_post(conn, clip_id="state_c", account_id="yt_gaming", platform="youtube", status="pending", posted_at=None)

            # (d) Old (>30m) posting clip + post-Share unknown post (PS7: posted_at stamped!) -> MUST STAY 'posting'
            self._insert_posting_clip(conn, tmp_path, clip_id="state_d", created_at=old, create_file=True, posting_since=iso(old))
            pid_d = _insert_post(
                conn,
                clip_id="state_d",
                account_id="yt_gaming",
                platform="youtube",
                status="unknown",
                posted_at=iso(old + timedelta(minutes=2)),
            )

            # (e) Old (>30m) posting clip + published / unknown / lost posts -> MUST NOT reset to 'ready' or 'excluded'
            for status_e in ("published", "unknown", "lost"):
                cid_e = f"state_e_{status_e}"
                self._insert_posting_clip(conn, tmp_path, clip_id=cid_e, created_at=old, create_file=True, posting_since=iso(old))
                _insert_post(conn, clip_id=cid_e, account_id="yt_gaming", platform="youtube", status=status_e, posted_at=iso(old))
                # Even if an earlier failed_safe attempt ALSO exists on the same clip!
                _insert_post(conn, clip_id=cid_e, account_id="yt_gaming", platform="youtube", status="failed_safe", posted_at=None)

            # (f) Fresh (<30m) posting clip -> MUST STAY 'posting'
            self._insert_posting_clip(conn, tmp_path, clip_id="state_f_kv", created_at=old, create_file=True, posting_since=iso(fresh))
            pid_f = _insert_post(conn, clip_id="state_f_kv", account_id="yt_gaming", platform="youtube", status="pending", posted_at=None)
            # Fresh via created_at (no posting_since kv)
            self._insert_posting_clip(conn, tmp_path, clip_id="state_f_created", created_at=now - timedelta(minutes=29, seconds=59), create_file=True)

            recovered = loop.recover_orphaned_posting_clips(conn, cfg, now)

            assert set(recovered["ready"]) == {"state_a", "state_b"}
            assert set(recovered["excluded"]) == {"state_c"}

            def clip_status(cid: str) -> str:
                return str(conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()["status"])

            def post_row(pid: int) -> sqlite3.Row:
                return conn.execute("SELECT status, error FROM posts WHERE id=?", (pid,)).fetchone()

            # Verify (a)
            assert clip_status("state_a") == "ready"
            assert db.kv_get(conn, "posting_since:state_a") is None

            # Verify (b)
            assert clip_status("state_b") == "ready"
            pr_b = post_row(pid_b)
            assert pr_b["status"] == "failed_safe"
            assert pr_b["error"]

            # Verify (c)
            assert clip_status("state_c") == "excluded"
            assert post_row(pid_c)["status"] == "failed_safe"

            # Verify (d): NEVER risk duplicate upload (PS7 keeps post as unknown with posted_at)!
            assert clip_status("state_d") == "posting"
            assert post_row(pid_d)["status"] == "unknown"
            assert conn.execute("SELECT posted_at FROM posts WHERE id=?", (pid_d,)).fetchone()["posted_at"] == iso(
                old + timedelta(minutes=2)
            )

            # Verify (e): published / unknown / lost untouched!
            for status_e in ("published", "unknown", "lost"):
                assert clip_status(f"state_e_{status_e}") == "posting"

            # Verify (f): fresh clips untouched!
            assert clip_status("state_f_kv") == "posting"
            assert post_row(pid_f)["status"] == "pending"
            assert clip_status("state_f_created") == "posting"

            # Idempotency: second call does nothing
            recovered_again = loop.recover_orphaned_posting_clips(conn, cfg, now)
            assert recovered_again == {"ready": [], "excluded": []}
        finally:
            conn.close()

    def test_whitespace_posted_at_on_pending_post_treated_as_pre_share_or_not_corrupted(self, tmp_path: Path) -> None:
        """Adversarial edge: pending post with whitespace-only posted_at ('   ') has no Share timestamp,
        so clip recovery should reset the clip AND mark the pending post failed_safe rather than leaving
        a dangling pending post behind!
        """
        cfg = _make_cfg(tmp_path, _make_6_account_fleet(tmp_path))
        conn = db.connect(cfg)
        now = datetime(2026, 12, 20, 16, 0, 0, tzinfo=timezone.utc)
        old = now - timedelta(minutes=60)
        try:
            self._insert_posting_clip(conn, tmp_path, clip_id="ws_pending", created_at=old, create_file=True, posting_since=iso(old))
            pid = _insert_post(conn, clip_id="ws_pending", account_id="yt_gaming", platform="youtube", status="pending", posted_at="   ")
            recovered = loop.recover_orphaned_posting_clips(conn, cfg, now)
            assert "ws_pending" in recovered["ready"]
            post_status = conn.execute("SELECT status FROM posts WHERE id=?", (pid,)).fetchone()["status"]
            assert post_status == "failed_safe", (
                f"BUG: whitespace-only posted_at bypassed post UPDATE WHERE clause and left post stuck in {post_status!r}!"
            )
        finally:
            conn.close()

    def test_naive_posting_since_kv_timestamp_does_not_crash_recovery(self, tmp_path: Path) -> None:
        """Adversarial edge: if kv `posting_since:<cid>` contains a naive ISO timestamp (no TZ offset),
        recover_orphaned_posting_clips with tz-aware `now` MUST NOT crash with TypeError!
        """
        cfg = _make_cfg(tmp_path, _make_6_account_fleet(tmp_path))
        conn = db.connect(cfg)
        now = datetime(2026, 12, 20, 16, 0, 0, tzinfo=timezone.utc)
        old = now - timedelta(minutes=60)
        try:
            self._insert_posting_clip(
                conn,
                tmp_path,
                clip_id="naive_kv",
                created_at=old,
                create_file=True,
                posting_since=old.replace(tzinfo=None).isoformat(timespec="seconds"),  # naive ISO!
            )
            recovered = loop.recover_orphaned_posting_clips(conn, cfg, now)
            assert "naive_kv" in recovered["ready"]
        finally:
            conn.close()
