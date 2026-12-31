"""Fixed-seed Hypothesis property tests for every desktop app bridge rule AB1 to AB12.

Written strictly from docs/INVARIANTS.md (AB1 to AB12), PLAN.md, and public entry points.
Each test is named with its rule id (`test_ab1_...` through `test_ab12_...`) and uses
isolated per-example temporary directories with all SQLite connections closed cleanly.
"""
from __future__ import annotations

import itertools
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from winkit import install_fake_win_proc_tools
from abkit import (
    ACCOUNT_KEYS,
    BOT_KEYS,
    acct_by_id,
    bot_pid_record,
    make_instagram_page,
    make_opener,
    seed_profile_dir,
    hold_loop_lock,
    snapshot_dir,
)
from conftest import iso, make_campaign

SEED = 20261225
NOW = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)
OLD = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)

HSETTINGS = dict(
    deadline=None,
    database=None,
    suppress_health_check=[
        HealthCheck.function_scoped_fixture,
        HealthCheck.too_slow,
        HealthCheck.data_too_large,
        HealthCheck.filter_too_much,
    ],
)

HANDLES = st.from_regex(r"[A-Za-z][A-Za-z0-9._-]{1,18}", fullmatch=True)
UNICODE_HANDLES = st.sampled_from([
    "creator_one",
    "café_clips",
    "müller.yt",
    "日本語チャンネル",
    "josé-tok",
    "alpha.2026",
    "z_99-ok",
])
PLATFORMS = st.sampled_from(["youtube", "instagram", "tiktok"])
LLM_ENGINES = st.sampled_from(["publik", "claude", "gemini", "ollama"])
CHANNEL_IDS = st.from_regex(r"UC[A-Za-z0-9_-]{22}", fullmatch=True)


@pytest.fixture
def fresh_dir():
    root = tempfile.TemporaryDirectory(prefix="ab-prop-")
    seq = itertools.count()

    def _make(name: str = "home_dir") -> Path:
        return Path(root.name) / f"{next(seq)}_{name}"

    yield _make
    root.cleanup()


# ---------------------------------------------------------------------------
# AB1: Single-line JSON output for arbitrary generated arguments
# ---------------------------------------------------------------------------

@seed(SEED)
@settings(max_examples=35, **HSETTINGS)
@given(
    args=st.lists(
        st.one_of(
            st.sampled_from([
                "unknown-verb",
                "--help",
                "-h",
                "--bad-flag",
                "account-add",
                "set-llm",
                "clip-set",
                "campaign-set",
                "--platform",
                "bogus",
                "--engine",
                "bad",
                "--id",
                "x",
                "--action",
                "badact",
            ]),
            st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_- ", min_size=1, max_size=12),
        ),
        min_size=0,
        max_size=5,
    )
)
def test_ab1_dispatch_always_returns_single_line_json_contract(fresh_dir, args):
    from autoclip import appbridge, config

    if args and args[0] in ("bot-start", "account-connect", "account-check"):
        return
    home = fresh_dir("ab1")
    home.mkdir(parents=True)
    cfg = config.load(home)
    out = appbridge.dispatch(cfg, args)
    assert isinstance(out, dict)
    assert isinstance(out.get("ok"), bool)
    if not out["ok"]:
        assert isinstance(out.get("code"), str) and out["code"].strip()
        assert isinstance(out.get("error"), str) and out["error"].strip()
    dumped = json.dumps(out)
    assert "\n" not in dumped and "\r" not in dumped


# ---------------------------------------------------------------------------
# AB2: Read-only status creates nothing and returns exact Account/Bot shapes
# ---------------------------------------------------------------------------

