"""Tests for CA1 (connected accounts can post from day one) and AH5 (Post now timetable rules).

Written strictly from rules CA1 and AH5 in docs/INVARIANTS.md and the public CLI / pacing / loop surface.
"""
from __future__ import annotations

import json
import os
import random
import re
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

import abkit
import apphookkit as kit
from autoclip import config, db, loop
from autoclip.post import pacing
from conftest import Seeder
from onb_fake_sites import LocalFakePlatformServer, run_app

UTC = timezone.utc
EM_DASH = chr(0x2014)

FORBIDDEN_INTERNAL_TERMS = (
    "pacing slot",
    "pacing",
    "plan_allows",
    "next_slot",
    "active_hours",
    "min_gap_between_posts_min",
    "paid_per_day",
    "daily_cap",
    "sqlite",
    "kv",
)

TIME_MENTION_RE = re.compile(
    r"(\b\d{1,2}:\d{2}\b|\b\d{1,2}\s*(?:am|pm)\b)",
    re.IGNORECASE,
)


def _local_tz():
    return datetime.now().astimezone().tzinfo


def _local_today() -> date:
    return datetime.now().astimezone().date()


def _effective_tz(cfg):
    return pacing.zone(cfg) or _local_tz()


def _load_accounts_yaml(home: Path) -> dict[str, Any]:
    raw = yaml.safe_load((home / "accounts.yaml").read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def _yaml_acct(home: Path, aid: str) -> dict[str, Any]:
    raw = _load_accounts_yaml(home)
    for row in raw.get("accounts") or []:
        if row.get("id") == aid:
            return row
    raise AssertionError(f"account {aid!r} missing from accounts.yaml: {raw!r}")


def _add_account_args(platform: str, handle: str) -> list[str]:
    args = ["account-add", "--platform", platform, "--handle", handle]
    if platform == "youtube":
        args.extend(["--channel-id", "UC1234567890123456789012"])
    return args


def _parse_hhmm(hhmm: str) -> tuple[int, int]:
    h, m = hhmm.strip().split(":")
    return int(h), int(m)


def _window_bounds(active_hours: str, day: date, tz) -> tuple[datetime, datetime]:
    start_s, end_s = active_hours.split("-")
    sh, sm = _parse_hhmm(start_s)
    eh, em = _parse_hhmm(end_s)
    start_dt = datetime.combine(day, dtime(sh, sm), tzinfo=tz)
    end_dt = datetime.combine(day, dtime(eh, em), tzinfo=tz)
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)
    return start_dt, end_dt


def _seed_one_ready_clip(
    home: Path,
    platform: str,
    *,
    clip_id: str = "clip-ca1-1",
    campaign_id: str = "cr-ca1-1",
) -> None:
    cfg = config.load(home)
    conn = db.connect(cfg)
    try:
        kit.seed_campaign(
            conn,
            cid=campaign_id,
            source="contentrewards",
            title="CA1 Test Show",
            status="joined",
            platforms=["youtube", "instagram", "tiktok"],
            requires_pre_approval=False,
            intake_open=True,
        )
        kit.seed_clip(
            conn,
            home,
            clip_id=clip_id,
            campaign_id=campaign_id,
            platform=platform,
            status="ready",
            caption_text="Why small creators win with focus #Ad",
            title="Why small creators win",
        )
    finally:
        conn.close()


def _find_day_with_plan_gaps(
    conn,
    seeder: Seeder,
    cfg,
    account_id: str,
    start_day: date,
    active_hours: str,
    *,
    min_gap_min: int = 15,
) -> tuple[date, datetime, datetime, datetime, datetime]:
    """Use only public pacing.plan_allows to locate a day with pre-slot and between-slot waits."""
    tz = _effective_tz(cfg)
    for offset in range(1, 30):
        day = start_day + timedelta(days=offset)
        w_start, w_end = _window_bounds(active_hours, day, tz)
        t_before: datetime | None = None
        t_slot1: datetime | None = None
        cur = w_start
        while cur <= w_end:
            probe = cur.astimezone(UTC)
            allowed = pacing.plan_allows(conn, cfg, account_id, probe)
            ns1 = pacing.next_slot(conn, cfg, account_id, probe)
            past1 = ns1 is not None and ns1 <= probe
            if not allowed and t_before is None:
                t_before = probe
            if allowed and past1 and t_before is not None and t_slot1 is None:
                t_slot1 = probe
                break
            cur += timedelta(minutes=5)
        if t_before is not None and t_slot1 is not None:
            max_post_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM posts").fetchone()[0]
            try:
                seeder.post(account_id, t_slot1, platform="youtube", status="published")
                t_between: datetime | None = None
                t_slot2: datetime | None = None
                cur2 = t_slot1.astimezone(tz) + timedelta(minutes=min_gap_min + 10)
                while cur2 <= w_end:
                    probe2 = cur2.astimezone(UTC)
                    allowed2 = pacing.plan_allows(conn, cfg, account_id, probe2)
                    ns2 = pacing.next_slot(conn, cfg, account_id, probe2)
                    past_gap = ns2 is not None and ns2 <= probe2
                    if not allowed2 and past_gap and t_between is None:
                        t_between = probe2
                    if allowed2 and past_gap and t_between is not None and t_slot2 is None:
                        t_slot2 = probe2
                        break
                    cur2 += timedelta(minutes=5)
            finally:
                conn.execute("DELETE FROM posts WHERE id > ?", (max_post_id,))
                conn.commit()
            if t_between is not None and t_slot2 is not None:
                return day, t_before, t_slot1, t_between, t_slot2
    raise AssertionError(f"could not find a day with pre-slot and between-slot waits for {account_id}")


