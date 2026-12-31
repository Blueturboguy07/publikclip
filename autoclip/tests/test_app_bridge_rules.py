"""Behavioral tests for every desktop app bridge invariant AB1 through AB12.

Written strictly from docs/INVARIANTS.md (AB1 to AB12), PLAN.md, and public entry points.
Uses injectable openers, spawners, and process list providers so no real browser, network,
external process, or ~/.autoclip is ever touched.
"""
from __future__ import annotations

import argparse
import importlib
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from winkit import install_fake_win_proc_tools, unreadable_file
from abkit import (
    ACCOUNT_KEYS,
    BOT_KEYS,
    FakePage,
    FakeSpawner,
    acct_by_id,
    bot_pid_record,
    make_instagram_page,
    make_old_state_db,
    make_opener,
    make_youtube_page,
    seed_profile_dir,
    assert_readonly_sqlite_snapshot,
    hold_loop_lock,
    snapshot_dir,
)
from conftest import iso, make_campaign

NOW = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)
OLD = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)


def _write_yaml(home: Path, text: str) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    p = home / "accounts.yaml"
    p.write_text(text, encoding="utf-8")
    return p


def _make_cfg(home: Path, accounts_yaml: str | None = None):
    from autoclip import config

    home.mkdir(parents=True, exist_ok=True)
    if accounts_yaml is not None:
        _write_yaml(home, accounts_yaml)
    return config.load(home)


def _seed_account_yaml(
    *,
    acct_id: str = "ig_one",
    platform: str = "instagram",
    handle: str = "creator_one",
    active: bool = True,
    posting: bool | None = False,
    channel_id: str | None = None,
    profile_dir: str | None = None,
    created_at: str = "2026-11-01",
    extra: str = "",
) -> str:
    pdir = profile_dir or f"profiles/{acct_id}"
    quoted_handle = json.dumps(handle)
    lines = [
        "settings:",
        "  llm: claude",
        "accounts:",
        f"  - id: {acct_id}",
        f"    platform: {platform}",
        f"    handle: {quoted_handle}",
        "    niche: podcasts",
        f"    created_at: {created_at}",
        f"    profile_dir: {json.dumps(pdir)}",
        '    active_hours: "00:00-23:59"',
        f"    active: {'true' if active else 'false'}",
    ]
    if posting is not None:
        lines.append(f"    posting: {'true' if posting else 'false'}")
    if channel_id is not None:
        lines.append(f"    channel_id: {channel_id}")
    if extra:
        lines.append(extra)
    return "\n".join(lines) + "\n"


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except OSError as exc:
        if sys.platform == "win32":
            pytest.skip(f"symlink creation requires privilege on Windows: {exc}")
        raise


# ---------------------------------------------------------------------------
# AB2: Read-only status, running state from procs, unknown is None
# ---------------------------------------------------------------------------

def test_ab2_running_state_comes_strictly_from_procs_and_bot_pid(tmp_path):
    from autoclip import appbridge

    home = tmp_path / "status_home"
    cfg = _make_cfg(home, _seed_account_yaml(posting=True))

    # 1. Process inspection unavailable -> running is None (never False)
    r_none = appbridge.verb_status(cfg, now=NOW, procs=lambda: None)
    assert r_none["ok"] is True
    assert BOT_KEYS <= set(r_none["bot"].keys())
    assert r_none["bot"]["running"] is None
    assert r_none["bot"]["pid"] is None

    # 2. Empty process list -> running is False
    r_empty = appbridge.verb_status(cfg, now=NOW, procs=lambda: [])
    assert r_empty["bot"]["running"] is False
    assert r_empty["bot"]["pid"] is None
    assert r_empty["bot"]["posting_on"] is True

    # 3. Only another home's loop is running -> running is False
    other = tmp_path / "other_home"
    other.mkdir()
    r_other = appbridge.verb_status(
        cfg,
        now=NOW,
        procs=lambda: [(99991, f"{sys.executable} -m autoclip loop --home {other.resolve()}")],
    )
    assert r_other["bot"]["running"] is False
    assert r_other["bot"]["pid"] is None

    # 4. Our home's loop is running -> running is True with pid
    r_ours = appbridge.verb_status(
        cfg,
        now=NOW,
        procs=lambda: [(77771, f"{sys.executable} -m autoclip loop --home {home.resolve()}")],
    )
    assert r_ours["bot"]["running"] is True
    assert r_ours["bot"]["pid"] == 77771


def test_ab2_running_state_recognizes_home_path_with_spaces_from_ps_cmdline(tmp_path):
    """ps prints argv joined by spaces without quoting; status must recognize its own home with spaces."""
    from autoclip import appbridge

    home = tmp_path / "status home with spaces"
    cfg = _make_cfg(home, _seed_account_yaml(posting=True))
    ps_line = f"{sys.executable} -m autoclip loop --home {home.resolve()}"
    res = appbridge.verb_status(cfg, now=NOW, procs=lambda: [(77772, ps_line)])
    assert res["bot"]["running"] is True
    assert res["bot"]["pid"] == 77772


def test_ab2_status_never_opens_loop_lock(tmp_path, monkeypatch):
    from autoclip import appbridge

    home = tmp_path / "nolock home"
    cfg = _make_cfg(home, _seed_account_yaml(posting=False))
    lock_path = home / "loop.lock"
    lock_path.write_text("lock", encoding="utf-8")

    real_open = open
    opened_lock: list[str] = []

    def spy_open(file, *a, **k):
        if Path(str(file)).name == "loop.lock":
            opened_lock.append(str(file))
        return real_open(file, *a, **k)

    monkeypatch.setattr("builtins.open", spy_open)
    res = appbridge.verb_status(cfg, now=NOW, procs=lambda: [])
    assert res["ok"] is True
    assert opened_lock == [], f"AB2 violation: status opened loop.lock: {opened_lock}"


# ---------------------------------------------------------------------------
# AB3: Account.posting default True, account-add writes posting=False, 3 gates
# ---------------------------------------------------------------------------

def test_ab3_missing_posting_defaults_true_and_account_add_writes_false(tmp_path):
    from autoclip import appbridge, config

    home = tmp_path / "ab3 defaults"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="legacy_ig", posting=None))
    assert acct_by_id(cfg, "legacy_ig").posting is True

    res = appbridge.verb_account_add(cfg, platform="instagram", handle="fresh_creator")
    assert res["ok"] is True
    new_id = res["account"]["id"]
    assert res["account"]["active"] is True
    assert res["account"]["posting"] is False

    reloaded = config.load(home)
    assert acct_by_id(reloaded, "legacy_ig").posting is True
    assert acct_by_id(reloaded, new_id).active is True
    assert acct_by_id(reloaded, new_id).posting is False


def test_ab3_posting_false_and_wrong_account_gate_all_three_posting_paths(tmp_path, browser):
    from autoclip import appbridge, appdata, config, db, loop, post

    home = tmp_path / "ab3 gates"
    _write_yaml(
        home,
        "settings:\n  llm: claude\naccounts:\n"
        "  - id: ig_off\n"
        "    platform: instagram\n"
        "    handle: off_user\n"
        "    niche: podcasts\n"
        "    created_at: 2026-11-01\n"
        "    profile_dir: profiles/ig_off\n"
        '    active_hours: "00:00-23:59"\n'
        "    active: true\n"
        "    posting: false\n"
        "  - id: ig_wrong\n"
        "    platform: instagram\n"
        "    handle: right_user\n"
        "    niche: podcasts\n"
        "    created_at: 2026-11-01\n"
        "    profile_dir: profiles/ig_wrong\n"
        '    active_hours: "00:00-23:59"\n'
        "    active: true\n"
        "    posting: true\n"
        "  - id: ig_ok\n"
        "    platform: instagram\n"
        "    handle: ok_user\n"
        "    niche: podcasts\n"
        "    created_at: 2026-11-01\n"
        "    profile_dir: profiles/ig_ok\n"
        '    active_hours: "00:00-23:59"\n'
        "    active: true\n"
        "    posting: true\n",
    )
    seed_profile_dir(home, "profiles/ig_wrong")
    cfg = config.load(home)
    conn = db.connect(cfg)
    try:
        wrong_page = make_instagram_page(handle="somebody_else")
        chk = appbridge.verb_account_check(cfg, account_id="ig_wrong", opener=make_opener(wrong_page), now=NOW)
        assert chk["ok"] is True
        assert chk["state"] == "wrong_account"
        assert db.account_wrong_account(conn, "ig_wrong") is True
        assert db.account_wrong_account(conn, "ig_ok") is False

        # Control: ig_ok is ready
        assert loop.account_ready(conn, cfg, acct_by_id(cfg, "ig_ok"), NOW) is None

        # Gate 1: loop.account_ready blocks both posting=False and wrong_account
        reason_off = loop.account_ready(conn, cfg, acct_by_id(cfg, "ig_off"), NOW)
        reason_wrong = loop.account_ready(conn, cfg, acct_by_id(cfg, "ig_wrong"), NOW)
        assert reason_off is not None and str(reason_off).strip(), "AB3: posting=False must block loop.account_ready"
        assert reason_wrong is not None and str(reason_wrong).strip(), "AB3: wrong_account must block loop.account_ready"

        # Gate 2: post.post refuses both without touching the browser
        vid = home / "sample.mp4"
        vid.write_bytes(b"fake-video-bytes")
        browser.reset()
        pr_off = post.post(cfg, "instagram", "ig_off", vid, "Hello", ["#pod"], None, "idem-off-1")
        assert getattr(pr_off, "status", None) != "published", f"AB3: posting=False posted: {pr_off!r}"
        assert not browser.touched, "AB3: posting=False touched the browser"

        browser.reset()
        pr_wrong = post.post(cfg, "instagram", "ig_wrong", vid, "Hello", ["#pod"], None, "idem-wrong-1")
        assert getattr(pr_wrong, "status", None) != "published", f"AB3: wrong_account posted: {pr_wrong!r}"
        assert not browser.touched, "AB3: wrong_account touched the browser"

        # Gate 3: appdata.next_slot_at returns None for both
        assert appdata.next_slot_at(conn, cfg, acct_by_id(cfg, "ig_off"), NOW) is None
        assert appdata.next_slot_at(conn, cfg, acct_by_id(cfg, "ig_wrong"), NOW) is None
    finally:
        conn.close()