@seed(SEED)
@settings(max_examples=25, **HSETTINGS)
@given(
    accts=st.lists(
        st.tuples(
            st.from_regex(r"acc_[a-z0-9]{1,8}", fullmatch=True),
            PLATFORMS,
            HANDLES,
            st.booleans(),
            st.booleans(),
        ),
        min_size=0,
        max_size=4,
        unique_by=lambda t: t[0],
    ),
    proc_mode=st.sampled_from(["none", "empty", "ours", "other"]),
    with_space=st.booleans(),
)
def test_ab2_status_readonly_and_exact_schema(fresh_dir, accts, proc_mode, with_space):
    from autoclip import appbridge, config

    home = fresh_dir("ab2 home" if with_space else "ab2_home")
    home.mkdir(parents=True)
    if accts:
        doc = {
            "settings": {"llm": "claude"},
            "accounts": [
                {
                    "id": aid,
                    "platform": plat,
                    "handle": handle,
                    "profile_dir": f"profiles/{aid}",
                    "active": active,
                    "posting": posting,
                }
                for aid, plat, handle, active, posting in accts
            ],
        }
        (home / "accounts.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")

    cfg = config.load(home)
    before = snapshot_dir(home)

    other_home = fresh_dir("ab2_other")
    if proc_mode == "none":
        procs = lambda: None
    elif proc_mode == "empty":
        procs = lambda: []
    elif proc_mode == "ours":
        procs = lambda: [(12345, f"{sys.executable} -m autoclip loop --home {home.resolve()}")]
    else:
        procs = lambda: [(54321, f"{sys.executable} -m autoclip loop --home {other_home.resolve()}")]

    res = appbridge.verb_status(cfg, now=NOW, procs=procs)
    assert res["ok"] is True
    assert snapshot_dir(home) == before, "AB2: verb_status mutated AUTOCLIP_HOME"
    assert not (home / "state.db").exists()
    assert BOT_KEYS <= set(res["bot"].keys())

    if proc_mode == "none":
        assert res["bot"]["running"] is None
    elif proc_mode == "ours":
        assert res["bot"]["running"] is True
        assert res["bot"]["pid"] == 12345
    else:
        assert res["bot"]["running"] is False
        assert res["bot"]["pid"] is None

    assert len(res["accounts"]) == len(accts)
    for row in res["accounts"]:
        assert set(row.keys()) == ACCOUNT_KEYS
        assert row["views"] is None
        assert row["posts_today"] is None
        assert row["last_checked_at"] is None


# ---------------------------------------------------------------------------
# AB3: Account.posting default and wrong_account gate across generated configs
# ---------------------------------------------------------------------------

@seed(SEED)
@settings(max_examples=25, **HSETTINGS)
@given(
    posting_cfg=st.sampled_from([None, True, False]),
    active=st.booleans(),
    wrong=st.booleans(),
    platform=st.sampled_from(["instagram", "youtube"]),
)
def test_ab3_posting_default_and_gate_invariant(fresh_dir, posting_cfg, active, wrong, platform):
    from autoclip import appbridge, appdata, config, db, loop

    home = fresh_dir("ab3")
    home.mkdir(parents=True)
    entry = {
        "id": "acc1",
        "platform": platform,
        "handle": "owner_handle",
        "niche": "podcasts",
        "created_at": "2026-11-01",
        "profile_dir": "profiles/acc1",
        "active_hours": "00:00-23:59",
        "active": active,
    }
    if posting_cfg is not None:
        entry["posting"] = posting_cfg
    if platform == "youtube":
        entry["channel_id"] = "UC1234567890123456789012"

    (home / "accounts.yaml").write_text(yaml.safe_dump({"accounts": [entry]}), encoding="utf-8")
    seed_profile_dir(home, "profiles/acc1")
    cfg = config.load(home)
    acct = acct_by_id(cfg, "acc1")
    expected_posting = True if posting_cfg is None else posting_cfg
    assert acct.posting is expected_posting

    conn = db.connect(cfg)
    try:
        if wrong:
            if platform == "instagram":
                p_wrong = make_instagram_page(handle="different_user")
                appbridge.verb_account_check(cfg, account_id="acc1", opener=make_opener(p_wrong), now=NOW)
            else:
                db.kv_set(
                    conn,
                    "appbridge:acct_check:acc1",
                    json.dumps({"state": "wrong_account", "handle_seen": "other", "checked_at": iso(NOW)}),
                )
        assert db.account_wrong_account(conn, "acc1") is wrong

        should_block = (not active) or (not expected_posting) or wrong
        ready = loop.account_ready(conn, cfg, acct, NOW)
        if should_block:
            assert ready is not None, f"AB3: expected block for active={active}, posting={expected_posting}, wrong={wrong}"
            assert appdata.next_slot_at(conn, cfg, acct, NOW) is None
        else:
            assert ready is None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AB4: Account connected state follows exact timeline inequality, ignores cookies
