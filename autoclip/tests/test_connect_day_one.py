"""Tests for CP4 (newAccount -> created_at persistence) and CP5 (warm-up display vs pacing limits)."""
from __future__ import annotations

import contextlib
import io
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from autoclip import appbridge, appdata, config, connect_browser, connect_setup, db, signin
from autoclip.post import pacing


# ---- Minimal page stand-in for CP4 sign-in completion (real signin_worker + real accounts.yaml) ----


class _BodyLocator:
    def inner_text(self, timeout: int = 1000) -> str:
        return ""


class _SignedInPage:
    def __init__(self, url: str):
        self.url = url

    def is_closed(self) -> bool:
        return False

    def wait_for_timeout(self, ms: int) -> None:
        return None

    def locator(self, _selector: str) -> _BodyLocator:
        return _BodyLocator()


def _run_signin(home: Path, monkeypatch, payload: dict, *, seen_handle: str,
                seen_uid: str | None = None, channel_id: str | None = None) -> dict:
    """Drive the real connect_setup.signin_worker through to account save."""
    cfg = config.load(home)
    platform = payload["target"]
    seen: dict = {"handle": seen_handle}
    if platform == "youtube" and channel_id:
        seen["channel_id"] = channel_id
        seen["platform_user_id"] = channel_id
    elif seen_uid:
        seen["platform_user_id"] = seen_uid
        if platform == "instagram":
            seen["instagram_user_id"] = seen_uid

    @contextlib.contextmanager
    def _fake_open_profile(_cfg, _profile, entry, **_kw):
        yield object(), _SignedInPage(entry)

    monkeypatch.setattr(connect_browser, "open_profile", _fake_open_profile)
    monkeypatch.setattr(connect_browser, "go", lambda page, url: None)
    monkeypatch.setattr(signin, "inspect_signin_page", lambda plat, ctx, page: ("signed_in", dict(seen)))

    # Keep _Input open until signin_worker finishes (simulating desktop keeping stdin open).
    class _OpenInput:
        def __init__(self):
            import queue
            import threading

            self.code = queue.Queue(maxsize=1)
            self.waiting = threading.Event()
            self.closed = threading.Event()

    monkeypatch.setattr(connect_setup, "_Input", _OpenInput)
    monkeypatch.setattr(connect_setup, "DEADLINE_S", 5)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        connect_setup.signin_worker(cfg, dict(payload))

    ack = json.loads(buf.getvalue().strip().splitlines()[0])
    assert ack == {"ok": True}, f"unexpected signin_worker ack: {ack}"
    st = connect_setup.status(cfg)
    assert st["ok"] is True
    attempt = next(a for a in st["attempts"] if a["session"] == payload["session"])
    return attempt


def _raw_accounts(home: Path) -> list[dict]:
    doc = yaml.safe_load((home / "accounts.yaml").read_text(encoding="utf-8")) or {}
    return list(doc.get("accounts") or [])


# ---- CP4: newAccount true saves created_at as today; without it none; never overwrites existing ----


def test_cp4_new_account_true_saves_created_at_as_today(tmp_path: Path, monkeypatch):
    """CP4a: sign_in with newAccount true saves created_at as today for a new account."""
    home = tmp_path / "home_new_true"
    home.mkdir()
    session = str(uuid.uuid4())
    attempt = _run_signin(
        home,
        monkeypatch,
        {
            "kind": "sign_in",
            "target": "instagram",
            "session": session,
            "manual": True,
            "newAccount": True,
        },
        seen_handle="fresh_ig",
        seen_uid="ig_uid_1001",
    )
    assert attempt["status"] == "connected", f"expected connected, got {attempt}"
    rows = _raw_accounts(home)
    assert len(rows) == 1
    assert rows[0]["handle"] == "fresh_ig"
    assert str(rows[0].get("created_at")) == date.today().isoformat()


@pytest.mark.parametrize("extra", [{}, {"newAccount": False}])
def test_cp4_without_new_account_true_saves_no_created_at(tmp_path: Path, monkeypatch, extra: dict):
    """CP4b: sign_in without newAccount true does not save created_at."""
    home = tmp_path / f"home_new_absent_{len(extra)}"
    home.mkdir()
    session = str(uuid.uuid4())
    attempt = _run_signin(
        home,
        monkeypatch,
        {
            "kind": "sign_in",
            "target": "tiktok",
            "session": session,
            "manual": True,
            **extra,
        },
        seen_handle="aged_tt",
        seen_uid="tt_uid_2002",
    )
    assert attempt["status"] == "connected", f"expected connected, got {attempt}"
    rows = _raw_accounts(home)
    assert len(rows) == 1
    assert rows[0]["handle"] == "aged_tt"
    assert "created_at" not in rows[0] or rows[0]["created_at"] in (None, "")
    assert rows[0].get("connected_at") == date.today().isoformat()