def test_ab3_wrong_account_hides_an_otherwise_available_slot(tmp_path, monkeypatch):
    from autoclip import appbridge, appdata, db
    from autoclip.post import pacing

    home = tmp_path / "home"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig", handle="right_user", posting=True))
    seed_profile_dir(home, "profiles/ig")
    account = acct_by_id(cfg, "ig")
    slot = NOW + timedelta(days=1)
    monkeypatch.setattr(pacing, "explain_next_slot", lambda *_args: (slot, ""))
    conn = db.connect(cfg)
    try:
        assert appdata.next_slot_at(conn, cfg, account, NOW) == iso(slot)
        result = appbridge.verb_account_check(
            cfg, account_id=account.id, opener=make_opener(make_instagram_page(handle="other_user")), now=NOW
        )
        assert result["state"] == "wrong_account"
        assert appdata.next_slot_at(conn, cfg, account, NOW) is None
    finally:
        conn.close()


def test_ob6_posting_enable_requires_a_matching_account_check(tmp_path):
    from autoclip import appbridge, config

    home = tmp_path / "home"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig", handle="right_user", posting=False))
    seed_profile_dir(home, "profiles/ig")
    wrong = appbridge.verb_account_check(
        cfg, account_id="ig", opener=make_opener(make_instagram_page(handle="other_user")), now=NOW
    )
    assert wrong["state"] == "wrong_account"

    refused = appbridge.verb_account_set(cfg, account_id="ig", posting=True)
    assert refused["ok"] is False
    assert refused["code"] == "wrong_account"
    assert config.load(home).account("ig").posting is False

    right = appbridge.verb_account_check(
        cfg, account_id="ig", opener=make_opener(make_instagram_page(handle="right_user")),
        now=NOW + timedelta(minutes=1)
    )
    assert right["state"] == "connected"
    assert appbridge.verb_account_set(cfg, account_id="ig", posting=True)["ok"] is True
    assert config.load(home).account("ig").posting is True


# ---------------------------------------------------------------------------
# AB4: Never claim connected from cookies alone
# ---------------------------------------------------------------------------

def test_ab4_cookies_and_profile_dir_alone_never_make_account_connected(tmp_path):
    from autoclip import appbridge, db

    home = tmp_path / "ab4 cookies"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_cook", posting=False))
    prof = home / "profiles" / "ig_cook"
    (prof / "Default" / "Network").mkdir(parents=True)
    (prof / "Default" / "Cookies").write_bytes(b"SQLite format 3\x00fake-cookies")
    (prof / "Default" / "Network" / "Cookies").write_bytes(b"SQLite format 3\x00fake-cookies")
    (prof / "Local State").write_text('{"os_crypt":{}}', encoding="utf-8")

    conn = db.connect(cfg)
    conn.close()

    st = appbridge.verb_status(cfg, now=NOW, procs=lambda: [])
    assert st["ok"] is True
    acct = st["accounts"][0]
    assert acct["state"] == "not_connected", f"AB4 violation: cookies made state={acct['state']!r}"
    assert acct["state_why"] == "Not checked yet"


def test_ab4_connected_requires_check_or_published_post_after_login_required(tmp_path):
    from autoclip import appbridge, db

    home = tmp_path / "ab4 timeline"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_t", handle="real_handle", posting=False))
    seed_profile_dir(home, "profiles/ig_t")
    conn = db.connect(cfg)
    try:
        # Unpublished / null-URL post must NOT make account connected.
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("c1", "ig_t", "instagram", "k1", "published", None, iso(NOW - timedelta(hours=5))),
        )
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("c2", "ig_t", "instagram", "k2", "failed_safe", "https://instagram.com/reel/x/", iso(NOW - timedelta(hours=4))),
        )
        conn.commit()
        st0 = appbridge.verb_status(cfg, now=NOW, procs=lambda: [])
        assert st0["accounts"][0]["state"] == "not_connected"

        # Confirmed published post with non-null post_url -> connected.
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("c3", "ig_t", "instagram", "k3", "published", "https://www.instagram.com/reel/OK1/", iso(NOW - timedelta(hours=3))),
        )
        conn.commit()
        st1 = appbridge.verb_status(cfg, now=NOW, procs=lambda: [])
        assert st1["accounts"][0]["state"] == "connected"

        # Later login_required event invalidates the earlier published post.
        db.record_event(conn, "ig_t", "login_required", "session expired", ts=NOW - timedelta(hours=2))
        st2 = appbridge.verb_status(cfg, now=NOW, procs=lambda: [])
        assert st2["accounts"][0]["state"] != "connected", f"AB4: login_required must clear connected: {st2['accounts'][0]}"

        # Later valid stored check restores connected.
        ok_page = make_instagram_page(handle="real_handle")
        chk = appbridge.verb_account_check(cfg, account_id="ig_t", opener=make_opener(ok_page), now=NOW - timedelta(hours=1))
        assert chk["ok"] is True and chk["state"] == "connected"
        st3 = appbridge.verb_status(cfg, now=NOW, procs=lambda: [])
        assert st3["accounts"][0]["state"] == "connected"

        # Active block event overrides connected.
        db.record_event(conn, "ig_t", "challenge", "checkpoint", ts=NOW - timedelta(minutes=30))
        st4 = appbridge.verb_status(cfg, now=NOW, procs=lambda: [])
        assert st4["accounts"][0]["state"] != "connected", f"AB4: active block must override connected: {st4['accounts'][0]}"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AB5: Whole-file verified atomic YAML edits & fallback on flow-style YAML
# ---------------------------------------------------------------------------

def test_ab5_flow_style_yaml_still_produces_exact_expected_document(tmp_path):
    """When line-level comment-preserving edit cannot match flow-style YAML, AB5 falls back to full safe_dump."""
    from autoclip import appbridge

    home = tmp_path / "ab5 flow"
    yfile = _write_yaml(
        home,
        "settings: {llm: claude, timezone: UTC}\n"
        "accounts: [{id: a1, platform: instagram, handle: h1, profile_dir: profiles/a1, active: true, posting: false}]\n",
    )
    appbridge.yaml_update_account(yfile, "a1", {"active": False, "handle": "h1_new"})
    appbridge.yaml_set_setting(yfile, "llm", "ollama")
    appbridge.yaml_add_account(
        yfile,
        {"id": "a2", "platform": "youtube", "handle": "yt_h2", "profile_dir": "profiles/a2", "active": True, "posting": False},
    )
    doc = yaml.safe_load(yfile.read_text(encoding="utf-8"))
    assert doc["settings"] == {"llm": "ollama", "timezone": "UTC"}
    by_id = {a["id"]: a for a in doc["accounts"]}
    assert by_id["a1"]["active"] is False
    assert by_id["a1"]["handle"] == "h1_new"
    assert by_id["a2"]["platform"] == "youtube"
    assert appbridge.yaml_remove_account(yfile, "a1") is True
    assert appbridge.yaml_remove_account(yfile, "does_not_exist") is False
    doc2 = yaml.safe_load(yfile.read_text(encoding="utf-8"))
    assert [a["id"] for a in doc2["accounts"]] == ["a2"]


# ---------------------------------------------------------------------------
# AB6: Separate account-add and detached account-connect (+ TikTok lazy import)
# ---------------------------------------------------------------------------

def test_ab6_account_connect_spawns_detached_and_respects_chrome_busy(tmp_path, monkeypatch):
    from autoclip import appbridge
    from autoclip.post import browser as B

    home = tmp_path / "ab6 connect"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_c", platform="instagram", handle="conn_user"))
    spawner = FakeSpawner(pid=616161)

    # 1. Missing account -> fails without spawning
    r_miss = appbridge.verb_account_connect(cfg, account_id="nope", spawner=spawner)
    assert r_miss["ok"] is False
    assert spawner.calls == []

    # 2. Chrome holds profile -> refuses without spawning
    monkeypatch.setattr(B, "chrome_holds_profile", lambda _p: True)
    r_busy = appbridge.verb_account_connect(cfg, account_id="ig_c", spawner=spawner)
    assert r_busy["ok"] is False
    assert spawner.calls == []

    # 3. Profile free -> spawns via spawner(cfg, profile_dir, login_url) and returns {ok: true, started: true}
    monkeypatch.setattr(B, "chrome_holds_profile", lambda _p: False)
    r_ok = appbridge.verb_account_connect(cfg, account_id="ig_c", spawner=spawner)
    assert r_ok["ok"] is True
    assert r_ok.get("started") is True
    assert len(spawner.calls) == 1
    args, _kw = spawner.calls[0]
    assert len(args) == 3, f"expected spawner(cfg, profile_dir, login_url), got {args!r}"
    assert Path(args[1]).resolve() == (home / "profiles" / "ig_c").resolve()
    assert "instagram.com" in str(args[2])


def test_ab6_tiktok_missing_vs_broken_vs_present(tmp_path, monkeypatch):
    from autoclip import appbridge
    from autoclip.post import browser as B

    home = tmp_path / "ab6 tiktok"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="tt_1", platform="tiktok", handle="tt_creator"))
    monkeypatch.setattr(B, "chrome_holds_profile", lambda _p: False)

    real_find_spec = importlib.util.find_spec
    real_import = importlib.import_module

    # Case 1: autoclip.post.tiktok genuinely missing (find_spec returns None)
    monkeypatch.delitem(sys.modules, "autoclip.post.tiktok", raising=False)
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a, **k: None if name == "autoclip.post.tiktok" else real_find_spec(name, *a, **k),
    )
    r_missing = appbridge.verb_account_connect(cfg, account_id="tt_1", spawner=FakeSpawner())
    assert r_missing["ok"] is False
    assert r_missing["code"] == "tiktok_unavailable"
    assert r_missing["error"] == "TikTok is not in this version yet"

    # Case 2: autoclip.post.tiktok exists (find_spec non-None) but raises ImportError inside tiktok.py
    fake_spec = importlib.machinery.ModuleSpec("autoclip.post.tiktok", loader=None)
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a, **k: fake_spec if name == "autoclip.post.tiktok" else real_find_spec(name, *a, **k),
    )

    def broken_import(name, *a, **k):
        if name == "autoclip.post.tiktok":
            raise ImportError("No module named 'broken_internal_dep'")
        return real_import(name, *a, **k)

    monkeypatch.setattr(importlib, "import_module", broken_import)
    r_broken = appbridge.verb_account_connect(cfg, account_id="tt_1", spawner=FakeSpawner())
    assert r_broken["ok"] is False
    assert r_broken["code"] == "tiktok_load_failed", f"expected tiktok_load_failed, got {r_broken!r}"

    # Case 3: autoclip.post.tiktok exists and exposes open_signin_window(cfg, account_id)
    opened: list[tuple[object, str]] = []
    fake_mod = types.ModuleType("autoclip.post.tiktok")

    def _open_signin_window(c, acct_id):
        opened.append((c, acct_id))
        return {"ok": True, "started": True}

    fake_mod.open_signin_window = _open_signin_window
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, *a, **k: fake_mod if name == "autoclip.post.tiktok" else real_import(name, *a, **k),
    )
    monkeypatch.setitem(sys.modules, "autoclip.post.tiktok", fake_mod)
    sp = FakeSpawner(pid=626262)
    r_present = appbridge.verb_account_connect(cfg, account_id="tt_1", spawner=sp)
    assert r_present["ok"] is True
    assert r_present.get("started") is True
    assert opened == [(cfg, "tt_1")] or (len(sp.calls) == 1 and "tiktok.com" in str(sp.calls[0][0][2]))