# ---------------------------------------------------------------------------

@seed(SEED)
@settings(max_examples=30, **HSETTINGS)
@given(
    has_cookies=st.booleans(),
    login_h=st.one_of(st.none(), st.integers(1, 20)),
    check_h=st.one_of(st.none(), st.integers(1, 20)),
    check_state=st.sampled_from(["connected", "sign_in_again", "wrong_account"]),
    post_h=st.one_of(st.none(), st.integers(1, 20)),
    post_has_url=st.booleans(),
    post_status=st.sampled_from(["published", "failed_safe", "unknown"]),
)
def test_ab4_connected_timeline_ignores_cookies(
    fresh_dir, has_cookies, login_h, check_h, check_state, post_h, post_has_url, post_status
):
    from autoclip import appbridge, config, db

    hours = [h for h in (login_h, check_h, post_h) if h is not None]
    if len(hours) != len(set(hours)):
        return

    home = fresh_dir("ab4")
    home.mkdir(parents=True)
    (home / "accounts.yaml").write_text(
        yaml.safe_dump({
            "accounts": [{
                "id": "ig_prop",
                "platform": "instagram",
                "handle": "prop_user",
                "profile_dir": "profiles/ig_prop",
                "active": True,
                "posting": False,
            }]
        }),
        encoding="utf-8",
    )
    prof = home / "profiles" / "ig_prop" / "Default"
    prof.mkdir(parents=True)
    if has_cookies:
        (prof / "Cookies").write_bytes(b"fake-cookie-db")

    cfg = config.load(home)
    conn = db.connect(cfg)
    try:
        login_ts = NOW - timedelta(hours=login_h) if login_h is not None else None
        check_ts = NOW - timedelta(hours=check_h) if check_h is not None else None
        post_ts = NOW - timedelta(hours=post_h) if post_h is not None else None

        if login_ts is not None:
            db.record_event(conn, "ig_prop", "login_required", "expired", ts=login_ts)
        if check_ts is not None:
            db.kv_set(
                conn,
                "appbridge:acct_check:ig_prop",
                json.dumps({"state": check_state, "handle_seen": "prop_user", "checked_at": iso(check_ts)}),
            )
        if post_ts is not None:
            conn.execute(
                "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    "c1",
                    "ig_prop",
                    "instagram",
                    "k-prop",
                    post_status,
                    "https://www.instagram.com/reel/P1/" if post_has_url else None,
                    iso(post_ts),
                ),
            )
            conn.commit()
    finally:
        conn.close()

    res = appbridge.verb_status(cfg, now=NOW, procs=lambda: [])
    assert res["ok"] is True
    state = res["accounts"][0]["state"]

    valid_check = (
        check_ts is not None
        and check_state == "connected"
        and (login_ts is None or check_ts > login_ts)
    )
    valid_post = (
        post_ts is not None
        and post_status == "published"
        and post_has_url
        and (login_ts is None or post_ts > login_ts)
    )
    if check_ts is not None and check_state == "wrong_account":
        assert state != "connected"
    elif valid_check or valid_post:
        if check_ts is not None and check_state != "connected" and (post_ts is None or check_ts > post_ts):
            assert state != "connected"
        else:
            assert state == "connected"
    else:
        assert state != "connected"
        if login_ts is None and check_ts is None:
            assert state == "not_connected"
            assert res["accounts"][0]["state_why"] == "Not checked yet"


# ---------------------------------------------------------------------------
# AB5: YAML edits always produce the exact expected document and keep comments
# ---------------------------------------------------------------------------