def test_cp4_new_account_true_never_overwrites_existing_created_at(tmp_path: Path, monkeypatch):
    """CP4c: signing in again with newAccount true never overwrites an existing created_at."""
    home = tmp_path / "home_existing"
    home.mkdir()
    profile = home / "profiles" / "yt_old"
    profile.mkdir(parents=True)
    original_created = "2026-01-15"
    channel_id = "UC" + "a" * 22
    (home / "accounts.yaml").write_text(
        yaml.safe_dump(
            {
                "accounts": [
                    {
                        "id": "yt_old",
                        "platform": "youtube",
                        "handle": "older_channel",
                        "channel_id": channel_id,
                        "profile_dir": "profiles/yt_old",
                        "active": True,
                        "posting": False,
                        "created_at": original_created,
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    session = str(uuid.uuid4())
    attempt = _run_signin(
        home,
        monkeypatch,
        {
            "kind": "sign_in",
            "target": "youtube",
            "session": session,
            "accountId": "yt_old",
            "manual": True,
            "newAccount": True,
        },
        seen_handle="older_channel",
        channel_id=channel_id,
    )
    assert attempt["status"] == "connected", f"expected connected, got {attempt}"
    rows = _raw_accounts(home)
    assert len(rows) == 1
    assert str(rows[0].get("created_at")) == original_created

    # Even a new-card sign-in (accountId omitted) for the same existing account must not overwrite created_at.
    attempt2 = _run_signin(
        home,
        monkeypatch,
        {
            "kind": "sign_in",
            "target": "youtube",
            "session": str(uuid.uuid4()),
            "manual": True,
            "newAccount": True,
        },
        seen_handle="older_channel",
        channel_id=channel_id,
    )
    assert attempt2["status"] == "failed"
    rows2 = _raw_accounts(home)
    assert len(rows2) == 1
    assert str(rows2[0].get("created_at")) == original_created


# ---- CP5: warm-up display counts vs unchanged pacing decisions ----


def _make_home_with_accounts(tmp_path: Path, name: str, accounts: list[dict]) -> config.Config:
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    for row in accounts:
        (home / row["profile_dir"]).mkdir(parents=True, exist_ok=True)
    doc = {
        "settings": {"timezone": "UTC"},
        "accounts": accounts,
    }
    (home / "accounts.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    cfg = config.load(home)
    conn = db.connect(cfg)
    conn.close()
    return cfg


def _at_utc(d: date, hour: int = 12) -> datetime:
    return datetime(d.year, d.month, d.day, hour, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("platform", "connected_total", "created_total"),
    [
        ("tiktok", 5, 8),
        ("instagram", 5, 8),
        ("youtube", 4, 7),
    ],
)
def test_cp5_warmup_display_connected_only_vs_created_today(
    tmp_path: Path, platform: str, connected_total: int, created_total: int
):
    """CP5a: connected_at-only starts at day 1 of remaining ramp (5 for TikTok/IG, 4 for YouTube),
    counts up each day, then disappears; created_at today starts at day 1 of 8 (YouTube 1 of 7)."""
    day0 = date(2026, 12, 28)
    cfg = _make_home_with_accounts(
        tmp_path,
        f"warmup_{platform}",
        [
            {
                "id": f"{platform}_conn",
                "platform": platform,
                "handle": f"{platform}_conn_h",
                "profile_dir": f"profiles/{platform}_conn",
                "active": True,
                "posting": True,
                "active_hours": [9, 21],
                "connected_at": day0.isoformat(),
            },
            {
                "id": f"{platform}_new",
                "platform": platform,
                "handle": f"{platform}_new_h",
                "profile_dir": f"profiles/{platform}_new",
                "active": True,
                "posting": True,
                "active_hours": [9, 21],
                "created_at": day0.isoformat(),
            },
        ],
    )
    conn_acct = cfg.account(f"{platform}_conn")
    new_acct = cfg.account(f"{platform}_new")
    assert conn_acct is not None and new_acct is not None

    # Connected-only account: day 1..connected_total, then (None, None).
    for offset in range(connected_total):
        now = _at_utc(day0 + timedelta(days=offset))
        assert appdata.warmup_progress(cfg, conn_acct, now) == (offset + 1, connected_total)
    assert appdata.warmup_progress(cfg, conn_acct, _at_utc(day0 + timedelta(days=connected_total))) == (None, None)

    # New account (created_at today): day 1..created_total, then (None, None).
    for offset in range(created_total):
        now = _at_utc(day0 + timedelta(days=offset))
        assert appdata.warmup_progress(cfg, new_acct, now) == (offset + 1, created_total)
    assert appdata.warmup_progress(cfg, new_acct, _at_utc(day0 + timedelta(days=created_total))) == (None, None)

    # Verify the public app status bridge exposes the same warm-up display values on day 0.
    status = appbridge.verb_status(cfg, now=_at_utc(day0))
    assert status["ok"] is True
    assert status["account_warmup"][f"{platform}_conn"] == {
        "warmup_day": 1,
        "warmup_days": connected_total,
    }
    assert status["account_warmup"][f"{platform}_new"] == {
        "warmup_day": 1,
        "warmup_days": created_total,
    }


@pytest.mark.parametrize("platform", ["tiktok", "instagram", "youtube"])
def test_cp5_pacing_limits_unchanged_between_connected_only_and_created_today(tmp_path: Path, platform: str):
    """CP5b: posting limits in autoclip.post.pacing stay unchanged: connected_at-only matches
    an account created 3 days earlier (CA1), while created_at today follows the full day-0 ramp."""
    day0 = date(2026, 12, 28)
    cfg = _make_home_with_accounts(
        tmp_path,
        f"pacing_{platform}",
        [
            {
                "id": f"{platform}_conn",
                "platform": platform,
                "handle": f"{platform}_conn_h",
                "profile_dir": f"profiles/{platform}_conn",
                "active": True,
                "posting": True,
                "active_hours": [9, 21],
                "connected_at": day0.isoformat(),
            },
            {
                "id": f"{platform}_ref3",
                "platform": platform,
                "handle": f"{platform}_ref3_h",
                "profile_dir": f"profiles/{platform}_ref3",
                "active": True,
                "posting": True,
                "active_hours": [9, 21],
                "created_at": (day0 - timedelta(days=3)).isoformat(),
            },
            {
                "id": f"{platform}_new",
                "platform": platform,
                "handle": f"{platform}_new_h",
                "profile_dir": f"profiles/{platform}_new",
                "active": True,
                "posting": True,
                "active_hours": [9, 21],
                "created_at": day0.isoformat(),
            },
        ],
    )
    conn_acct = cfg.account(f"{platform}_conn")
    ref3_acct = cfg.account(f"{platform}_ref3")
    new_acct = cfg.account(f"{platform}_new")
    assert conn_acct is not None and ref3_acct is not None and new_acct is not None

    with db.connect(cfg) as conn:
        # Every day across the entire ramp, connected_at-only keeps the exact same daily_cap
        # and postability as created_at = day0 - 3 (CA1).
        for offset in range(10):
            d = day0 + timedelta(days=offset)
            now = _at_utc(d, hour=10)
            cap_conn = pacing.daily_cap(conn_acct, d, conn, cfg)
            cap_ref3 = pacing.daily_cap(ref3_acct, d, conn, cfg)
            assert cap_conn == cap_ref3, f"{platform} day+{offset}: connected_at cap {cap_conn} != ref3 {cap_ref3}"

            slot_conn = pacing.next_slot(conn, cfg, conn_acct.id, now)
            slot_ref3 = pacing.next_slot(conn, cfg, ref3_acct.id, now)
            assert (slot_conn is not None) == (slot_ref3 is not None)

        # Compare connected_at-only vs created_at today on day 0..2:
        for offset in range(3):
            d = day0 + timedelta(days=offset)
            now = _at_utc(d, hour=10)
            cap_conn = pacing.daily_cap(conn_acct, d, conn, cfg)
            cap_new = pacing.daily_cap(new_acct, d, conn, cfg)
            slot_conn = pacing.next_slot(conn, cfg, conn_acct.id, now)
            slot_new = pacing.next_slot(conn, cfg, new_acct.id, now)
            if platform == "youtube":
                assert cap_conn == 2
                assert cap_new == 1
                assert slot_conn is not None
                assert slot_new is not None
            elif platform == "tiktok":
                assert cap_conn == 2
                assert cap_new == 0
                assert slot_conn is not None
                assert slot_new is None
            else:
                assert cap_conn == 1
                assert cap_new == 0
                assert slot_conn is not None
                assert slot_new is None

        # After the ramp finishes: connected_at-only reaches steady state 3 days earlier than created_at today.
        if platform == "tiktok":
            assert pacing.daily_cap(conn_acct, day0 + timedelta(days=4), conn, cfg) == 2
            assert pacing.daily_cap(conn_acct, day0 + timedelta(days=5), conn, cfg) == 3
            assert pacing.daily_cap(new_acct, day0 + timedelta(days=7), conn, cfg) == 2
            assert pacing.daily_cap(new_acct, day0 + timedelta(days=8), conn, cfg) == 3
        elif platform == "youtube":
            assert pacing.daily_cap(conn_acct, day0 + timedelta(days=3), conn, cfg) == 2
            assert pacing.daily_cap(conn_acct, day0 + timedelta(days=4), conn, cfg) == 3
            assert pacing.daily_cap(new_acct, day0 + timedelta(days=6), conn, cfg) == 2
            assert pacing.daily_cap(new_acct, day0 + timedelta(days=7), conn, cfg) == 3