# ---------------------------------------------------------------------------
# AB7: Account check, handle_seen honesty, wrong_account, handle change reset
# ---------------------------------------------------------------------------

def test_ab7_missing_profile_dir_returns_not_connected_without_opening_browser(tmp_path):
    from autoclip import appbridge

    home = tmp_path / "ab7 empty prof"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_empty", handle="demo_u", posting=False))
    opener_calls: list = []
    res = appbridge.verb_account_check(
        cfg, account_id="ig_empty", opener=make_opener(make_instagram_page(handle="demo_u"), calls=opener_calls), now=NOW
    )
    assert res["ok"] is True
    assert res["state"] == "not_connected"
    assert res["handle_seen"] is None
    assert opener_calls == []


def test_ab7_account_check_honest_handle_seen_and_wrong_account_lifecycle(tmp_path):
    from autoclip import appbridge, config, db

    home = tmp_path / "ab7 check"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_chk", handle="@MyCreator", posting=True))
    seed_profile_dir(home, "profiles/ig_chk")

    # 1. Case & leading @ ignored -> connected
    p_match = make_instagram_page(handle="mycreator")
    r1 = appbridge.verb_account_check(cfg, account_id="ig_chk", opener=make_opener(p_match), now=NOW)
    assert r1["ok"] is True
    assert r1["state"] == "connected"
    assert r1["handle_seen"] is not None and r1["handle_seen"].lstrip("@").lower() == "mycreator"

    conn = db.connect(cfg)
    try:
        assert db.account_wrong_account(conn, "ig_chk") is False
    finally:
        conn.close()

    # 2. Different signed-in handle -> wrong_account, handle_seen is page's handle (NEVER stored handle)
    p_wrong = make_instagram_page(handle="intruder_acct")
    r2 = appbridge.verb_account_check(cfg, account_id="ig_chk", opener=make_opener(p_wrong), now=NOW + timedelta(minutes=1))
    assert r2["ok"] is True
    assert r2["state"] == "wrong_account"
    assert r2["handle_seen"] is not None
    assert r2["handle_seen"].lstrip("@").lower() == "intruder_acct"
    assert r2["handle_seen"].lstrip("@").lower() != "mycreator"

    conn = db.connect(cfg)
    try:
        assert db.account_wrong_account(conn, "ig_chk") is True
    finally:
        conn.close()

    # 3. Signed-out login page -> handle_seen is None (NEVER stored handle)
    p_out = make_instagram_page(logged_out=True)
    r3 = appbridge.verb_account_check(cfg, account_id="ig_chk", opener=make_opener(p_out), now=NOW + timedelta(minutes=2))
    assert r3["ok"] is True
    assert r3["state"] != "connected"
    assert r3["handle_seen"] is None, f"AB7 violation: login page returned handle_seen={r3['handle_seen']!r}"

    # 4. Logged-in page where handle is unreadable -> handle_seen MUST be None (never stored handle)
    p_unread = make_instagram_page(handle=None)
    r4 = appbridge.verb_account_check(cfg, account_id="ig_chk", opener=make_opener(p_unread), now=NOW + timedelta(minutes=3))
    assert r4["ok"] is True
    assert r4["handle_seen"] is None, f"AB7 violation: unreadable handle fabricated {r4['handle_seen']!r}"

    # 5. Subsequent check seeing the right handle clears wrong_account
    r5 = appbridge.verb_account_check(cfg, account_id="ig_chk", opener=make_opener(p_match), now=NOW + timedelta(minutes=4))
    assert r5["ok"] is True and r5["state"] == "connected"
    conn = db.connect(cfg)
    try:
        assert db.account_wrong_account(conn, "ig_chk") is False
        assert db.account_check_record(conn, "ig_chk") is not None
    finally:
        conn.close()

    # 6. Changing only active via account-set preserves stored check
    r_act = appbridge.verb_account_set(cfg, account_id="ig_chk", active=False)
    assert r_act["ok"] is True
    conn = db.connect(cfg)
    try:
        assert db.account_check_record(conn, "ig_chk") is not None
    finally:
        conn.close()

    # 7. Changing handle via account-set clears stored check and forces posting=False
    cfg2 = config.load(home)
    r_chg = appbridge.verb_account_set(cfg2, account_id="ig_chk", handle="brand_new_handle", posting=True)
    assert r_chg["ok"] is True
    cfg3 = config.load(home)
    assert acct_by_id(cfg3, "ig_chk").handle == "brand_new_handle"
    assert acct_by_id(cfg3, "ig_chk").posting is False, "AB7 violation: handle change must force posting=False"
    conn = db.connect(cfg3)
    try:
        assert db.account_check_record(conn, "ig_chk") is None, "AB7 violation: handle change must clear stored check"
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("logged_in_handle", "expected_state"),
    [("different_user", "wrong_account"), ("tiktok_creator", "connected")],
)
def test_ab7_tiktok_uses_the_signed_in_handle_from_the_page(tmp_path, logged_in_handle, expected_state):
    from autoclip import appbridge

    home = tmp_path / "home"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="tt", platform="tiktok", handle="tiktok_creator"))
    seed_profile_dir(home, "profiles/tt")
    app_context = {"__DEFAULT_SCOPE__": {"webapp.app-context": {"user": {"uniqueId": logged_in_handle}}}}
    page = FakePage(
        url="https://www.tiktok.com/tiktokstudio/upload",
        html=f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{json.dumps(app_context)}</script>',
    )
    result = appbridge.verb_account_check(cfg, account_id="tt", opener=make_opener(page), now=NOW)
    assert result["ok"] is True
    assert result["handle_seen"] == logged_in_handle
    assert result["state"] == expected_state


def test_ab7_youtube_channel_id_mismatch_and_channel_id_change_resets_check(tmp_path):
    from autoclip import appbridge, config, db

    home = tmp_path / "ab7 yt"
    uc_expected = "UC1111111111111111111111"
    uc_other = "UC2222222222222222222222"
    cfg = _make_cfg(
        home,
        _seed_account_yaml(
            acct_id="yt_chk",
            platform="youtube",
            handle="yt_creator",
            channel_id=uc_expected,
            posting=True,
        ),
    )
    seed_profile_dir(home, "profiles/yt_chk")

    # Matching channel id -> connected
    p_ok = make_youtube_page(channel_id=uc_expected, handle="yt_creator")
    r_ok = appbridge.verb_account_check(cfg, account_id="yt_chk", opener=make_opener(p_ok), now=NOW)
    assert r_ok["ok"] is True and r_ok["state"] == "connected"

    # Mismatched channel id -> wrong_account
    p_bad = make_youtube_page(channel_id=uc_other, handle="other_yt")
    r_bad = appbridge.verb_account_check(cfg, account_id="yt_chk", opener=make_opener(p_bad), now=NOW + timedelta(minutes=1))
    assert r_bad["ok"] is True and r_bad["state"] == "wrong_account"

    # Changing channel_id via account-set clears check and forces posting=False
    r_set = appbridge.verb_account_set(cfg, account_id="yt_chk", channel_id=uc_other, posting=True)
    assert r_set["ok"] is True
    cfg2 = config.load(home)
    assert acct_by_id(cfg2, "yt_chk").posting is False
    conn = db.connect(cfg2)
    try:
        assert db.account_check_record(conn, "yt_chk") is None
        assert db.account_wrong_account(conn, "yt_chk") is False
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AB8: Safe account-remove (running bot, Chrome busy, --purge path safety)
# ---------------------------------------------------------------------------

def test_ab8_remove_refuses_when_bot_running_or_unknown_with_posting_on_or_chrome_busy(tmp_path, monkeypatch):
    from autoclip import appbridge
    from autoclip.post import browser as B

    home = tmp_path / "ab8_guards"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_rm", posting=True))
    yfile = home / "accounts.yaml"
    original = yfile.read_bytes()

    running_procs = lambda: [(88888, f"{sys.executable} -m autoclip loop --home {home.resolve()}")]
    monkeypatch.setattr(B, "chrome_holds_profile", lambda _p: False)

    # 1. Bot running + posting=True -> refuse before mutating YAML
    r1 = appbridge.verb_account_remove(cfg, account_id="ig_rm", procs=running_procs)
    assert r1["ok"] is False
    assert yfile.read_bytes() == original, "AB8 violation: YAML mutated when bot running with posting=True"
    assert any(w in (r1["code"] + " " + r1["error"]).lower() for w in ("bot", "run", "post"))

    # 2. Bot state unknown (procs=None) + posting=True -> refuse before mutating YAML
    r2 = appbridge.verb_account_remove(cfg, account_id="ig_rm", procs=lambda: None)
    assert r2["ok"] is False
    assert yfile.read_bytes() == original, "AB8 violation: YAML mutated when bot running state unknown"

    # 3. Chrome holds profile (even when bot stopped and posting=False) -> refuse before mutating YAML
    cfg_off = _make_cfg(home, _seed_account_yaml(acct_id="ig_rm", posting=False))
    orig_off = yfile.read_bytes()
    monkeypatch.setattr(B, "chrome_holds_profile", lambda _p: True)
    r3 = appbridge.verb_account_remove(cfg_off, account_id="ig_rm", procs=lambda: [])
    assert r3["ok"] is False
    assert yfile.read_bytes() == orig_off, "AB8 violation: YAML mutated when Chrome holds profile"
    assert any(w in (r3["code"] + " " + r3["error"]).lower() for w in ("chrome", "browser", "profile", "busy", "open"))

    # 4. Bot running + posting=False + Chrome not holding -> ALLOWED
    monkeypatch.setattr(B, "chrome_holds_profile", lambda _p: False)
    r4 = appbridge.verb_account_remove(cfg_off, account_id="ig_rm", procs=running_procs)
    assert r4["ok"] is True
    assert yaml.safe_load(yfile.read_text(encoding="utf-8"))["accounts"] == []