@seed(SEED)
@settings(max_examples=25, **HSETTINGS)
@given(
    ops=st.lists(
        st.one_of(
            st.tuples(st.just("add"), st.from_regex(r"u_[a-z0-9]{1,6}", fullmatch=True), PLATFORMS, UNICODE_HANDLES),
            st.tuples(st.just("llm"), LLM_ENGINES),
            st.tuples(st.just("update"), st.integers(0, 3), st.booleans(), st.booleans(), UNICODE_HANDLES),
            st.tuples(st.just("remove"), st.integers(0, 3)),
        ),
        min_size=1,
        max_size=8,
    )
)
def test_ab5_yaml_edit_sequence_matches_model_and_preserves_header(fresh_dir, ops):
    from autoclip import appbridge

    home = fresh_dir("ab5")
    home.mkdir(parents=True)
    yfile = home / "accounts.yaml"
    header = "# Top header comment: café 日本語\n"
    yfile.write_text(header + "settings:\n  llm: claude\naccounts: []\n", encoding="utf-8")

    model_settings = {"llm": "claude"}
    model_accounts: list[dict] = []

    for op in ops:
        kind = op[0]
        if kind == "add":
            _, aid, plat, handle = op
            if any(a["id"] == aid for a in model_accounts):
                continue
            entry = {
                "id": aid,
                "platform": plat,
                "handle": handle,
                "profile_dir": f"profiles/{aid}",
                "active": True,
                "posting": False,
            }
            appbridge.yaml_add_account(yfile, entry)
            model_accounts.append(dict(entry))
        elif kind == "llm":
            _, eng = op
            appbridge.yaml_set_setting(yfile, "llm", eng)
            model_settings["llm"] = eng
        elif kind == "update":
            if not model_accounts:
                continue
            _, idx, act, post_on, new_h = op
            target = model_accounts[idx % len(model_accounts)]
            updates = {"active": act, "posting": post_on, "handle": new_h}
            assert appbridge.yaml_update_account(yfile, target["id"], updates) is True
            target.update(updates)
        elif kind == "remove":
            if not model_accounts:
                continue
            _, idx = op
            target = model_accounts.pop(idx % len(model_accounts))
            assert appbridge.yaml_remove_account(yfile, target["id"]) is True

        raw = yfile.read_text(encoding="utf-8")
        parsed = yaml.safe_load(raw)
        assert parsed["settings"] == model_settings
        assert parsed["accounts"] == model_accounts
        assert "# Top header comment: café 日本語" in raw


# ---------------------------------------------------------------------------
# AB6: account-add writes active=True, posting=False and round-trips through config.load
# ---------------------------------------------------------------------------

@seed(SEED)
@settings(max_examples=25, **HSETTINGS)
@given(
    platform=PLATFORMS,
    handle=HANDLES,
    at_prefix=st.booleans(),
    chan=st.one_of(st.none(), CHANNEL_IDS),
)
def test_ab6_account_add_roundtrip_and_safe_defaults(fresh_dir, platform, handle, at_prefix, chan):
    from autoclip import appbridge, config

    home = fresh_dir("ab6")
    home.mkdir(parents=True)
    cfg = config.load(home)
    raw_handle = ("@" + handle) if at_prefix else handle
    cid = chan if platform == "youtube" else None

    res = appbridge.verb_account_add(cfg, platform=platform, handle=raw_handle, channel_id=cid)
    assert res["ok"] is True
    acct_out = res["account"]
    assert acct_out["platform"] == platform
    assert acct_out["active"] is True
    assert acct_out["posting"] is False

    reloaded = config.load(home)
    loaded = acct_by_id(reloaded, acct_out["id"])
    assert loaded.platform == platform
    assert loaded.active is True
    assert loaded.posting is False
    assert loaded.handle.lstrip("@").lower() == handle.lower()
    if cid:
        assert loaded.channel_id == cid


# ---------------------------------------------------------------------------
# AB7: handle_seen honesty and case/@-insensitive comparison
# ---------------------------------------------------------------------------