def _assert_clean_time_refusal(res: dict[str, Any], label: str) -> None:
    assert res["ok"] is False, f"{label}: expected refusal, got {res!r}"
    assert res["code"] == "post_refused", f"{label}: expected post_refused, got {res!r}"
    assert res.get("outcome") == "not_posted", f"{label}: expected not_posted outcome, got {res!r}"
    msgs = [str(res.get("error") or ""), str(res.get("reason") or "")]
    combined = " | ".join(m for m in msgs if m.strip())
    assert combined.strip(), f"{label}: refusal message must be non-empty: {res!r}"
    assert EM_DASH not in combined, f"{label}: em dash found in refusal: {combined!r}"
    assert TIME_MENTION_RE.search(combined), (
        f"{label}: expected refusal to name the next possible time, got {combined!r}"
    )
    low = combined.lower()
    for term in FORBIDDEN_INTERNAL_TERMS:
        assert term not in low, f"{label}: forbidden internal word {term!r} in refusal: {combined!r}"


# ===========================================================================
# Group 1: Connected accounts, first-day posting, slow pace, timezone, sign-in
# ===========================================================================


@pytest.mark.parametrize("platform", ["youtube", "instagram", "tiktok"])
def test_ca1_first_day_schedule_and_slow_new_account_pace(tmp_path: Path, platform: str) -> None:
    """Empty home -> app account-add -> posting on -> ready clip -> bot schedule can post day 1 at slow pace."""
    home = tmp_path / f"home_{platform}"
    today = _local_today()

    _, add_res = abkit.run_bridge(home, *_add_account_args(platform, f"fresh_{platform}"), timeout=45.0)
    assert add_res["ok"] is True, f"account-add failed: {add_res!r}"
    aid = add_res["account"]["id"]

    raw_yaml = _load_accounts_yaml(home)
    acct_row = _yaml_acct(home, aid)
    assert str(acct_row.get("connected_at")) == today.isoformat(), (
        f"CA1: connected_at must be local day {today.isoformat()}, got {acct_row!r}"
    )
    assert (raw_yaml.get("settings") or {}).get("timezone") == "local", (
        f"CA1: first account must set settings.timezone='local', got {raw_yaml.get('settings')!r}"
    )

    _, set_res = abkit.run_bridge(home, "account-set", "--id", aid, "--posting", "true", timeout=45.0)
    assert set_res["ok"] is True, f"account-set posting=true failed: {set_res!r}"

    _seed_one_ready_clip(home, platform, clip_id=f"clip-{platform}-1")

    _, st = abkit.run_bridge(home, "status", timeout=45.0)
    assert st["ok"] is True
    st_acct = next(a for a in st["accounts"] if a["id"] == aid)
    assert st_acct["posting"] is True
    assert st_acct["active"] is True
    assert isinstance(st_acct["daily_cap"], int) and 1 <= st_acct["daily_cap"] <= 2, (
        f"CA1: expected slow new-account daily_cap in 1..2 on day 1, got {st_acct!r}"
    )

    cfg = config.load(home)
    acct = cfg.account(aid)
    day1_cap = pacing.daily_cap(acct, today)
    assert day1_cap >= 1, f"CA1: daily_cap on connected_at must be >= 1 for {platform}, got {day1_cap}"
    assert day1_cap <= 2, f"CA1: day 1 cap must be slow new-account pace (<=2), got {day1_cap}"

    # Verify CA1 formula: created(a) = connected_at - 3 days, following the slow new-account ramp.
    ref_home = tmp_path / f"ref_{platform}"
    ref_home.mkdir(parents=True, exist_ok=True)
    ref_acct_dict = dict(acct_row)
    ref_acct_dict.pop("connected_at", None)
    ref_acct_dict["created_at"] = (today - timedelta(days=3)).isoformat()
    ref_acct_dict["posting"] = True
    (ref_home / "accounts.yaml").write_text(
        yaml.safe_dump({"accounts": [ref_acct_dict], "settings": {"timezone": "local"}}, sort_keys=False),
        encoding="utf-8",
    )
    ref_acct = config.load(ref_home).account(aid)
    for offset in (0, 1, 2, 3, 4, 7, 14, 30):
        d = today + timedelta(days=offset)
        assert pacing.daily_cap(acct, d) == pacing.daily_cap(ref_acct, d), (
            f"CA1: {platform} day+{offset} cap mismatch vs created_at=connected_at-3d"
        )
    if platform == "instagram":
        assert day1_cap == 1, f"CA1: Instagram new account must start at slow 1/day pace, got {day1_cap}"
    else:
        mature_cap = pacing.daily_cap(acct, today + timedelta(days=14))
        assert day1_cap < mature_cap, (
            f"CA1: {platform} day 1 cap ({day1_cap}) must be slower than mature cap ({mature_cap})"
        )

    # Show the bot's own schedule (no clip_id) can post on the first day inside posting hours.
    tz = _effective_tz(cfg)
    start_dt, end_dt = _window_bounds(acct.active_hours, today, tz)
    probes: list[datetime] = []
    cursor = start_dt
    while cursor < end_dt:
        probes.append(cursor)
        cursor += timedelta(minutes=15)
    probes.append(end_dt - timedelta(minutes=1))

    conn = db.connect(cfg)
    try:
        posted_step = None
        last_results: list[dict[str, Any]] = []
        for probe in probes:
            last_results = loop.post_stage(conn, cfg, now=probe.astimezone(UTC), account_id=aid, dry_run=True)
            if any(r.get("action") == "would_post" and r.get("clip") == f"clip-{platform}-1" for r in last_results):
                posted_step = probe
                break
        assert posted_step is not None, (
            f"CA1: bot schedule never produced would_post for {platform} on day 1 inside {acct.active_hours}; "
            f"last_results={last_results!r}"
        )
    finally:
        conn.close()