def test_ab8_remove_refuses_when_bot_running_in_home_with_spaces(tmp_path, monkeypatch):
    """Same AB8 guard when AUTOCLIP_HOME contains spaces and ps emits an unquoted cmdline."""
    from autoclip import appbridge
    from autoclip.post import browser as B

    home = tmp_path / "ab8 guards with spaces"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_rm", posting=True))
    yfile = home / "accounts.yaml"
    original = yfile.read_bytes()
    monkeypatch.setattr(B, "chrome_holds_profile", lambda _p: False)
    running_procs = lambda: [(88889, f"{sys.executable} -m autoclip loop --home {home.resolve()}")]

    r = appbridge.verb_account_remove(cfg, account_id="ig_rm", procs=running_procs)
    assert r["ok"] is False
    assert yfile.read_bytes() == original, "AB8 violation: removed posting=True account while bot ran in spaced home"


def test_ab8_purge_safety_keeps_without_purge_and_blocks_symlinks_outside_and_shared(tmp_path, monkeypatch):
    from autoclip import appbridge
    from autoclip.post import browser as B

    monkeypatch.setattr(B, "chrome_holds_profile", lambda _p: False)

    # 1. Without --purge: profile stays on disk
    h1 = tmp_path / "ab8 keep"
    p1 = h1 / "profiles" / "ig_keep"
    p1.mkdir(parents=True)
    (p1 / "marker.txt").write_text("keep me", encoding="utf-8")
    cfg1 = _make_cfg(h1, _seed_account_yaml(acct_id="ig_keep", posting=False))
    r1 = appbridge.verb_account_remove(cfg1, account_id="ig_keep", purge=False, procs=lambda: [])
    assert r1["ok"] is True
    assert (p1 / "marker.txt").exists(), "AB8 violation: profile deleted without --purge"

    # 2. With --purge on normal unshared in-home profile: profile IS deleted
    h2 = tmp_path / "ab8 purge ok"
    p2 = h2 / "profiles" / "ig_del"
    p2.mkdir(parents=True)
    (p2 / "marker.txt").write_text("delete me", encoding="utf-8")
    cfg2 = _make_cfg(h2, _seed_account_yaml(acct_id="ig_del", posting=False))
    r2 = appbridge.verb_account_remove(cfg2, account_id="ig_del", purge=True, procs=lambda: [])
    assert r2["ok"] is True
    assert not p2.exists(), "AB8 violation: normal in-home profile was not deleted with --purge"

    # 3. With --purge on profile OUTSIDE AUTOCLIP_HOME/profiles (absolute and .. traversal): NEVER deleted
    outside = tmp_path / "precious outside dir"
    outside.mkdir()
    (outside / "important.txt").write_text("do not delete", encoding="utf-8")
    h3 = tmp_path / "ab8 outside"
    cfg3 = _make_cfg(h3, _seed_account_yaml(acct_id="ig_out", posting=False, profile_dir=str(outside)))
    appbridge.verb_account_remove(cfg3, account_id="ig_out", purge=True, procs=lambda: [])
    assert (outside / "important.txt").exists(), "AB8 CRITICAL VIOLATION: purged directory outside AUTOCLIP_HOME/profiles!"

    h3b = tmp_path / "ab8 traversal"
    (h3b / "profiles").mkdir(parents=True)
    cfg3b = _make_cfg(h3b, _seed_account_yaml(acct_id="ig_trav", posting=False, profile_dir="profiles/../../precious outside dir"))
    appbridge.verb_account_remove(cfg3b, account_id="ig_trav", purge=True, procs=lambda: [])
    assert (outside / "important.txt").exists(), "AB8 CRITICAL VIOLATION: purged directory via .. traversal!"

    # 4. With --purge on AUTOCLIP_HOME/profiles itself (not strictly inside): NEVER deleted
    h3c = tmp_path / "ab8 profiles root"
    (h3c / "profiles" / "bystander").mkdir(parents=True)
    (h3c / "profiles" / "bystander" / "keep.txt").write_text("keep", encoding="utf-8")
    cfg3c = _make_cfg(h3c, _seed_account_yaml(acct_id="ig_root", posting=False, profile_dir="profiles"))
    appbridge.verb_account_remove(cfg3c, account_id="ig_root", purge=True, procs=lambda: [])
    assert (h3c / "profiles" / "bystander" / "keep.txt").exists(), "AB8 CRITICAL VIOLATION: purged profiles root!"

    # 5. With --purge on a SHARED profile (used by another remaining account): NEVER deleted
    h4 = tmp_path / "ab8 shared"
    shared_prof = h4 / "profiles" / "shared_dir"
    shared_prof.mkdir(parents=True)
    (shared_prof / "shared.txt").write_text("shared", encoding="utf-8")
    cfg4 = _make_cfg(
        h4,
        "accounts:\n"
        "  - id: a1\n    platform: instagram\n    handle: u1\n    profile_dir: profiles/shared_dir\n    active: true\n    posting: false\n"
        "  - id: a2\n    platform: instagram\n    handle: u2\n    profile_dir: profiles/shared_dir\n    active: true\n    posting: false\n",
    )
    appbridge.verb_account_remove(cfg4, account_id="a1", purge=True, procs=lambda: [])
    assert (shared_prof / "shared.txt").exists(), "AB8 CRITICAL VIOLATION: purged profile shared with remaining account!"

    # 6. With --purge on a SYMLINK profile (pointing outside or inside): target NEVER deleted
    h5 = tmp_path / "ab8 symlink"
    (h5 / "profiles").mkdir(parents=True)
    sym_target = tmp_path / "symlink target dir"
    sym_target.mkdir()
    (sym_target / "secret.txt").write_text("untouched", encoding="utf-8")
    sym_path = h5 / "profiles" / "ig_sym"
    _symlink_or_skip(sym_path, sym_target)
    cfg5 = _make_cfg(h5, _seed_account_yaml(acct_id="ig_sym", posting=False, profile_dir="profiles/ig_sym"))
    appbridge.verb_account_remove(cfg5, account_id="ig_sym", purge=True, procs=lambda: [])
    assert (sym_target / "secret.txt").exists(), "AB8 CRITICAL VIOLATION: purge deleted symlink target!"
    assert sym_path.is_symlink(), "AB8 violation: purge deleted symlink profile_dir!"


# ---------------------------------------------------------------------------
# AB9: Detached bot-start, cmd_loop --home forwarding, strict bot-stop, loop.lock
# ---------------------------------------------------------------------------

def test_ab9_bot_start_spawns_detached_loop_with_resolved_home_and_no_sync(tmp_path):
    from autoclip import appbridge

    home = tmp_path / "bot_start_home"
    cfg = _make_cfg(home, _seed_account_yaml(posting=False))
    spawner = FakeSpawner(pid=737373)

    res = appbridge.verb_bot_start(cfg, procs=lambda: [], spawner=spawner)
    assert res["ok"] is True
    assert res["running"] is True
    assert res["pid"] == 737373
    assert len(spawner.calls) == 1

    args, _kw = spawner.calls[0]
    assert len(args) >= 2, f"expected spawner(cmd, env), got {args!r}"
    cmd, env = args[0], args[1]
    expected_home = str(home.resolve())
    assert cmd == [sys.executable, "-m", "autoclip", "loop", "--home", expected_home], f"unexpected cmd: {cmd!r}"
    assert env.get("AUTOCLIP_HOME") == expected_home
    assert env.get("AUTOCLIP_NO_SYNC") == "1"

    pid_file = home / "bot.pid"
    assert pid_file.exists()
    rec = json.loads(pid_file.read_text(encoding="utf-8"))
    assert rec["pid"] == 737373
    assert Path(rec["home"]).resolve() == home.resolve()
    assert rec["cmd"] == cmd

    # Calling bot-start again while already running does not spawn a second process
    spawner2 = FakeSpawner(pid=848484)
    res2 = appbridge.verb_bot_start(
        cfg,
        procs=lambda: [(737373, f"{sys.executable} -m autoclip loop --home {expected_home}")],
        spawner=spawner2,
    )
    assert res2["ok"] is True
    assert res2["running"] is True
    assert res2["pid"] == 737373
    assert spawner2.calls == []


def test_ab9_cmd_loop_forwards_home_to_loop_worker(tmp_path, monkeypatch):
    from autoclip import cli

    home = tmp_path / "cmd loop forward"
    cfg = _make_cfg(home, _seed_account_yaml(posting=False))
    captured: list[list[str]] = []

    class _DoneProc:
        returncode = 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def fake_popen(cmd, *a, **k):
        captured.append(list(cmd))
        return _DoneProc()

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    args = cli.build_parser().parse_args(["--home", str(home), "loop"])
    try:
        cli.cmd_loop(cfg, args)
    except SystemExit:
        pass
    assert captured, "cli.cmd_loop did not spawn loop-worker"
    worker_cmd = captured[0]
    assert "loop-worker" in worker_cmd, f"expected loop-worker in {worker_cmd!r}"
    assert "--home" in worker_cmd, f"AB9 violation: cmd_loop did not forward --home: {worker_cmd!r}"
    idx = worker_cmd.index("--home")
    assert Path(worker_cmd[idx + 1]).resolve() == home.resolve()