@seed(SEED)
@settings(max_examples=30, **HSETTINGS)
@given(
    stored=HANDLES,
    seen=st.one_of(st.none(), HANDLES),
    flip_case=st.booleans(),
    stored_at=st.booleans(),
)
def test_ab7_handle_comparison_and_honesty(fresh_dir, stored, seen, flip_case, stored_at):
    from autoclip import appbridge, config, db

    home = fresh_dir("ab7")
    home.mkdir(parents=True)
    stored_val = ("@" + stored) if stored_at else stored
    (home / "accounts.yaml").write_text(
        yaml.safe_dump({
            "accounts": [{
                "id": "ig_h",
                "platform": "instagram",
                "handle": stored_val,
                "profile_dir": "profiles/ig_h",
                "active": True,
                "posting": True,
            }]
        }),
        encoding="utf-8",
    )
    seed_profile_dir(home, "profiles/ig_h")
    cfg = config.load(home)

    if seen is None:
        page_handle = None
    else:
        page_handle = seen.swapcase() if flip_case else seen

    page = make_instagram_page(handle=page_handle)
    res = appbridge.verb_account_check(cfg, account_id="ig_h", opener=make_opener(page), now=NOW)
    assert res["ok"] is True

    conn = db.connect(cfg)
    try:
        if page_handle is None:
            assert res["handle_seen"] is None, f"AB7: must not fabricate stored handle {stored!r}"
        else:
            assert res["handle_seen"] is not None
            assert res["handle_seen"].lstrip("@").lower() == page_handle.lower()
            if page_handle.lower() == stored.lower():
                assert res["state"] == "connected"
                assert db.account_wrong_account(conn, "ig_h") is False
            else:
                assert res["state"] == "wrong_account"
                assert db.account_wrong_account(conn, "ig_h") is True
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AB8: account-remove decision table for bot state, Chrome lock, and purge safety
# ---------------------------------------------------------------------------

@seed(SEED)
@settings(max_examples=30, **HSETTINGS)
@given(
    bot_state=st.sampled_from(["running", "stopped", "unknown"]),
    posting=st.booleans(),
    chrome_busy=st.booleans(),
    purge=st.booleans(),
    profile_kind=st.sampled_from(["in_profiles", "outside_abs", "traversal", "shared"]),
    with_space=st.booleans(),
)
def test_ab8_remove_and_purge_decision_table(
    fresh_dir, monkeypatch, bot_state, posting, chrome_busy, purge, profile_kind, with_space
):
    from autoclip import appbridge, config
    from autoclip.post import browser as B

    home = fresh_dir("ab8 home" if with_space else "ab8_home")
    home.mkdir(parents=True)
    outside = fresh_dir("ab8 outside")
    outside.mkdir(parents=True)

    if profile_kind == "in_profiles":
        target_dir = home / "profiles" / "acc_target"
        pdir_val = "profiles/acc_target"
    elif profile_kind == "outside_abs":
        target_dir = outside
        pdir_val = str(outside)
    elif profile_kind == "traversal":
        target_dir = outside
        pdir_val = os.path.relpath(outside, home)
    else:
        target_dir = home / "profiles" / "shared_prof"
        pdir_val = "profiles/shared_prof"

    target_dir.mkdir(parents=True, exist_ok=True)
    marker = target_dir / "marker.txt"
    marker.write_text("data", encoding="utf-8")

    accounts = [
        {
            "id": "acc_target",
            "platform": "instagram",
            "handle": "target_h",
            "profile_dir": pdir_val,
            "active": True,
            "posting": posting,
        }
    ]
    if profile_kind == "shared":
        accounts.append({
            "id": "acc_other",
            "platform": "instagram",
            "handle": "other_h",
            "profile_dir": pdir_val,
            "active": True,
            "posting": False,
        })

    yfile = home / "accounts.yaml"
    yfile.write_text(yaml.safe_dump({"accounts": accounts}), encoding="utf-8")
    before_yaml = yfile.read_bytes()
    cfg = config.load(home)

    monkeypatch.setattr(B, "chrome_holds_profile", lambda _p: chrome_busy)
    if bot_state == "running":
        procs = lambda: [(77777, f"{sys.executable} -m autoclip loop --home {home.resolve()}")]
    elif bot_state == "stopped":
        procs = lambda: []
    else:
        procs = lambda: None

    res = appbridge.verb_account_remove(cfg, account_id="acc_target", purge=purge, procs=procs)
    must_refuse = ((bot_state in ("running", "unknown")) and posting) or chrome_busy

    if must_refuse:
        assert res["ok"] is False
        assert yfile.read_bytes() == before_yaml, "AB8: YAML mutated despite refusal guard"
        assert marker.exists()
    else:
        if profile_kind == "in_profiles":
            assert res["ok"] is True
            remaining = [a["id"] for a in yaml.safe_load(yfile.read_text(encoding="utf-8"))["accounts"]]
            assert "acc_target" not in remaining
            if purge:
                assert not target_dir.exists()
            else:
                assert marker.exists()
        else:
            assert marker.exists(), f"AB8 CRITICAL: deleted unsafe profile_kind={profile_kind!r}"