def test_ca1_account_without_any_day_never_posts(tmp_path: Path) -> None:
    """CA1: an account with neither created_at, schedule_start, nor connected_at still never posts."""
    home = tmp_path / "home_bare"
    home.mkdir(parents=True, exist_ok=True)
    today = _local_today()
    (home / "accounts.yaml").write_text(
        yaml.safe_dump(
            {
                "accounts": [
                    {
                        "id": "ig_nodate",
                        "platform": "instagram",
                        "handle": "nodate_ig",
                        "profile_dir": "profiles/ig_nodate",
                        "active": True,
                        "posting": True,
                        "active_hours": "08:00-22:00",
                    }
                ],
                "settings": {"timezone": "local"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    _seed_one_ready_clip(home, "instagram", clip_id="clip-nodate")

    cfg = config.load(home)
    acct = cfg.account("ig_nodate")
    assert pacing.daily_cap(acct, today) == 0

    tz = _effective_tz(cfg)
    midday = datetime.combine(today, dtime(14, 0), tzinfo=tz).astimezone(UTC)
    conn = db.connect(cfg)
    try:
        assert pacing.next_slot(conn, cfg, "ig_nodate", midday) is None
        res = loop.post_stage(conn, cfg, now=midday, account_id="ig_nodate", dry_run=True)
        assert all(r.get("action") == "skip" for r in res), f"expected skip for undated account, got {res!r}"
    finally:
        conn.close()


def test_ca1_timezone_rule_first_later_and_stored(tmp_path: Path) -> None:
    """CA1: first account sets settings.timezone='local' when unset; later accounts and stored zones are untouched."""
    # 1. First account on empty home sets settings.timezone = 'local' so posting hours follow this computer's hours.
    home_first = tmp_path / "tz_first"
    _, r1 = abkit.run_bridge(home_first, "account-add", "--platform", "instagram", "--handle", "tz_one", timeout=45.0)
    assert r1["ok"] is True
    aid = r1["account"]["id"]
    assert (_load_accounts_yaml(home_first).get("settings") or {}).get("timezone") == "local"

    # Behaviorally prove posting hours follow this computer's local clock.
    def _assert_local_hours_probe(probe_utc: datetime) -> None:
        raw = _load_accounts_yaml(home_first)
        raw["accounts"][0]["posting"] = True
        raw["accounts"][0]["active_hours"] = kit.active_hours_including_now("local", now=probe_utc)
        (home_first / "accounts.yaml").write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        cfg_in = config.load(home_first)
        conn_in = db.connect(cfg_in)
        try:
            s_in = pacing.next_slot(conn_in, cfg_in, aid, probe_utc)
            assert s_in is not None and s_in <= probe_utc + timedelta(minutes=45), (
                f"CA1: expected local active_hours_including_now to allow {probe_utc} "
                f"(local {probe_utc.astimezone()}, hours={raw['accounts'][0]['active_hours']}), got {s_in}"
            )
        finally:
            conn_in.close()

        raw["accounts"][0]["active_hours"] = kit.active_hours_excluding_now("local", now=probe_utc)
        (home_first / "accounts.yaml").write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        cfg_out = config.load(home_first)
        conn_out = db.connect(cfg_out)
        try:
            s_out = pacing.next_slot(conn_out, cfg_out, aid, probe_utc)
            assert s_out is None or s_out > probe_utc + timedelta(minutes=45), (
                f"CA1: expected local active_hours_excluding_now to block {probe_utc} "
                f"(local {probe_utc.astimezone()}, hours={raw['accounts'][0]['active_hours']}), got {s_out}"
            )
        finally:
            conn_out.close()

    now_utc = datetime.now(UTC)
    _assert_local_hours_probe(now_utc)

    # Also prove 'local' is honored even when the host runs under TZ=UTC, including a half-hour zone and near midnight.
    if hasattr(time, "tzset"):
        old_tz = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "Asia/Kolkata"
            time.tzset()
            base_day = (now_utc + timedelta(days=5)).date()
            for hh, mm in ((0, 5), (6, 30), (18, 29)):
                _assert_local_hours_probe(datetime(base_day.year, base_day.month, base_day.day, hh, mm, tzinfo=UTC))
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    # Adding a second account to that home keeps 'local'.
    _, r2 = abkit.run_bridge(home_first, "account-add", "--platform", "tiktok", "--handle", "tz_two", timeout=45.0)
    assert r2["ok"] is True
    assert (_load_accounts_yaml(home_first).get("settings") or {}).get("timezone") == "local"

    # 2. Later account on a home that ALREADY has an account and NO settings.timezone must NOT set 'local'.
    home_later = tmp_path / "tz_later"
    home_later.mkdir(parents=True, exist_ok=True)
    (home_later / "accounts.yaml").write_text(
        yaml.safe_dump(
            {
                "accounts": [
                    {
                        "id": "ig_existing",
                        "platform": "instagram",
                        "handle": "existing_ig",
                        "profile_dir": "profiles/ig_existing",
                        "active": True,
                        "posting": False,
                        "created_at": "2026-10-01",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    _, r_later = abkit.run_bridge(home_later, "account-add", "--platform", "tiktok", "--handle", "second_tt", timeout=45.0)
    assert r_later["ok"] is True
    later_settings = _load_accounts_yaml(home_later).get("settings") or {}
    assert "timezone" not in later_settings, (
        f"CA1: adding a later account must not set settings.timezone when accounts already existed: {later_settings!r}"
    )

    # 3. Home with a stored timezone: neither first account nor later account changes it.
    home_stored = tmp_path / "tz_stored"
    home_stored.mkdir(parents=True, exist_ok=True)
    (home_stored / "accounts.yaml").write_text(
        yaml.safe_dump(
            {
                "accounts": [],
                "settings": {"timezone": "America/Chicago"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    _, rs1 = abkit.run_bridge(home_stored, "account-add", "--platform", "instagram", "--handle", "chi_one", timeout=45.0)
    assert rs1["ok"] is True
    assert (_load_accounts_yaml(home_stored).get("settings") or {}).get("timezone") == "America/Chicago"

    _, rs2 = abkit.run_bridge(home_stored, "account-add", "--platform", "tiktok", "--handle", "chi_two", timeout=45.0)
    assert rs2["ok"] is True
    assert (_load_accounts_yaml(home_stored).get("settings") or {}).get("timezone") == "America/Chicago"


class TestCA1RealSignIn:
    """Drive the real Chromium sign-in finish against local 127.0.0.1 stand-in pages."""

    @pytest.fixture(autouse=True)
    def guards(self):
        """Allow local 127.0.0.1 fake server and real Chromium; onb_site_hook fences off external hosts."""
        yield

    @staticmethod
    def _finish_signin(
        home: Path,
        server: LocalFakePlatformServer,
        platform: str,
        events_path: Path,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        args = ["account-signin-start", "--platform", platform]
        if account_id:
            args.extend(["--id", account_id])
        _, start = run_app(home, *args, events_path=events_path, env_extra=server.env_urls(), timeout=60.0)
        assert start["ok"] is True, f"signin-start failed: {start!r}"
        sid = start["session_id"]
        deadline = time.monotonic() + 90.0
        want = {"connected", "pick_channel", "wrong_account", "closed", "timeout", "error"}
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            _, last = run_app(
                home,
                "account-signin-status",
                "--session",
                sid,
                events_path=events_path,
                env_extra=server.env_urls(),
                timeout=60.0,
            )
            if last.get("status") in want:
                return last
            time.sleep(0.25)
        raise AssertionError(f"sign-in did not reach terminal status in 90s; last={last!r}")

    def test_ca1_real_signin_preserves_stored_created_at(self, tmp_path: Path) -> None:
        """CA1: a new sign-in matching a stored account never changes its stored created_at."""
        events = tmp_path / "signin_keep_events.jsonl"
        home_keep = tmp_path / "signin_keep_created"
        home_keep.mkdir(parents=True, exist_ok=True)
        original_created = "2026-06-15"
        (home_keep / "accounts.yaml").write_text(
            yaml.safe_dump(
                {
                    "accounts": [
                        {
                            "id": "ig_veteran",
                            "platform": "instagram",
                            "handle": "zz_ig_veteran",
                            "profile_dir": "profiles/ig_veteran",
                            "active": True,
                            "posting": False,
                            "created_at": original_created,
                        }
                    ],
                    "settings": {"timezone": "America/New_York"},
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        with LocalFakePlatformServer() as server:
            server.configure("instagram", mode="sign_in", handle="zz_ig_veteran")
            final_keep = self._finish_signin(home_keep, server, "instagram", events, account_id="ig_veteran")
            assert final_keep.get("status") == "connected", f"expected connected, got {final_keep!r}"
            keep_row = _yaml_acct(home_keep, "ig_veteran")
            assert str(keep_row.get("created_at")) == original_created, (
                f"CA1: sign-in must never change a stored created_at, got {keep_row!r}"
            )
            assert (_load_accounts_yaml(home_keep).get("settings") or {}).get("timezone") == "America/New_York"

    @pytest.mark.parametrize("pass_id", [False, True], ids=["match_by_handle", "reconnect_by_id"])
    def test_ca1_real_signin_gives_day_to_undated_stored_account(self, tmp_path: Path, pass_id: bool) -> None:
        """CA1: a stored account without any day gets connected_at on sign-in (by handle or by --id) and can post."""
        today = _local_today()
        events = tmp_path / f"signin_undated_events_{pass_id}.jsonl"
        home_undated = tmp_path / f"signin_undated_{pass_id}"
        home_undated.mkdir(parents=True, exist_ok=True)
        (home_undated / "accounts.yaml").write_text(
            yaml.safe_dump(
                {
                    "accounts": [
                        {
                            "id": "ig_legacy",
                            "platform": "instagram",
                            "handle": "zz_ig_legacy",
                            "profile_dir": "profiles/ig_legacy",
                            "active": True,
                            "posting": True,
                        }
                    ],
                    "settings": {"timezone": "local"},
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        assert pacing.daily_cap(config.load(home_undated).account("ig_legacy"), today) == 0

        with LocalFakePlatformServer() as server:
            server.configure("instagram", mode="sign_in", handle="zz_ig_legacy")
            final_undated = self._finish_signin(
                home_undated,
                server,
                "instagram",
                events,
                account_id="ig_legacy" if pass_id else None,
            )
            assert final_undated.get("status") == "connected", f"expected connected, got {final_undated!r}"
            legacy_row = _yaml_acct(home_undated, "ig_legacy")
            assert str(legacy_row.get("connected_at")) == today.isoformat(), (
                f"CA1: undated account must gain connected_at={today.isoformat()} on sign-in, got {legacy_row!r}"
            )
            assert pacing.daily_cap(config.load(home_undated).account("ig_legacy"), today) >= 1


# ===========================================================================
# Group 2: Post now by hand (AH5)
# ===========================================================================


def _setup_manual_home(
    tmp_path: Path,
    *,
    name: str,
    active_hours: str = "10:00-18:00",
    paid_per_day: int = 2,
    min_gap_between_posts_min: int = 15,
    created_at: str = "2026-10-01",
    platform: str = "instagram",
) -> tuple[Path, Path]:
    home = tmp_path / name
    events = tmp_path / f"{name}_uploads.jsonl"
    _cfg, conn = kit.seed_real_home(
        home,
        active_hours=active_hours,
        paid_per_day=paid_per_day,
        min_gap_between_posts_min=min_gap_between_posts_min,
    )
    try:
        kit.seed_campaign(
            conn,
            cid="cr-ah5",
            source="contentrewards",
            title="AH5 Manual Show",
            status="joined",
            platforms=["instagram", "youtube", "tiktok"],
            requires_pre_approval=False,
            intake_open=True,
        )
        kit.seed_clip(
            conn,
            home,
            clip_id="clip-ah5-1",
            campaign_id="cr-ah5",
            platform=platform,
            status="ready",
            caption_text="Direct manual post test #Ad",
            title="Direct manual post test",
        )
    finally:
        conn.close()
    raw = _load_accounts_yaml(home)
    for row in raw["accounts"]:
        row["created_at"] = created_at
    (home / "accounts.yaml").write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return home, events


def test_ah5_post_now_allowed_at_every_generated_hour_of_day(tmp_path: Path) -> None:
    """AH5: Post now by hand is allowed at any hour of the day (generated hours across 00..23, fixed seed)."""
    home, _ = _setup_manual_home(
        tmp_path,
        name="all_24_hours",
        active_hours="10:00-18:00",
        paid_per_day=2,
        min_gap_between_posts_min=15,
        platform="youtube",
    )
    cfg = config.load(home)
    tz = _effective_tz(cfg)
    test_day = _local_today() + timedelta(days=1)
    rng = random.Random(20261228)

    generated_times = [
        datetime.combine(test_day, dtime(hour, rng.randint(0, 59)), tzinfo=tz).astimezone(UTC)
        for hour in range(24)
    ] + [
        datetime.combine(test_day + timedelta(days=d), dtime(0, 1), tzinfo=tz).astimezone(UTC)
        for d in range(5)
    ]

    conn = db.connect(cfg)
    try:
        for dt in generated_times:
            res = loop.post_stage(
                conn,
                cfg,
                now=dt,
                account_id="yt1",
                clip_id="clip-ah5-1",
                dry_run=True,
            )
            assert any(r.get("action") == "would_post" for r in res), (
                f"AH5: post-now must be allowed at any hour ({dt.astimezone(tz).isoformat()}), got {res!r}"
            )
    finally:
        conn.close()


def test_ah5_post_now_allowed_outside_hours_and_between_planned_times(tmp_path: Path) -> None:
    """AH5: Post now succeeds outside active_hours (CLI dry-run and live) and before/between planned times."""
    home, _ = _setup_manual_home(
        tmp_path,
        name="between_planned",
        active_hours="08:00-23:00",
        paid_per_day=2,
        min_gap_between_posts_min=15,
        platform="youtube",
    )
    cfg = config.load(home)
    today = _local_today()

    conn = db.connect(cfg)
    try:
        seeder = Seeder(conn)
        _day, t_before, t_slot1, t_between, _t_slot2 = _find_day_with_plan_gaps(
            conn,
            seeder,
            cfg,
            "yt1",
            today,
            "08:00-23:00",
            min_gap_min=15,
        )

        # Before first planned slot (plan_allows is False) -> Post now is allowed.
        assert pacing.plan_allows(conn, cfg, "yt1", t_before) is False
        res_before = loop.post_stage(
            conn,
            cfg,
            now=t_before,
            account_id="yt1",
            clip_id="clip-ah5-1",
            dry_run=True,
        )
        assert any(r.get("action") == "would_post" for r in res_before), (
            f"AH5: post-now must be allowed before first planned time, got {res_before!r}"
        )

        # Between planned slot 1 and slot 2 (past min_gap, plan_allows is False) -> Post now is allowed.
        seeder.post("yt1", t_slot1, platform="youtube", status="published")
        assert pacing.plan_allows(conn, cfg, "yt1", t_between) is False
        res_between = loop.post_stage(
            conn,
            cfg,
            now=t_between,
            account_id="yt1",
            clip_id="clip-ah5-1",
            dry_run=True,
        )
        assert any(r.get("action") == "would_post" for r in res_between), (
            f"AH5: post-now must be allowed between planned times, got {res_between!r}"
        )
    finally:
        conn.close()

    # Real CLI outside active_hours: both --dry-run and live succeed.
    home_cli, ev_cli = _setup_manual_home(
        tmp_path,
        name="cli_outside",
        active_hours=kit.active_hours_excluding_now("UTC"),
    )
    r_dry = kit.run_hook(
        home_cli,
        ["post-now", "--clip", "clip-ah5-1", "--account", "ig1", "--dry-run"],
        fake_upload=True,
        upload_events=ev_cli,
    )
    assert r_dry["ok"] is True, f"AH5: post-now --dry-run outside active_hours must succeed: {r_dry!r}"
    assert kit.read_jsonl(ev_cli) == []

    r_live = kit.run_hook(
        home_cli,
        ["post-now", "--clip", "clip-ah5-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=ev_cli,
    )
    assert r_live["ok"] is True, f"AH5: post-now live outside active_hours must succeed: {r_live!r}"
    assert len(kit.read_jsonl(ev_cli)) == 1


def test_ah5_post_now_still_refuses_safety_daily_limit_and_account_gap(tmp_path: Path) -> None:
    """AH5: Post now refuses posting off, paused, inactive, challenge stop, daily limit, and account gap."""
    # 1. Posting off
    h_off, ev_off = _setup_manual_home(tmp_path, name="ref_off")
    assert abkit.run_bridge(h_off, "account-set", "--id", "ig1", "--posting", "false", timeout=45.0)[1]["ok"] is True
    r_off = kit.run_hook(h_off, ["post-now", "--clip", "clip-ah5-1", "--account", "ig1"], fake_upload=True, extra_env={"PATH": os.environ.get("PATH", "")}, upload_events=ev_off)
    assert r_off["ok"] is False and r_off["code"] == "post_refused" and r_off.get("outcome") == "not_posted"
    assert kit.read_jsonl(ev_off) == []

    # 2. Bot paused
    h_pause, ev_pause = _setup_manual_home(tmp_path, name="ref_pause")
    assert kit.run_hook(h_pause, ["bot-pause", "--reason", "manual check"])["ok"] is True
    r_pause = kit.run_hook(h_pause, ["post-now", "--clip", "clip-ah5-1", "--account", "ig1"], fake_upload=True, extra_env={"PATH": os.environ.get("PATH", "")}, upload_events=ev_pause)
    assert r_pause["ok"] is False and r_pause["code"] == "post_refused" and r_pause.get("outcome") == "not_posted"
    assert kit.read_jsonl(ev_pause) == []

    # 3. Account inactive
    h_inact, ev_inact = _setup_manual_home(tmp_path, name="ref_inactive")
    assert abkit.run_bridge(h_inact, "account-set", "--id", "ig1", "--active", "false", timeout=45.0)[1]["ok"] is True
    r_inact = kit.run_hook(h_inact, ["post-now", "--clip", "clip-ah5-1", "--account", "ig1"], fake_upload=True, extra_env={"PATH": os.environ.get("PATH", "")}, upload_events=ev_inact)
    assert r_inact["ok"] is False and r_inact["code"] == "post_refused" and r_inact.get("outcome") == "not_posted"
    assert kit.read_jsonl(ev_inact) == []

    # 4. Stop after a challenge
    h_chal, ev_chal = _setup_manual_home(tmp_path, name="ref_challenge")
    conn = db.connect(config.load(h_chal))
    try:
        Seeder(conn).event("ig1", datetime.now(UTC) - timedelta(hours=1), "challenge", detail="login verify")
    finally:
        conn.close()
    r_chal = kit.run_hook(h_chal, ["post-now", "--clip", "clip-ah5-1", "--account", "ig1"], fake_upload=True, extra_env={"PATH": os.environ.get("PATH", "")}, upload_events=ev_chal)
    assert r_chal["ok"] is False and r_chal["code"] == "post_refused" and r_chal.get("outcome") == "not_posted"
    assert kit.read_jsonl(ev_chal) == []

    # 5. Daily limit reached (full daily_cap posts earlier today, outside min_gap=15)
    h_lim, ev_lim = _setup_manual_home(
        tmp_path,
        name="ref_limit",
        paid_per_day=2,
        min_gap_between_posts_min=15,
        platform="youtube",
    )
    cfg_lim = config.load(h_lim)
    tz_lim = _effective_tz(cfg_lim)
    now_local = datetime.now(tz_lim)
    day_start = datetime.combine(now_local.date(), dtime(0, 1), tzinfo=tz_lim)
    _, st_lim = abkit.run_bridge(h_lim, "status", timeout=45.0)
    assert st_lim["ok"] is True
    yt_status = next(a for a in st_lim["accounts"] if a["id"] == "yt1")
    cap_today = int(yt_status["daily_cap"])
    assert cap_today >= 1
    conn = db.connect(cfg_lim)
    try:
        seeder = Seeder(conn)
        for idx in range(cap_today):
            when = (day_start + timedelta(minutes=idx)).astimezone(UTC)
            seeder.post("yt1", when, platform="youtube", status="published", campaign_id="cr-ah5")
    finally:
        conn.close()
    r_lim = kit.run_hook(
        h_lim,
        ["post-now", "--clip", "clip-ah5-1", "--account", "yt1"],
        fake_upload=True,
        upload_events=ev_lim,
    )
    _assert_clean_time_refusal(r_lim, "daily limit reached")
    assert kit.read_jsonl(ev_lim) == []

    # 6. Within the per-account spacing gap after the last post (25 min ago, past min_gap=15)
    h_agap, ev_agap = _setup_manual_home(
        tmp_path,
        name="ref_acct_gap",
        paid_per_day=2,
        min_gap_between_posts_min=15,
        platform="youtube",
    )
    conn = db.connect(config.load(h_agap))
    try:
        Seeder(conn).post("yt1", datetime.now(UTC) - timedelta(minutes=25), platform="youtube", status="published", campaign_id="cr-ah5")
    finally:
        conn.close()
    r_agap = kit.run_hook(
        h_agap,
        ["post-now", "--clip", "clip-ah5-1", "--account", "yt1"],
        fake_upload=True,
        upload_events=ev_agap,
    )
    _assert_clean_time_refusal(r_agap, "within per-account gap after last post")
    assert kit.read_jsonl(ev_agap) == []


def test_ah5_post_now_refusal_within_min_gap_names_next_time(tmp_path: Path) -> None:
    """AH5: Post now refused within min_gap_between_posts_min after the last post must name the next possible time."""
    h_gap, ev_gap = _setup_manual_home(
        tmp_path,
        name="ref_min_gap",
        paid_per_day=2,
        min_gap_between_posts_min=60,
        platform="youtube",
    )
    conn = db.connect(config.load(h_gap))
    try:
        Seeder(conn).post("yt1", datetime.now(UTC) - timedelta(minutes=5), platform="youtube", status="published", campaign_id="cr-ah5")
    finally:
        conn.close()
    r_gap = kit.run_hook(
        h_gap,
        ["post-now", "--clip", "clip-ah5-1", "--account", "yt1"],
        fake_upload=True,
        upload_events=ev_gap,
    )
    _assert_clean_time_refusal(r_gap, "within min_gap_between_posts_min after last post")
    assert kit.read_jsonl(ev_gap) == []


# ===========================================================================
# Group 3: The bot's own loop still keeps its posting hours and planned times
# ===========================================================================


def test_ah5_bot_loop_still_keeps_posting_hours_and_planned_times(tmp_path: Path) -> None:
    """AH5: the bot's own loop (no clip_id) still refuses outside posting hours and before/between planned times."""
    home, _ = _setup_manual_home(
        tmp_path,
        name="loop_timetable",
        active_hours="08:00-23:00",
        paid_per_day=2,
        min_gap_between_posts_min=15,
        platform="youtube",
    )
    cfg = config.load(home)
    tz = _effective_tz(cfg)
    today = _local_today()
    rng = random.Random(20261229)

    outside_hours = [h for h in range(24) if h < 8 or h >= 23]

    conn = db.connect(cfg)
    try:
        seeder = Seeder(conn)
        plan_day, t_before, t_slot1, t_between, t_slot2 = _find_day_with_plan_gaps(
            conn,
            seeder,
            cfg,
            "yt1",
            today,
            "08:00-23:00",
            min_gap_min=15,
        )

        # 1. Outside posting hours -> bot loop MUST skip every generated hour.
        for h in outside_hours:
            dt = datetime.combine(plan_day, dtime(h, rng.randint(0, 59)), tzinfo=tz).astimezone(UTC)
            res = loop.post_stage(conn, cfg, now=dt, account_id="yt1", dry_run=True)
            assert all(r.get("action") == "skip" for r in res), (
                f"AH5: bot loop must skip outside posting hours at {dt.astimezone(tz).isoformat()}, got {res!r}"
            )

        # 2. Inside posting hours, BEFORE first planned time -> bot loop MUST skip.
        assert pacing.plan_allows(conn, cfg, "yt1", t_before) is False
        res_before = loop.post_stage(conn, cfg, now=t_before, account_id="yt1", dry_run=True)
        assert all(r.get("action") == "skip" for r in res_before), (
            f"AH5: bot loop must wait for first planned time, got {res_before!r}"
        )

        # 3. Control: AT first planned time -> bot loop CAN post.
        assert pacing.plan_allows(conn, cfg, "yt1", t_slot1) is True
        res_at1 = loop.post_stage(conn, cfg, now=t_slot1, account_id="yt1", dry_run=True)
        assert any(r.get("action") == "would_post" for r in res_at1), (
            f"control failed: bot loop should post at planned slot 1, got {res_at1!r}"
        )

        # 4. After 1 post at slot 1, BETWEEN slot 1 and slot 2 (past min_gap=15) -> bot loop MUST skip.
        seeder.post("yt1", t_slot1, platform="youtube", status="published")
        assert pacing.plan_allows(conn, cfg, "yt1", t_between) is False
        res_between = loop.post_stage(conn, cfg, now=t_between, account_id="yt1", dry_run=True)
        assert all(r.get("action") == "skip" for r in res_between), (
            f"AH5: bot loop must skip between planned times, got {res_between!r}"
        )

        # 5. Control: AT slot 2 -> bot loop CAN post again.
        assert pacing.plan_allows(conn, cfg, "yt1", t_slot2) is True
        res_at2 = loop.post_stage(conn, cfg, now=t_slot2, account_id="yt1", dry_run=True)
        assert any(r.get("action") == "would_post" for r in res_at2), (
            f"control failed: bot loop should post at planned slot 2, got {res_at2!r}"
        )
    finally:
        conn.close()


def _make_real_mp4(path: Path, *, width: int, height: int, seconds: int) -> Path:
    import shutil
    import subprocess as _sp

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required to generate test videos for AH5 clip checks"
    path.parent.mkdir(parents=True, exist_ok=True)
    # Use real Popen captured before conftest.guards monkeypatches subprocess.
    proc = abkit.REAL_POPEN(
        [
            ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc2=s={width}x{height}:r=24:d={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={seconds}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", "-movflags", "+faststart",
            str(path),
        ],
        stdout=_sp.PIPE,
        stderr=_sp.PIPE,
    )
    _, err = proc.communicate(timeout=45)
    assert proc.returncode == 0, f"ffmpeg failed: {err.decode(errors='replace')}"
    return path


def _assert_own_clip_reason(res: dict[str, Any], label: str, expected_re: str) -> None:
    assert res["ok"] is False, f"{label}: expected refusal, got {res!r}"
    assert res["code"] in ("post_refused", "already_posted"), f"{label}: unexpected code in {res!r}"
    assert res.get("outcome") == "not_posted", f"{label}: expected not_posted, got {res!r}"
    combined = " | ".join(str(res.get(k) or "") for k in ("error", "reason") if str(res.get(k) or "").strip())
    assert combined.strip(), f"{label}: refusal must be non-empty: {res!r}"
    assert EM_DASH not in combined, f"{label}: em dash in refusal: {combined!r}"
    low = combined.lower()
    for bad in ("clips ran out", "ran out", "no ready clips", "no eligible clip", "pacing slot"):
        assert bad not in low, f"{label}: refusal must name clip's own reason, not {bad!r}: {combined!r}"
    assert re.search(expected_re, combined, re.IGNORECASE), (
        f"{label}: expected refusal matching /{expected_re}/i, got {combined!r}"
    )


@pytest.mark.parametrize(
    "case_name",
    ["not_vertical", "too_short", "on_hold", "campaign_ended", "already_posted_video"],
)
def test_ah5_post_now_clip_refusal_names_own_reason_never_ran_out(
    tmp_path: Path,
    case_name: str,
) -> None:
    """AH5: a refusal for the clip itself names that clip's own reason in plain words, never that clips ran out."""
    import hashlib as _hl
    import shutil as _sh

    env = {"PATH": os.environ.get("PATH", "")}
    good_mp4 = _make_real_mp4(tmp_path / "good_vertical.mp4", width=720, height=1280, seconds=25)

    def _seed(
        name: str,
        *,
        video_src: Path,
        duration_s: float = 25.0,
        clip_status: str = "ready",
        campaign_status: str = "joined",
        intake_open: bool = True,
        min_length_s: float | None = None,
    ) -> tuple[Path, Path]:
        home = tmp_path / name
        events = tmp_path / f"{name}_uploads.jsonl"
        _cfg, conn = kit.seed_real_home(
            home,
            active_hours="00:00-23:59",
            paid_per_day=2,
            min_gap_between_posts_min=15,
        )
        try:
            kit.seed_campaign(
                conn,
                cid="cr-clip-reason",
                source="contentrewards",
                title="Clip Reason Show",
                status=campaign_status,
                platforms=["instagram", "youtube", "tiktok"],
                requires_pre_approval=False,
                intake_open=intake_open,
            )
            if min_length_s is not None:
                camp_obj = db.get_campaign(conn, "cr-clip-reason")
                assert camp_obj is not None
                camp_obj.min_length_s = min_length_s
                camp_obj.brief_text = f"Clips must be at least {int(min_length_s)} seconds."
                db.upsert_campaign(conn, camp_obj, status=campaign_status)
            dst = home / "clips" / f"{name}.mp4"
            dst.parent.mkdir(parents=True, exist_ok=True)
            kit.seed_clip(
                conn,
                home,
                clip_id="clip-target",
                campaign_id="cr-clip-reason",
                platform="youtube",
                status=clip_status,
                caption_text="Clip reason check #Ad",
                title="Clip reason check",
                duration_s=duration_s,
                path=dst,
            )
            _sh.copyfile(video_src, dst)
        finally:
            conn.close()
        raw = _load_accounts_yaml(home)
        for row in raw["accounts"]:
            row["created_at"] = "2026-10-01"
        (home / "accounts.yaml").write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        return home, events

    # Positive control: valid vertical 25s clip passes dry-run in the same setup.
    h_ok, ev_ok = _seed("ctrl_ok", video_src=good_mp4)
    r_ok = kit.run_hook(
        h_ok,
        ["post-now", "--clip", "clip-target", "--account", "yt1", "--dry-run"],
        fake_upload=True,
        extra_env=env,
        upload_events=ev_ok,
    )
    assert r_ok["ok"] is True, f"{case_name} control valid clip should pass dry-run: {r_ok!r}"

    if case_name == "already_posted_video":
        home = tmp_path / "already_posted_video"
        ev_first = tmp_path / "already_posted_first.jsonl"
        ev_second = tmp_path / "already_posted_second.jsonl"
        _cfg, conn = kit.seed_real_home(
            home,
            active_hours="00:00-23:59",
            paid_per_day=2,
            min_gap_between_posts_min=15,
        )
        conn.close()
        raw = _load_accounts_yaml(home)
        for row in raw["accounts"]:
            row["created_at"] = "2026-10-01"
        raw["accounts"].append(
            {"id": "yt2", "platform": "youtube", "handle": "uij_yt2", "active": True, "created_at": "2026-10-01"}
        )
        (home / "accounts.yaml").write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        sha = _hl.sha256(good_mp4.read_bytes()).hexdigest()
        good_mp4.with_suffix(".evidence.json").write_text(
            json.dumps(
                {
                    "clip_sha256": sha,
                    "layers": [{"type": "card", "start_s": 0.5, "end_s": 4.0, "text": "Info", "adds_info": True}],
                }
            ),
            encoding="utf-8",
        )
        q1 = kit.run_hook(
            home, ["clip-queue", "--file", str(good_mp4), "--account", "yt1", "--title", "First copy"], extra_env=env
        )
        q2 = kit.run_hook(
            home, ["clip-queue", "--file", str(good_mp4), "--account", "yt2", "--title", "Second copy"], extra_env=env
        )
        assert q1["ok"] is True and q2["ok"] is True, f"clip-queue failed: {q1!r} {q2!r}"
        r1 = kit.run_hook(
            home,
            ["post-now", "--clip", q1["clip_id"], "--account", "yt1"],
            fake_upload=True,
            extra_env=env,
            upload_events=ev_first,
        )
        assert r1["ok"] is True, f"first post failed: {r1!r}"
        r2 = kit.run_hook(
            home,
            ["post-now", "--clip", q2["clip_id"], "--account", "yt2"],
            fake_upload=True,
            extra_env=env,
            upload_events=ev_second,
        )
        _assert_own_clip_reason(r2, case_name, r"already|posted|duplicate|same\s+video")
        assert kit.read_jsonl(ev_second) == []
        return

    if case_name == "not_vertical":
        bad_mp4 = _make_real_mp4(tmp_path / "bad_horizontal.mp4", width=640, height=360, seconds=25)
        opts: dict[str, Any] = dict(video_src=bad_mp4, duration_s=25.0)
        expected_re = r"vertical|640x360|portrait|landscape"
    elif case_name == "too_short":
        bad_mp4 = _make_real_mp4(tmp_path / "bad_short.mp4", width=720, height=1280, seconds=2)
        opts = dict(video_src=bad_mp4, duration_s=2.0, min_length_s=15.0)
        expected_re = r"short|duration|second|length"
    elif case_name == "on_hold":
        opts = dict(video_src=good_mp4, duration_s=25.0, clip_status="excluded")
        expected_re = r"hold|held|excluded|dropped"
    else:
        opts = dict(video_src=good_mp4, duration_s=25.0, campaign_status="done", intake_open=False)
        expected_re = r"campaign|ended|closed|over|finished|done"

    h_bad, ev_bad = _seed(case_name, **opts)
    r_bad = kit.run_hook(
        h_bad,
        ["post-now", "--clip", "clip-target", "--account", "yt1"],
        fake_upload=True,
        extra_env=env,
        upload_events=ev_bad,
    )
    _assert_own_clip_reason(r_bad, case_name, expected_re)
    assert kit.read_jsonl(ev_bad) == []