def test_ab9_bot_stop_all_three_ownership_cases_never_kill_foreign_processes(tmp_path, monkeypatch):
    from autoclip import appbridge
    from autoclip.post import browser as B

    home = tmp_path / "myhome"
    prefix_home = tmp_path / "myhome_other"
    other_home = tmp_path / "someone_else"
    home.mkdir()
    prefix_home.mkdir()
    other_home.mkdir()
    cfg = _make_cfg(home, _seed_account_yaml(posting=False))

    foreign_cases = [
        (41001, f"{sys.executable} -m autoclip loop --home {other_home.resolve()}"),
        (41002, f"{sys.executable} -m autoclip loop --home {prefix_home.resolve()}"),
        (41003, f"{sys.executable} -m autoclip loop"),
        (41004, f"{sys.executable} -m some_other_tool --home {home.resolve()}"),
    ]

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))
    win_fake = (
        install_fake_win_proc_tools(monkeypatch, alive_pids={p for p, _ in foreign_cases})
        if os.name == "nt"
        else None
    )

    # Case 1: valid JSON bot.pid pointing to foreign / prefix / non-loop PID -> not_our_process
    for pid, cmdline in foreign_cases:
        (home / "bot.pid").write_text(bot_pid_record(pid, home), encoding="utf-8")
        res = appbridge.verb_bot_stop(cfg, procs=lambda p=pid, c=cmdline: [(p, c)], timeout_s=0.2)
        assert res["ok"] is False, f"AB9 Case 1 violation for {cmdline!r}: {res!r}"
        assert res["code"] == "not_our_process", f"expected not_our_process for {cmdline!r}, got {res!r}"

    # Case 2: no usable bot.pid, only foreign loops running, loop.lock NOT held -> ok: True, running: False
    for pid, cmdline in foreign_cases:
        if (home / "bot.pid").exists():
            (home / "bot.pid").unlink()
        res = appbridge.verb_bot_stop(cfg, procs=lambda p=pid, c=cmdline: [(p, c)], timeout_s=0.2)
        assert res["ok"] is True, f"AB9 Case 2 violation for {cmdline!r}: {res!r}"
        assert res.get("running") is False

    # Case 3: no usable bot.pid, only foreign loops running, loop.lock IS held -> not_our_process
    with hold_loop_lock(home / "loop.lock"):
        res3 = appbridge.verb_bot_stop(
            cfg,
            procs=lambda: [(41001, f"{sys.executable} -m autoclip loop --home {other_home.resolve()}")],
            timeout_s=0.2,
        )
    assert res3["ok"] is False
    assert res3["code"] == "not_our_process", f"AB9 Case 3 expected not_our_process, got {res3!r}"
    assert killed == [], f"AB9 CRITICAL VIOLATION: os.kill called on foreign processes: {killed}"
    if win_fake is not None:
        assert win_fake.killed == [], f"AB9 CRITICAL VIOLATION: taskkill called on foreign processes: {win_fake.killed}"


def test_ab9_unreadable_loop_lock_returns_unknown_never_not_held(tmp_path):
    from autoclip import appbridge

    home = tmp_path / "ab9 unreadable lock"
    cfg = _make_cfg(home, _seed_account_yaml(posting=False))
    lock_dir = home / "loop.lock"
    lock_dir.mkdir()
    spawner = FakeSpawner(pid=919191)

    r_start = appbridge.verb_bot_start(cfg, procs=lambda: None, spawner=spawner)
    assert isinstance(r_start["ok"], bool)
    if not r_start["ok"]:
        assert r_start["code"] and r_start["error"]

    lock_dir.rmdir()
    if sys.platform == "win32" or os.geteuid() != 0:
        lock_file = home / "loop.lock"
        lock_file.write_text("x", encoding="utf-8")
        with unreadable_file(lock_file):
            r_stop = appbridge.verb_bot_stop(cfg, procs=lambda: None, timeout_s=0.1)
            assert isinstance(r_stop["ok"], bool)
            assert r_stop["ok"] is False


# ---------------------------------------------------------------------------
# AB10: Bundled non-git safety
# ---------------------------------------------------------------------------

def test_ab10_repos_omits_non_git_ops_root_and_no_sync_disables_all_git_ops(tmp_path, monkeypatch):
    from autoclip import db, selfheal, selfupdate

    home = tmp_path / "ab10 home"
    cfg = _make_cfg(home, _seed_account_yaml(posting=False))
    conn = db.connect(cfg)
    try:
        fake_ops = tmp_path / "bundled_ops_no_git"
        fake_ops.mkdir()
        monkeypatch.setattr(selfupdate, "ops_root", lambda: fake_ops)
        assert fake_ops not in selfupdate.repos(cfg), "AB10: non-git ops_root() must be omitted"

        (fake_ops / ".git").mkdir()
        assert fake_ops in selfupdate.repos(cfg), "AB10: git ops_root() should be included"

        monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
        git_calls: list[tuple] = []

        def spy_git(*a, **k):
            git_calls.append((a, k))
            raise AssertionError(f"AB10 violation: git called while AUTOCLIP_NO_SYNC=1: {a!r} {k!r}")

        assert selfupdate.check_for_update(conn, cfg, now=NOW, git=spy_git) == []
        assert selfupdate.record_start_heads(conn, cfg, git=spy_git) == {}
        assert selfheal.sync_repos(cfg, conn, git=spy_git) == []
        assert git_calls == []
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AB11: Clip and campaign controls via existing tables
# ---------------------------------------------------------------------------

def test_ab11_clip_set_all_actions_and_post_next_never_bypasses_gates(tmp_path, browser):
    from autoclip import appbridge, db, joinpolicy, loop
    from autoclip.types import ClipRecord, Source

    home = tmp_path / "ab11 clips"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_p", platform="instagram", handle="p_user", posting=True))
    conn = db.connect(cfg)
    try:
        camp = make_campaign(id="cr-ab11", platforms=["instagram"], cpm_by_platform={"instagram": 4.0}, ends_at="2027-06-01T00:00:00+00:00")
        db.save_campaign(conn, camp, status="joined")
        src_path = home / "src.mp4"
        src_path.write_bytes(b"src")
        db.save_source(conn, Source(sha256="sha-ab11", campaign_id="cr-ab11", path=str(src_path)))

        f_high = home / "clips" / "high.mp4"
        f_low = home / "clips" / "low.mp4"
        f_high.parent.mkdir(parents=True)
        f_high.write_bytes(b"high-mp4")
        f_low.write_bytes(b"low-mp4")

        c_high = ClipRecord(
            id="clip-high",
            campaign_id="cr-ab11",
            source_sha256="sha-ab11",
            path=str(f_high),
            duration_s=25.0,
            score=95.0,
            best_platform="instagram",
            originality=["card", "captions"],
            caption_text="High score clip",
            hashtags=["#podcast", "#clips", "#daily"],
            title="High clip",
        )
        c_low = ClipRecord(
            id="clip-low",
            campaign_id="cr-ab11",
            source_sha256="sha-ab11",
            path=str(f_low),
            duration_s=25.0,
            score=72.0,
            best_platform="instagram",
            originality=["card", "captions"],
            caption_text="Low score clip",
            hashtags=["#podcast", "#clips", "#daily"],
            title="Low clip",
        )
        db.save_clip(conn, c_high, status="ready")
        db.save_clip(conn, c_low, status="ready")

        r_hold = appbridge.verb_clip_set(cfg, clip_id="clip-low", action="hold")
        assert r_hold["ok"] is True
        assert conn.execute("SELECT status FROM clips WHERE id=?", ("clip-low",)).fetchone()[0] == "excluded"
        assert db.kv_get(conn, "clip_hold:clip-low") is not None

        r_app = appbridge.verb_clip_set(cfg, clip_id="clip-low", action="approve")
        assert r_app["ok"] is True
        assert conn.execute("SELECT status FROM clips WHERE id=?", ("clip-low",)).fetchone()[0] == "ready"
        assert not db.kv_get(conn, "clip_hold:clip-low")

        # Failed clip -> retry restores ready when file exists
        conn.execute("UPDATE clips SET status='failed' WHERE id=?", ("clip-low",))
        conn.commit()
        r_retry = appbridge.verb_clip_set(cfg, clip_id="clip-low", action="retry")
        assert r_retry["ok"] is True
        assert conn.execute("SELECT status FROM clips WHERE id=?", ("clip-low",)).fetchone()[0] == "ready"

        # Drop on a separate clip sets excluded + exclude_reason and rejects retry/approve
        r_drop = appbridge.verb_clip_set(cfg, clip_id="clip-high", action="drop")
        assert r_drop["ok"] is True
        assert conn.execute("SELECT status FROM clips WHERE id=?", ("clip-high",)).fetchone()[0] == "excluded"
        assert db.kv_get(conn, "exclude_reason:clip-high") is not None
        assert appbridge.verb_clip_set(cfg, clip_id="clip-high", action="retry")["ok"] is False
        # Restore clip-high to ready so post_next priority test compares clip-low vs clip-high
        conn.execute("UPDATE clips SET status='ready' WHERE id=?", ("clip-high",))
        conn.execute("DELETE FROM kv WHERE key=?", ("exclude_reason:clip-high",))
        conn.commit()

        browser.reset()
        r_pn = appbridge.verb_clip_set(cfg, clip_id="clip-low", action="post_next", account_id="ig_p")
        assert r_pn["ok"] is True
        assert not browser.touched, "AB11 violation: post_next must never post immediately"
        assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0
        assert db.kv_get(conn, "post_next:ig_p") == "clip-low"

        picked = loop.pick_clip(conn, acct_by_id(cfg, "ig_p"), NOW, mark=False)
        assert picked is not None
        assert picked[0].id == "clip-low", f"AB11: post_next clip should be picked over higher score, got {picked[0].id!r}"

        db.kv_set(conn, f"{joinpolicy.NEVER_PREFIX}cr-ab11", "skipped by user")
        picked_blocked = loop.pick_clip(conn, acct_by_id(cfg, "ig_p"), NOW, mark=False)
        assert picked_blocked is None, f"AB11 CRITICAL VIOLATION: post_next bypassed never_join: {picked_blocked!r}"
    finally:
        conn.close()


def test_ab11_campaign_set_resolves_raw_id_and_campaign_key(tmp_path):
    from autoclip import appbridge, appdata, db, joinpolicy

    home = tmp_path / "ab11 camp"
    cfg = _make_cfg(home, _seed_account_yaml(posting=False))
    conn = db.connect(cfg)
    try:
        camp = make_campaign(id="cr-resolve-42", platforms=["instagram"])
        db.save_campaign(conn, camp, status="joined")
        ckey = appdata.campaign_key("cr-resolve-42")
        assert ckey and ckey.startswith("c_")

        r_skip = appbridge.verb_campaign_set(cfg, campaign_id=ckey, action="skip")
        assert r_skip["ok"] is True
        assert db.kv_get(conn, f"{joinpolicy.NEVER_PREFIX}cr-resolve-42") is not None

        r_work = appbridge.verb_campaign_set(cfg, campaign_id="cr-resolve-42", action="work")
        assert r_work["ok"] is True
        assert not db.kv_get(conn, f"{joinpolicy.NEVER_PREFIX}cr-resolve-42")

        assert appbridge.verb_campaign_set(cfg, campaign_id="cr-resolve-42", action="skip")["ok"] is True
        assert db.kv_get(conn, f"{joinpolicy.NEVER_PREFIX}cr-resolve-42") is not None
        assert appbridge.verb_campaign_set(cfg, campaign_id=ckey, action="work")["ok"] is True
        assert not db.kv_get(conn, f"{joinpolicy.NEVER_PREFIX}cr-resolve-42")

        r_bad = appbridge.verb_campaign_set(cfg, campaign_id="cr-does-not-exist", action="skip")
        assert r_bad["ok"] is False
    finally:
        conn.close()