# ---------------------------------------------------------------------------
# AB9: Strict --home ownership matching in bot-stop (all 3 ruling cases)
# ---------------------------------------------------------------------------

@seed(SEED)
@settings(max_examples=30, **HSETTINGS)
@given(
    home_kind=st.sampled_from(["exact", "other", "prefix", "missing_flag", "non_loop"]),
    pid_mode=st.sampled_from(["json_record", "no_record_unlocked", "no_record_locked"]),
    suffix=st.from_regex(r"[a-z0-9]{1,6}", fullmatch=True),
)
def test_ab9_bot_stop_home_ownership_property(fresh_dir, monkeypatch, home_kind, pid_mode, suffix):
    from autoclip import appbridge, config
    from autoclip.post import browser as B

    home = fresh_dir(f"h_{suffix}")
    home.mkdir(parents=True)
    (home / "accounts.yaml").write_text("accounts: []\n", encoding="utf-8")
    cfg = config.load(home)

    pid = 65001
    if os.name == "nt":
        win_fake = install_fake_win_proc_tools(monkeypatch, alive_pids={pid})
        killed = win_fake.killed
        monkeypatch.setattr(os, "kill", lambda p, sig: killed.append(p))
    else:
        killed = []
        monkeypatch.setattr(os, "kill", lambda p, sig: killed.append(p))
    if pid_mode == "json_record":
        (home / "bot.pid").write_text(bot_pid_record(pid, home), encoding="utf-8")

    if home_kind == "exact":
        cmd = f"{sys.executable} -m autoclip loop --home {home.resolve()}"
    elif home_kind == "other":
        other = fresh_dir(f"other_{suffix}")
        other.mkdir(parents=True)
        cmd = f"{sys.executable} -m autoclip loop --home {other.resolve()}"
    elif home_kind == "prefix":
        pref = Path(str(home.resolve()) + "_extra")
        pref.mkdir(parents=True, exist_ok=True)
        cmd = f"{sys.executable} -m autoclip loop --home {pref}"
    elif home_kind == "missing_flag":
        cmd = f"{sys.executable} -m autoclip loop"
    else:
        cmd = f"{sys.executable} -m unrelated_service --home {home.resolve()}"

    def fake_procs():
        if killed:
            return []
        return [(pid, cmd)]

    if pid_mode == "no_record_locked":
        with hold_loop_lock(home / "loop.lock"):
            res = appbridge.verb_bot_stop(cfg, procs=fake_procs, timeout_s=0.3)
    else:
        res = appbridge.verb_bot_stop(cfg, procs=fake_procs, timeout_s=0.3)

    if home_kind == "exact":
        if os.name == "nt":
            assert pid in killed and res["ok"] is True
        else:
            assert pid in killed or res["ok"] is True
    else:
        assert killed == [], f"AB9 CRITICAL: killed foreign process for {home_kind!r}: {cmd!r}"
        if pid_mode == "no_record_unlocked":
            assert res["ok"] is True
            assert res.get("running") is False
        else:
            assert res["ok"] is False
            assert res["code"] == "not_our_process"


# ---------------------------------------------------------------------------
# AB10: Non-git ops_root exclusion and AUTOCLIP_NO_SYNC suppression
# ---------------------------------------------------------------------------