def test_ab11_post_next_wildcard_without_account_and_work_respects_policy(tmp_path):
    from autoclip import appbridge, db, joinpolicy
    from autoclip.types import ClipRecord, Source

    home = tmp_path / "ab11 wildcard"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_w", posting=True))
    conn = db.connect(cfg)
    try:
        camp = make_campaign(id="cr-wild", platforms=["instagram"])
        db.save_campaign(conn, camp, status="joined")
        db.save_source(conn, Source(sha256="sha-w", campaign_id="cr-wild", path=str(home / "s.mp4")))
        p = home / "w.mp4"
        p.write_bytes(b"mp4")
        db.save_clip(
            conn,
            ClipRecord(id="clip-w", campaign_id="cr-wild", source_sha256="sha-w", path=str(p), duration_s=20.0, score=80.0),
            status="ready",
        )

        r = appbridge.verb_clip_set(cfg, clip_id="clip-w", action="post_next")
        assert r["ok"] is True
        assert db.kv_get(conn, "post_next:*") == "clip-w"

        gated = make_campaign(id="cr-adult-gated", title="Adult OnlyFans promo", platforms=["instagram"])
        db.save_campaign(conn, gated, status="gated")
        db.kv_set(conn, f"{joinpolicy.NEVER_PREFIX}cr-adult-gated", "hand skip")
        rw = appbridge.verb_campaign_set(cfg, campaign_id="cr-adult-gated", action="work")
        assert rw["ok"] is True
        row_status = conn.execute("SELECT status FROM campaigns WHERE id=?", ("cr-adult-gated",)).fetchone()[0]
        assert row_status == "gated", f"AB11 violation: campaign-set work bypassed gated status: {row_status!r}"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AB12: Clip job identity (ClipRecord, DB, appdata._clip_job, clip-job, status.json)
# ---------------------------------------------------------------------------

def test_ab12_clip_job_storage_surfacing_and_readonly_verb(tmp_path):
    from autoclip import appbridge, appdata, db
    from autoclip.types import ClipRecord, Source

    home = tmp_path / "ab12 jobs"
    pk_home = tmp_path / "ab12 pk"
    src_path = home / "s.mp4"
    home.mkdir(parents=True)
    src_path.write_bytes(b"source-video")
    jdir = pk_home / "jobs" / "job-abc-123"
    jdir.mkdir(parents=True)
    (jdir / "ingest.json").write_text(json.dumps({"media_path": str(src_path)}), encoding="utf-8")
    y_txt = _seed_account_yaml(acct_id="ig_j", posting=False).replace(
        "settings:\n", f"settings:\n  publikclip_home: {json.dumps(str(pk_home))}\n", 1
    )
    cfg = _make_cfg(home, y_txt)
    conn = db.connect(cfg)
    try:
        camp = make_campaign(id="cr-j1", platforms=["instagram"])
        db.save_campaign(conn, camp, status="joined")
        db.save_source(conn, Source(sha256="sha-j1", campaign_id="cr-j1", path=str(src_path)))
        cpath = home / "clips" / "edited clip.mp4"
        cpath.parent.mkdir(parents=True)
        cpath.write_bytes(b"video")

        rec = ClipRecord(
            id="clip-with-job",
            campaign_id="cr-j1",
            source_sha256="sha-j1",
            path=str(cpath),
            duration_s=20.0,
            score=85.0,
            best_platform="instagram",
            job_id="job-abc-123",
            clip_index=2,
        )
        db.save_clip(conn, rec, status="ready")

        loaded = db.get_clip(conn, "clip-with-job")
        assert loaded is not None
        assert loaded.job_id == "job-abc-123"
        assert loaded.clip_index == 2

        assert appdata._clip_job({"job_id": "job-abc-123", "clip_index": 2}) == ("job-abc-123", 2)
        assert appdata._clip_job(None) == (None, None)

        rec_no = ClipRecord(
            id="clip-no-job",
            campaign_id="cr-j1",
            source_sha256="sha-j1",
            path=str(cpath),
            duration_s=20.0,
            score=80.0,
            best_platform="instagram",
        )
        db.save_clip(conn, rec_no, status="ready")

        status_dict: dict = {"campaigns": [{"id": "cr-j1"}], "recent_posts": [], "post_plan": [], "earnings": {}, "clips": {}}
        appdata.add(status_dict, conn, cfg, NOW, [camp])
        stored = {c["clip_id"]: c for c in (status_dict.get("stored_clips") or [])}
        assert "clip-with-job" in stored
        assert stored["clip-with-job"]["job_id"] == "job-abc-123"
        assert stored["clip-with-job"]["clip_index"] == 2
        assert stored["clip-no-job"]["job_id"] is None
        assert stored["clip-no-job"]["clip_index"] is None

        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    before = snapshot_dir(home)
    res_ok = appbridge.verb_clip_job(cfg, clip_id="clip-with-job")
    assert res_ok["ok"] is True
    assert res_ok["job_id"] == "job-abc-123"
    assert res_ok["clip_index"] == 2
    assert res_ok["path"] == str(cpath)

    res_none = appbridge.verb_clip_job(cfg, clip_id="clip-no-job")
    assert res_none["ok"] is False
    assert res_none["code"] == "no_job"
    assert_readonly_sqlite_snapshot(before, snapshot_dir(home), "AB12 violation: clip-job")

    # AB15: removing the job folder or source video causes clip-job to answer job_gone
    shutil.rmtree(jdir)
    res_gone = appbridge.verb_clip_job(cfg, clip_id="clip-with-job")
    assert res_gone["ok"] is False
    assert res_gone["code"] == "job_gone"


def test_ab12_older_db_migration_preserves_rows_and_allows_job_id_writes(tmp_path):
    from autoclip import db
    from autoclip.types import ClipRecord

    home = tmp_path / "ab12 migrate"
    cfg = _make_cfg(home, _seed_account_yaml(posting=False))
    make_old_state_db(home / "state.db", clip_id="legacy-c1", clip_path=str(home / "leg.mp4"))

    conn = db.connect(cfg)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(clips)").fetchall()}
        assert "job_id" in cols and "clip_index" in cols
        old = db.get_clip(conn, "legacy-c1")
        assert old is not None and old.job_id is None and old.clip_index is None

        new_rec = ClipRecord(
            id="new-c2",
            campaign_id="cr-old",
            source_sha256="sha-old",
            path=str(home / "new.mp4"),
            job_id="job-migrated-9",
            clip_index=0,
        )
        db.save_clip(conn, new_rec, status="ready")
        got = db.get_clip(conn, "new-c2")
        assert got is not None and got.job_id == "job-migrated-9" and got.clip_index == 0
    finally:
        conn.close()


def test_ab12_clip_run_populates_job_id_and_clip_index_from_publikclip_json(tmp_path, monkeypatch):
    from autoclip import clip, db
    from autoclip.types import Source

    home = tmp_path / "ab12 clip run"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_cr", posting=False))
    conn = db.connect(cfg)
    try:
        camp = make_campaign(id="cr-pub", platforms=["instagram"])
        db.save_campaign(conn, camp, status="joined")
        src_file = home / "source.mp4"
        src_file.write_bytes(b"src-video")
        src = Source(sha256="sha-pub", campaign_id="cr-pub", path=str(src_file))
        db.save_source(conn, src)

        job_dir = home / "jobs" / "job-from-engine-77"
        job_dir.mkdir(parents=True)
        out_mp4 = job_dir / "clip_1.mp4"
        out_mp4.write_bytes(b"rendered-clip")

        render_payload = {
            "job_id": "job-from-engine-77",
            "captions_burned": True,
            "outputs": [
                {
                    "clip": 1,
                    "clip_index": 1,
                    "job_id": "job-from-engine-77",
                    "path": str(out_mp4),
                    "segments": [{"start": 10.0, "end": 35.0}],
                    "duration": 25.0,
                    "score": 8.6,
                    "mode": "spoken",
                    "captions_burned": True,
                    "cap_dialogue_count": 6,
                    "qc": {"ok": True},
                }
            ],
        }
        score_payload = {
            "job_id": "job-from-engine-77",
            "clips": [{"clip": 1, "summary": "Sharp punchline from the podcast", "mode": "spoken"}],
        }
        (job_dir / "render.json").write_text(json.dumps(render_payload), encoding="utf-8")
        (job_dir / "score.json").write_text(json.dumps(score_payload), encoding="utf-8")

        monkeypatch.setattr(clip, "_run_pipeline", lambda _cfg, _src, _opt: (job_dir, {"job_id": "job-from-engine-77"}))
        monkeypatch.setattr(clip, "_compute_phash", lambda _p: "0" * 16, raising=False)
        monkeypatch.setattr(clip, "_probe_duration", lambda _p: 25.0, raising=False)

        ready = clip.run(conn, cfg, src, camp)
        assert len(ready) == 1
        rec = ready[0]
        assert rec.job_id == "job-from-engine-77", f"AB12: expected job_id populated from publikclip JSON, got {rec.job_id!r}"
        assert rec.clip_index == 1, f"AB12: expected clip_index=1 populated from publikclip JSON, got {rec.clip_index!r}"
        loaded = db.get_clip(conn, rec.id)
        assert loaded is not None
        assert loaded.job_id == "job-from-engine-77"
        assert loaded.clip_index == 1
    finally:
        conn.close()


# ===========================================================================
# Additional edge-case tests closing mutation-audit blind spots
# (AB4, AB5, AB8, AB9, AB11, AB12)
# ===========================================================================

def test_ab4_post_or_check_older_than_login_required_stays_sign_in_again_after_block_expires(tmp_path):
    """AB4: once a login_required block expires, an older published post or older check must NOT revive connected."""
    from autoclip import appbridge, db
    from autoclip.types import ClipRecord, Source

    # Case A: published post with URL at NOW-60h, then login_required at NOW-50h (block expired after 48h)
    home_a = tmp_path / "ab4_old_post"
    cfg_a = _make_cfg(home_a, _seed_account_yaml(acct_id="ig_p", posting=True))
    conn = db.connect(cfg_a)
    try:
        camp = make_campaign(id="cr-4a", platforms=["instagram"])
        db.save_campaign(conn, camp, status="joined")
        db.save_source(conn, Source(sha256="sha-4a", campaign_id="cr-4a", path=str(home_a / "s.mp4")))
        db.save_clip(
            conn,
            ClipRecord(
                id="c-4a",
                campaign_id="cr-4a",
                source_sha256="sha-4a",
                path=str(home_a / "c.mp4"),
                duration_s=20.0,
                score=80.0,
                best_platform="instagram",
                originality=["card", "captions"],
                caption_text="Cap",
                hashtags=["#a", "#b", "#c"],
                title="Title",
            ),
            status="posted",
        )
        post_ts = (NOW - timedelta(hours=60)).isoformat()
        login_ts = (NOW - timedelta(hours=50)).isoformat()
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("c-4a", "ig_p", "instagram", "k-4a", "published", "https://instagram.com/reel/abc", post_ts),
        )
        conn.execute(
            "INSERT INTO account_events(account_id, ts, kind, detail) VALUES (?,?,?,?)",
            ("ig_p", login_ts, "login_required", "expired session"),
        )
        conn.commit()
    finally:
        conn.close()
    res_a = appbridge.verb_status(cfg_a, procs=[], now=NOW)
    assert res_a["ok"] is True
    assert res_a["accounts"][0]["state"] == "sign_in_again", (
        f"AB4 violation: post older than login_required revived connected: {res_a['accounts'][0]!r}"
    )

    # Case B: valid stored check at NOW-60h, then login_required at NOW-50h (block expired after 48h)
    home_b = tmp_path / "ab4_old_check"
    cfg_b = _make_cfg(home_b, _seed_account_yaml(acct_id="ig_c", posting=True))
    seed_profile_dir(home_b, "profiles/ig_c")
    ok_page = make_instagram_page(handle="creator_one")
    chk = appbridge.verb_account_check(
        cfg_b, account_id="ig_c", opener=make_opener(ok_page), now=NOW - timedelta(hours=60)
    )
    assert chk["ok"] is True and chk["state"] == "connected"
    conn = db.connect(cfg_b)
    try:
        conn.execute(
            "INSERT INTO account_events(account_id, ts, kind, detail) VALUES (?,?,?,?)",
            ("ig_c", (NOW - timedelta(hours=50)).isoformat(), "login_required", "expired session"),
        )
        conn.commit()
    finally:
        conn.close()
    res_b = appbridge.verb_status(cfg_b, procs=[], now=NOW)
    assert res_b["ok"] is True
    assert res_b["accounts"][0]["state"] == "sign_in_again", (
        f"AB4 violation: check older than login_required revived connected: {res_b['accounts'][0]!r}"
    )


def test_ab5_block_style_value_and_trailing_comment_preserved_on_edit(tmp_path):
    """AB5: block-style scalar replacement yields exact YAML value, and inline trailing comments survive edits."""
    import yaml
    from autoclip import appbridge, config

    # Case A: block-style llm_engine scalar migrated to settings.llm via set-llm with old key removed and comments kept (AB23/AB5)
    home_a = tmp_path / "ab5_block_scalar"
    home_a.mkdir()
    y_a = home_a / "accounts.yaml"
    y_a.write_text(
        "# Keep header comment\n"
        "settings:\n"
        "  timezone: America/Los_Angeles  # keep tz\n"
        "  llm_engine: |\n"
        "    claude\n"
        "accounts: []\n",
        encoding="utf-8",
    )
    cfg_a = config.load(home_a)
    r_llm = appbridge.verb_set_llm(cfg_a, engine="gemini")
    assert r_llm["ok"] is True
    raw_a = y_a.read_text(encoding="utf-8")
    assert "# Keep header comment" in raw_a
    assert "# keep tz" in raw_a
    doc_a = yaml.safe_load(raw_a)
    assert doc_a["settings"]["llm"] == "gemini", (
        f"AB23 violation: settings.llm must hold the chosen engine: {doc_a!r}"
    )
    assert "llm_engine" not in doc_a["settings"], (
        f"AB23 violation: legacy settings.llm_engine must be removed: {doc_a!r}"
    )
    assert doc_a["settings"]["timezone"] == "America/Los_Angeles"

    # Case B: trailing inline comment on an edited field survives account-set
    home_b = tmp_path / "ab5_trailing_comment"
    home_b.mkdir()
    y_b = home_b / "accounts.yaml"
    y_b.write_text(
        "settings:\n"
        "  llm_engine: claude\n"
        "accounts:\n"
        "  - id: ig_cmt\n"
        "    platform: instagram\n"
        "    handle: old_handle  # keep\n"
        "    niche: podcasts\n"
        "    profile_dir: profiles/ig_cmt\n"
        "    active: true\n"
        "    posting: false\n",
        encoding="utf-8",
    )
    cfg_b = config.load(home_b)
    r_set = appbridge.verb_account_set(cfg_b, account_id="ig_cmt", handle="new_handle")
    assert r_set["ok"] is True
    raw_b = y_b.read_text(encoding="utf-8")
    assert "# keep" in raw_b, f"AB5 violation: trailing comment dropped on edit:\n{raw_b}"
    doc_b = yaml.safe_load(raw_b)
    assert doc_b["accounts"][0]["handle"] == "new_handle"


def test_ab8_purge_refuses_symlink_pointing_inside_profiles_dir(tmp_path):
    """AB8: --purge must refuse to follow a symlink even when its target lies inside AUTOCLIP_HOME/profiles."""
    from autoclip import appbridge

    home = tmp_path / "ab8_inner_symlink"
    victim = home / "profiles" / "victim_dir"
    victim.mkdir(parents=True)
    sentinel = victim / "keep.txt"
    sentinel.write_text("do-not-delete", encoding="utf-8")

    sym = home / "profiles" / "ig_sym"
    _symlink_or_skip(sym, victim)

    cfg = _make_cfg(
        home,
        _seed_account_yaml(
            acct_id="ig_sym",
            handle="sym_acct",
            posting=False,
            profile_dir="profiles/ig_sym",
        ),
    )
    res = appbridge.verb_account_remove(cfg, account_id="ig_sym", purge=True, procs=[])
    assert res["ok"] is False, f"AB8 violation: purge accepted symlink inside profiles/: {res!r}"
    assert sentinel.exists(), "AB8 CRITICAL violation: purge deleted files inside symlink target!"
    assert sym.is_symlink(), "AB8 violation: purge removed symlink!"


def test_ab9_bot_start_refuses_when_loop_lock_is_unreadable(tmp_path):
    """AB9: when processes are empty and bot.pid is absent, an unreadable loop.lock must block bot-start."""
    from autoclip import appbridge

    home = tmp_path / "ab9_unreadable_lock"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_lk", posting=True))
    # Directory at loop.lock raises IsADirectoryError (OSError) when opened as a file
    (home / "loop.lock").mkdir(parents=True, exist_ok=True)
    sp = FakeSpawner(pid=77777)
    res = appbridge.verb_bot_start(cfg, procs=[], spawner=sp)
    assert res["ok"] is False, f"AB9 violation: unreadable loop.lock treated as free: {res!r}"
    assert not sp.calls, f"AB9 violation: bot-start spawned a process despite unreadable loop.lock: {sp.calls!r}"


def test_ab11_campaign_set_work_refuses_policy_blocked_campaign(tmp_path):
    """AB11: campaign-set --action work must never override a prohibited-topic policy block."""
    from autoclip import appbridge, db

    home = tmp_path / "ab11_policy_block"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_pol", posting=True))
    conn = db.connect(cfg)
    try:
        camp = make_campaign(
            id="cr-gamble",
            title="Online Casino Slots Bonus",
            brief_text="Promote online gambling and casino sportsbook deposits.",
            platforms=["instagram"],
            ends_at="2027-06-01T00:00:00+00:00",
        )
        db.save_campaign(conn, camp, status="open")
    finally:
        conn.close()
    res = appbridge.verb_campaign_set(cfg, campaign_id="cr-gamble", action="work")
    assert res["ok"] is False, f"AB11 violation: policy-blocked gambling campaign accepted for work: {res!r}"


def test_ab11_post_next_wildcard_picks_clip_over_higher_score(tmp_path):
    """AB11: post_next without --account writes post_next:* and loop.pick_clip honors it ahead of higher scores."""
    from autoclip import appbridge, db, loop
    from autoclip.types import ClipRecord, Source

    home = tmp_path / "ab11_wildcard_pick"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_wc", posting=True))
    conn = db.connect(cfg)
    try:
        camp = make_campaign(
            id="cr-wc",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 4.0},
            ends_at="2027-06-01T00:00:00+00:00",
        )
        db.save_campaign(conn, camp, status="joined")
        src_p = home / "s.mp4"
        src_p.write_bytes(b"src")
        db.save_source(conn, Source(sha256="sha-wc", campaign_id="cr-wc", path=str(src_p)))
        f_hi = home / "clips" / "hi.mp4"
        f_lo = home / "clips" / "lo.mp4"
        f_hi.parent.mkdir(parents=True)
        f_hi.write_bytes(b"hi")
        f_lo.write_bytes(b"lo")
        db.save_clip(
            conn,
            ClipRecord(
                id="c-hi",
                campaign_id="cr-wc",
                source_sha256="sha-wc",
                path=str(f_hi),
                duration_s=25.0,
                score=96.0,
                best_platform="instagram",
                originality=["card", "captions"],
                caption_text="Hi",
                hashtags=["#a", "#b", "#c"],
                title="Hi",
            ),
            status="ready",
        )
        db.save_clip(
            conn,
            ClipRecord(
                id="c-lo",
                campaign_id="cr-wc",
                source_sha256="sha-wc",
                path=str(f_lo),
                duration_s=25.0,
                score=65.0,
                best_platform="instagram",
                originality=["card", "captions"],
                caption_text="Lo",
                hashtags=["#a", "#b", "#c"],
                title="Lo",
            ),
            status="ready",
        )
        r = appbridge.verb_clip_set(cfg, clip_id="c-lo", action="post_next")
        assert r["ok"] is True
        assert db.kv_get(conn, "post_next:*") == "c-lo"
        picked = loop.pick_clip(conn, acct_by_id(cfg, "ig_wc"), NOW, mark=False)
        assert picked is not None
        assert picked[0].id == "c-lo", f"AB11 violation: post_next:* ignored by loop.pick_clip, got {picked[0].id!r}"
    finally:
        conn.close()