@seed(SEED)
@settings(max_examples=20, **HSETTINGS)
@given(
    ops_has_git=st.booleans(),
    pub_has_git=st.booleans(),
    no_sync=st.sampled_from(["1", "0", ""]),
)
def test_ab10_non_git_repos_and_no_sync_property(fresh_dir, monkeypatch, ops_has_git, pub_has_git, no_sync):
    from autoclip import config, db, selfheal, selfupdate

    home = fresh_dir("ab10")
    home.mkdir(parents=True)
    pub = fresh_dir("ab10_pub")
    pub.mkdir(parents=True)
    ops = fresh_dir("ab10_ops")
    ops.mkdir(parents=True)
    if ops_has_git:
        (ops / ".git").mkdir()
    if pub_has_git:
        (pub / ".git").mkdir()

    monkeypatch.setenv("PUBLIKCLIP_REPO", str(pub))
    monkeypatch.setattr(selfupdate, "ops_root", lambda: ops)
    cfg = config.load(home)

    repo_list = selfupdate.repos(cfg)
    assert (ops in repo_list) is ops_has_git

    if no_sync == "1":
        monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
        conn = db.connect(cfg)
        try:
            def forbid_git(*a, **k):
                raise AssertionError("git must not run when AUTOCLIP_NO_SYNC=1")

            assert selfupdate.check_for_update(conn, cfg, now=NOW, git=forbid_git) == []
            assert selfupdate.record_start_heads(conn, cfg, git=forbid_git) == {}
            assert selfheal.sync_repos(cfg, conn, git=forbid_git) == []
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# AB11: Clip and campaign control transitions match state model
# ---------------------------------------------------------------------------

@seed(SEED)
@settings(max_examples=25, **HSETTINGS)
@given(
    clip_actions=st.lists(st.sampled_from(["approve", "hold", "drop", "retry", "post_next"]), min_size=1, max_size=6),
    camp_actions=st.lists(st.tuples(st.sampled_from(["work", "skip"]), st.booleans()), min_size=1, max_size=5),
)
def test_ab11_clip_and_campaign_transitions(fresh_dir, clip_actions, camp_actions):
    from autoclip import appbridge, appdata, config, db, joinpolicy, loop
    from autoclip.types import ClipRecord, Source

    home = fresh_dir("ab11")
    home.mkdir(parents=True)
    (home / "accounts.yaml").write_text(
        yaml.safe_dump({
            "accounts": [{
                "id": "ig_11",
                "platform": "instagram",
                "handle": "u11",
                "niche": "podcasts",
                "created_at": "2026-11-01",
                "profile_dir": "profiles/ig_11",
                "active_hours": "00:00-23:59",
                "active": True,
                "posting": True,
            }]
        }),
        encoding="utf-8",
    )
    cfg = config.load(home)
    conn = db.connect(cfg)
    try:
        camp = make_campaign(id="cr-p11", platforms=["instagram"], cpm_by_platform={"instagram": 3.5})
        db.save_campaign(conn, camp, status="joined")
        db.save_source(conn, Source(sha256="sha-p11", campaign_id="cr-p11", path=str(home / "s.mp4")))
        cpath = home / "c11.mp4"
        cpath.write_bytes(b"mp4")
        db.save_clip(
            conn,
            ClipRecord(
                id="c-p11",
                campaign_id="cr-p11",
                source_sha256="sha-p11",
                path=str(cpath),
                duration_s=20.0,
                score=82.0,
                best_platform="instagram",
                originality={"layers": ["captions", "crop", "music"]},
                caption_text="Test",
                hashtags=["#a", "#b", "#c"],
                title="Test",
            ),
            status="ready",
        )

        for act in clip_actions:
            cur_status = conn.execute("SELECT status FROM clips WHERE id=?", ("c-p11",)).fetchone()[0]
            cur_held = bool(db.kv_get(conn, "clip_hold:c-p11"))
            if act == "retry" and cur_status != "failed":
                conn.execute("UPDATE clips SET status='failed' WHERE id=?", ("c-p11",))
                conn.commit()
                cur_status = "failed"
            res = appbridge.verb_clip_set(cfg, clip_id="c-p11", action=act, account_id="ig_11" if act == "post_next" else None)
            status = conn.execute("SELECT status FROM clips WHERE id=?", ("c-p11",)).fetchone()[0]
            if act == "hold":
                if cur_status == "ready":
                    assert res["ok"] is True
                    assert status == "excluded"
                    assert db.kv_get(conn, "clip_hold:c-p11") is not None
                else:
                    assert res["ok"] is False
                    assert status == cur_status
            elif act == "drop":
                if cur_status in ("ready", "excluded"):
                    assert res["ok"] is True
                    assert status == "excluded"
                    assert db.kv_get(conn, "exclude_reason:c-p11") is not None
                else:
                    assert res["ok"] is False
                    assert status == cur_status
            elif act == "approve":
                if cur_status == "ready" or cur_held:
                    assert res["ok"] is True
                    assert status == "ready"
                    assert not db.kv_get(conn, "clip_hold:c-p11")
                else:
                    assert res["ok"] is False
            elif act == "retry":
                assert res["ok"] is True
                assert status == "ready"
            elif act == "post_next":
                if cur_status == "ready":
                    assert res["ok"] is True
                    assert db.kv_get(conn, "post_next:ig_11") == "c-p11"
                else:
                    assert res["ok"] is False

        ckey = appdata.campaign_key("cr-p11")
        skipped = False
        for cact, use_key in camp_actions:
            ident = ckey if use_key else "cr-p11"
            res = appbridge.verb_campaign_set(cfg, campaign_id=ident, action=cact)
            assert res["ok"] is True
            skipped = cact == "skip"
            val = db.kv_get(conn, f"{joinpolicy.NEVER_PREFIX}cr-p11")
            assert bool(val) is skipped

        if skipped:
            assert loop.pick_clip(conn, acct_by_id(cfg, "ig_11"), NOW, mark=False) is None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AB12: Clip job_id and clip_index round-trip across DB, appdata, and clip-job
# ---------------------------------------------------------------------------

@seed(SEED)
@settings(max_examples=30, **HSETTINGS)
@given(
    pair=st.one_of(
        st.tuples(st.none(), st.none()),
        st.tuples(st.from_regex(r"job_[A-Za-z0-9_-]{1,20}", fullmatch=True), st.integers(0, 50)),
    ),
    fname=st.from_regex(r"[A-Za-z0-9 _-]{1,14}\.mp4", fullmatch=True),
)
def test_ab12_clip_job_roundtrip(fresh_dir, pair, fname):
    job_id, clip_index = pair
    import shutil as _shutil
    from autoclip import appbridge, appdata, config, db
    from autoclip.types import ClipRecord, Source

    home = fresh_dir("ab12")
    pk_home = fresh_dir("ab12_pk")
    home.mkdir(parents=True)
    src_path = home / "s.mp4"
    src_path.write_bytes(b"source-video")
    (home / "accounts.yaml").write_text(
        f"settings:\n  publikclip_home: {json.dumps(str(pk_home))}\naccounts: []\n",
        encoding="utf-8",
    )
    cfg = config.load(home)
    cpath = home / fname.strip()
    if not str(cpath.name):
        cpath = home / "clip.mp4"

    jdir = None
    if job_id is not None:
        jdir = pk_home / "jobs" / job_id
        jdir.mkdir(parents=True)
        (jdir / "ingest.json").write_text(json.dumps({"media_path": str(src_path)}), encoding="utf-8")

    conn = db.connect(cfg)
    try:
        db.save_campaign(conn, make_campaign(id="cr-12"), status="joined")
        db.save_source(conn, Source(sha256="sha-12", campaign_id="cr-12", path=str(src_path)))
        rec = ClipRecord(
            id="c-12",
            campaign_id="cr-12",
            source_sha256="sha-12",
            path=str(cpath),
            job_id=job_id,
            clip_index=clip_index,
        )
        db.save_clip(conn, rec, status="ready")
        got = db.get_clip(conn, "c-12")
        assert got is not None
        assert got.job_id == job_id
        assert got.clip_index == clip_index
        assert appdata._clip_job({"job_id": job_id, "clip_index": clip_index}) == (job_id, clip_index)
    finally:
        conn.close()

    res = appbridge.verb_clip_job(cfg, clip_id="c-12")
    if job_id is not None:
        assert res["ok"] is True
        assert res["job_id"] == job_id
        assert res["clip_index"] == clip_index
        assert res["path"] == str(cpath)
        assert jdir is not None
        _shutil.rmtree(jdir)
        res_gone = appbridge.verb_clip_job(cfg, clip_id="c-12")
        assert res_gone["ok"] is False
        assert res_gone["code"] == "job_gone"
    else:
        assert res["ok"] is False
        assert res["code"] == "no_job"