def test_ab11_drop_refuses_already_posted_clip(tmp_path):
    """AB11: clip-set --action drop must refuse an already-posted clip and preserve status='posted'."""
    from autoclip import appbridge, db
    from autoclip.types import ClipRecord, Source

    home = tmp_path / "ab11_drop_posted"
    cfg = _make_cfg(home, _seed_account_yaml(acct_id="ig_dp", posting=True))
    conn = db.connect(cfg)
    try:
        camp = make_campaign(id="cr-dp", platforms=["instagram"], ends_at="2027-06-01T00:00:00+00:00")
        db.save_campaign(conn, camp, status="joined")
        db.save_source(conn, Source(sha256="sha-dp", campaign_id="cr-dp", path=str(home / "s.mp4")))
        cpath = home / "posted.mp4"
        cpath.write_bytes(b"mp4")
        db.save_clip(
            conn,
            ClipRecord(
                id="c-posted",
                campaign_id="cr-dp",
                source_sha256="sha-dp",
                path=str(cpath),
                duration_s=20.0,
                score=85.0,
                best_platform="instagram",
                originality=["card", "captions"],
                caption_text="Posted",
                hashtags=["#a", "#b", "#c"],
                title="Posted",
            ),
            status="posted",
        )
        res = appbridge.verb_clip_set(cfg, clip_id="c-posted", action="drop")
        assert res["ok"] is False, f"AB11 violation: drop accepted on already-posted clip: {res!r}"
        assert conn.execute("SELECT status FROM clips WHERE id=?", ("c-posted",)).fetchone()[0] == "posted"
    finally:
        conn.close()


def test_ab12_clip_job_reads_job_fields_from_json_when_columns_null(tmp_path):
    """AB12/AB15: if SQL columns job_id/clip_index are NULL but clips.json carries them, clip-job surfaces them when present and job_gone when missing."""
    from autoclip import appbridge, appdata, db
    from autoclip.types import Source

    home = tmp_path / "ab12_json_fallback"
    pk_home = tmp_path / "ab12_json_pk"
    home.mkdir(parents=True)
    src_path = home / "s.mp4"
    src_path.write_bytes(b"source-video")
    jdir = pk_home / "jobs" / "job-from-json-9"
    jdir.mkdir(parents=True)
    (jdir / "ingest.json").write_text(json.dumps({"media_path": str(src_path)}), encoding="utf-8")
    y_txt = _seed_account_yaml(acct_id="ig_j", posting=True).replace(
        "settings:\n", f"settings:\n  publikclip_home: {json.dumps(str(pk_home))}\n", 1
    )
    cfg = _make_cfg(home, y_txt)
    conn = db.connect(cfg)
    try:
        db.save_source(conn, Source(sha256="sha-j", campaign_id="cr-j", path=str(src_path)))
        blob = json.dumps({
            "id": "c-json-job",
            "campaign_id": "cr-j",
            "source_sha256": "sha-j",
            "path": str(home / "c.mp4"),
            "title": "From JSON",
            "job_id": "job-from-json-9",
            "clip_index": 2,
        })
        conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at, job_id, clip_index) "
            "VALUES (?,?,?,?,?,?,?,?,NULL,NULL)",
            ("c-json-job", "cr-j", "sha-j", str(home / "c.mp4"), blob, 70.0, "ready", NOW.isoformat()),
        )
        conn.commit()
    finally:
        conn.close()

    assert appdata._clip_job({"job_id": None, "clip_index": None, "json": blob}) == ("job-from-json-9", 2)
    res = appbridge.verb_clip_job(cfg, clip_id="c-json-job")
    assert res["ok"] is True, f"AB12: expected ok=True for JSON job fallback, got {res!r}"
    assert res["job_id"] == "job-from-json-9"
    assert res["clip_index"] == 2

    # AB15: deleting the source video makes clip-job answer job_gone
    src_path.unlink()
    res_gone = appbridge.verb_clip_job(cfg, clip_id="c-json-job")
    assert res_gone["ok"] is False
    assert res_gone["code"] == "job_gone"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fcntl.flock LOCK_SH exclusivity check")
def test_ab5_yaml_edit_requires_exclusive_lock_and_waits_for_shared_lock(tmp_path):
    """AB5: accounts.yaml edits must take an exclusive lock and block while a shared lock is held."""
    import fcntl
    import threading
    import yaml
    from autoclip import appbridge, config

    home = tmp_path / "ab5_lock_ex"
    home.mkdir()
    y = home / "accounts.yaml"
    y.write_text("# Keep lock comment\nsettings:\n  timezone: America/New_York\n  llm_engine: claude\naccounts: []\n", encoding="utf-8")
    cfg = config.load(home)

    lock_path = home / ".accounts.yaml.lock"
    done = threading.Event()
    out: dict[str, object] = {}

    def _writer() -> None:
        out["res"] = appbridge.verb_set_llm(cfg, engine="gemini")
        done.set()

    with lock_path.open("a+") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_SH)
        t = threading.Thread(target=_writer, daemon=True)
        t.start()
        try:
            finished_early = done.wait(timeout=0.35)
            assert not finished_early, (
                "AB5 violation: accounts.yaml writer completed while LOCK_SH was held (lock is not exclusive)"
            )
        finally:
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)

    assert done.wait(timeout=5.0), "AB5 violation: accounts.yaml writer did not complete after lock release"
    t.join(timeout=1.0)
    res = out["res"]
    assert isinstance(res, dict) and res["ok"] is True
    raw = y.read_text(encoding="utf-8")
    assert "# Keep lock comment" in raw
    doc = yaml.safe_load(raw)
    assert doc["settings"]["llm"] == "gemini"
    assert "llm_engine" not in doc["settings"]
    assert doc["settings"]["timezone"] == "America/New_York"


# ===========================================================================
# PS3: Retry by hand clears posted_at on failed rows and refuses live/open rows
# ===========================================================================


@pytest.mark.parametrize("kind", ["paid", "unpaid"])
@pytest.mark.parametrize("post_status", ["failed", "failed_safe"])
def test_ps3_hand_retry_clears_click_time_and_loop_posts_once(
    make_env, monkeypatch, tmp_path, kind, post_status
):
    """PS3: A failed clip whose post row carries posted_at is blocked until retried by hand,
    which clears posted_at on failed/failed_safe rows so the loop picks and posts it once."""
    from datetime import timedelta

    from autoclip import appbridge, db
    from unpaidkit import World

    w = World(make_env, monkeypatch, tmp_path)
    if kind == "unpaid":
        made = w.add_unpaid("c1", "ig1", phash="")
        cid, video_path = "c1", str(made.path)
        expected_waiting = "unpaid"
    else:
        cid = w.add_paid("c1", platform="instagram", phash="")
        video_path = w.rows("SELECT path FROM clips WHERE id=?", (cid,))[0][0]
        expected_waiting = "ready"

    w.env.seed.clip_ids[video_path] = cid
    w.env.seed.post("ig1", w.now - timedelta(days=2), key=f"{cid}:ig1", video_path=video_path, status=post_status)
    w.conn.execute("UPDATE clips SET status='failed' WHERE id=?", (cid,))
    db.kv_set(w.conn, f"post_attempts:{cid}:ig1", "3")
    w.conn.commit()

    # Before retry by hand, the clip is failed and its post carries posted_at: loop must not pick or post it.
    w.run(12, stages=("post",))
    assert w.tries(cid) == []
    assert w.live(cid) == []

    res = appbridge.verb_clip_set(w.cfg, clip_id=cid, action="retry")
    assert res["ok"] is True and res["state"] == "ready", res
    assert w.rows("SELECT status FROM clips WHERE id=?", (cid,)) == [(expected_waiting,)]
    assert w.rows("SELECT status, posted_at FROM posts WHERE clip_id=?", (cid,)) == [(post_status, None)]
    assert db.kv_get(w.conn, f"post_attempts:{cid}:ig1") is None

    # After hand retry, the real loop picks and posts the clip exactly once.
    w.run(24, stages=("post",))
    assert len(w.tries(cid)) == 1, f"expected exactly one upload after retry, got {w.tries(cid)}"
    assert len(w.live(cid)) == 1, f"expected clip to go live once after retry, got {w.live(cid)}"
    assert w.rows("SELECT status FROM clips WHERE id=?", (cid,)) == [("posted",)]
    assert w.rows("SELECT status FROM posts WHERE clip_id=?", (cid,)) == [("published",)]


@pytest.mark.parametrize("blocking_status", ["published", "unknown", "pending"])
def test_ps3_hand_retry_refused_for_published_unknown_or_pending_post_and_changes_nothing(
    make_env, monkeypatch, tmp_path, blocking_status
):
    """PS3: Retry by hand is refused when the clip has a published, unknown, or pending post row,
    and neither clips, posts (including posted_at), nor post_attempts kv change."""
    from datetime import timedelta

    from autoclip import appbridge, db
    from unpaidkit import World

    w = World(make_env, monkeypatch, tmp_path)
    cid = w.add_paid("c1", platform="instagram", phash="")
    video_path = w.rows("SELECT path FROM clips WHERE id=?", (cid,))[0][0]
    w.env.seed.clip_ids[video_path] = cid
    w.env.seed.post("ig1", w.now - timedelta(days=2), key=f"{cid}:ig1", video_path=video_path, status=blocking_status)
    # Also attach a failed row with posted_at on another account to verify rollback leaves even failed rows untouched.
    w.env.seed.post("ig2", w.now - timedelta(days=1), key=f"{cid}:ig2", video_path=video_path, status="failed")
    w.conn.execute("UPDATE clips SET status='failed' WHERE id=?", (cid,))
    db.kv_set(w.conn, f"post_attempts:{cid}:ig1", "2")
    w.conn.commit()

    clips_before = w.rows("SELECT id, status FROM clips WHERE id=?", (cid,))
    posts_before = w.rows("SELECT idempotency_key, status, posted_at, post_url FROM posts WHERE clip_id=? ORDER BY id", (cid,))
    attempts_before = db.kv_get(w.conn, f"post_attempts:{cid}:ig1")

    res = appbridge.verb_clip_set(w.cfg, clip_id=cid, action="retry")
    assert res["ok"] is False and res["code"] == "cannot_retry", res

    assert w.rows("SELECT id, status FROM clips WHERE id=?", (cid,)) == clips_before
    assert w.rows("SELECT idempotency_key, status, posted_at, post_url FROM posts WHERE clip_id=? ORDER BY id", (cid,)) == posts_before
    assert db.kv_get(w.conn, f"post_attempts:{cid}:ig1") == attempts_before

    w.run(24, stages=("post",))
    assert w.tries(cid) == [], f"refused retry must never cause an upload: {w.tries(cid)}"
