"""CLI tests for App Hooks AH6 (bot-pause/resume), AH7 (account-resume), AH8 (limits-get/set),
AH9 (adlabel-status/fix), and AH13 (status warmup + paused_by_hand).

Written strictly from docs/INVARIANTS.md (AH6 to AH9, AH13, AB2), ux-contract.md, and CONTRACT-NOTES.md.
"""
from __future__ import annotations

import json
import os
import signal
import yaml
from pathlib import Path

import abkit
import apphookkit as kit
from autoclip import config, db


# ---------------------------------------------------------------------------
# AH6: bot-pause and bot-resume
# ---------------------------------------------------------------------------


def test_ah6_bot_pause_resume_idempotent_status_and_works_when_db_locked(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    conn.close()

    # Initially not paused.
    st0 = kit.run_hook(home, ["status"])
    assert st0["ok"] is True
    assert st0["paused_by_hand"] is False
    assert st0["bot"]["paused_by_hand"] is False

    # Pause with custom reason (quotes + accents + emoji).
    reason1 = 'Coffee break "café" ☕'
    p1 = kit.run_hook(home, ["bot-pause", "--reason", reason1])
    assert p1["ok"] is True
    assert p1["paused_by_hand"] is True
    assert p1["reason"] == reason1
    assert (home / "PAUSE").exists()

    # Repeat pause overwrites cleanly and stays paused.
    p2 = kit.run_hook(home, ["bot-pause", "--reason", "second reason"])
    assert p2["ok"] is True
    assert p2["paused_by_hand"] is True
    assert p2["reason"] == "second reason"

    st1 = kit.run_hook(home, ["status"])
    assert st1["ok"] is True
    assert st1["paused_by_hand"] is True
    assert st1["bot"]["paused_by_hand"] is True

    # Works even while loop.lock AND SQLite exclusive lock are held!
    with abkit.hold_loop_lock(home / "loop.lock"), kit.hold_db_write_lock(home / "state.db"):
        res_unpause = kit.run_hook(home, ["bot-resume"])
        assert res_unpause["ok"] is True
        assert res_unpause["paused_by_hand"] is False
        assert res_unpause["was_paused"] is True

        # Repeat resume when not paused returns was_paused=False.
        res_again = kit.run_hook(home, ["bot-resume"])
        assert res_again["ok"] is True
        assert res_again["paused_by_hand"] is False
        assert res_again["was_paused"] is False

        # Pause again while DB is locked.
        res_pause_locked = kit.run_hook(home, ["bot-pause"])
        assert res_pause_locked["ok"] is True
        assert res_pause_locked["paused_by_hand"] is True

    # Resume and verify status clears paused_by_hand.
    kit.run_hook(home, ["bot-resume"])
    st2 = kit.run_hook(home, ["status"])
    assert st2["paused_by_hand"] is False
    assert st2["bot"]["paused_by_hand"] is False

    # Empty new home works without state.db.
    empty_home = tmp_path / "empty-pause-home"
    pe = kit.run_hook(empty_home, ["bot-pause", "--reason", "fresh"])
    assert pe["ok"] is True
    assert pe["paused_by_hand"] is True
    assert not (empty_home / "state.db").exists()
    re_ = kit.run_hook(empty_home, ["bot-resume"])
    assert re_["ok"] is True
    assert re_["was_paused"] is True

    # Bad args -> bad_args.
    assert kit.run_hook(home, ["bot-resume", "--unknown"])["code"] == "bad_args"


# ---------------------------------------------------------------------------
# AH7: account-resume
# ---------------------------------------------------------------------------


def test_ah7_account_resume_records_event_idempotent_and_validates_account(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        db.record_event(conn, "ig1", "login_required", "cookie expired")
        db.record_event(conn, "event_only_acct", "login_required", "historical event")
    finally:
        conn.close()

    # Known account from accounts.yaml -> records resumed event.
    r1 = kit.run_hook(home, ["account-resume", "--id", "ig1"])
    assert r1["ok"] is True

    # Repeat with --full-volume is idempotent and succeeds.
    r2 = kit.run_hook(home, ["account-resume", "--id", "ig1", "--full-volume"])
    assert r2["ok"] is True

    # Account known only via account_events also succeeds.
    r_ev = kit.run_hook(home, ["account-resume", "--id", "event_only_acct"])
    assert r_ev["ok"] is True

    conn = db.connect(config.load(home))
    try:
        kinds = [
            row[0]
            for row in conn.execute(
                "SELECT kind FROM account_events WHERE account_id='ig1' ORDER BY rowid"
            ).fetchall()
        ]
        assert "resumed" in kinds
    finally:
        conn.close()

    # Unknown account -> no_such_account.
    r_unk = kit.run_hook(home, ["account-resume", "--id", "ghost_acct"])
    assert r_unk["ok"] is False
    assert r_unk["code"] == "no_such_account"

    # Empty new home -> no_such_account AND must NOT create state.db.
    empty_home = tmp_path / "empty-resume-home"
    r_emp = kit.run_hook(empty_home, ["account-resume", "--id", "ghost_acct"])
    assert r_emp["ok"] is False
    assert r_emp["code"] == "no_such_account"
    assert not (empty_home / "state.db").exists()

    # Busy DB -> db_locked; works while loop.lock is held; missing arg -> bad_args.
    with kit.hold_db_write_lock(home / "state.db"):
        r_lock = kit.run_hook(home, ["account-resume", "--id", "ig1"])
        assert r_lock["ok"] is False
        assert r_lock["code"] == "db_locked"

    with abkit.hold_loop_lock(home / "loop.lock"):
        assert kit.run_hook(home, ["account-resume", "--id", "ig1"])["ok"] is True

    assert kit.run_hook(home, ["account-resume"])["code"] == "bad_args"


# ---------------------------------------------------------------------------
# AH8: limits-get and limits-set
# ---------------------------------------------------------------------------


def test_ah8_limits_get_readonly_empty_home_and_ranges(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(
        home,
        active_hours="09:00-23:00",
        paid_per_day=2,
        min_gap_between_posts_min=15,
        editable_max_gb=20,
    )
    conn.close()

    before = kit.snapshot_tree(home)
    res = kit.run_hook(home, ["limits-get"])
    after = kit.snapshot_tree(home)
    kit.assert_tree_unchanged(before, after, "limits-get read-only")

    assert res["ok"] is True
    assert res["posting_hours"] == "09:00-23:00"
    assert res["paid_per_day"] == 2
    assert res["min_gap_minutes"] == 15
    assert res["disk_cap_gb"] == 20
    assert res["hold_new_clips"] is False
    assert isinstance(res["ranges"], dict)
    assert {"paid_per_day", "min_gap_minutes", "disk_cap_gb"}.issubset(res["ranges"].keys())

    # Empty new home never creates AUTOCLIP_HOME or state.db.
    empty_home = tmp_path / "empty-limits-home"
    r_emp = kit.run_hook(empty_home, ["limits-get"])
    assert r_emp["ok"] is True
    assert not empty_home.exists()

    # Works while loop.lock is held; busy DB -> db_locked.
    with abkit.hold_loop_lock(home / "loop.lock"):
        assert kit.run_hook(home, ["limits-get"])["ok"] is True
    with kit.hold_db_write_lock(home / "state.db"):
        r_lock = kit.run_hook(home, ["limits-get"])
        assert r_lock["ok"] is False
        assert r_lock["code"] == "db_locked"


def test_ah8_limits_set_atomic_validation_comments_db_lock_and_loop_pickup(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(
        home,
        active_hours="09:00-22:00",
        paid_per_day=2,
        min_gap_between_posts_min=15,
        editable_max_gb=20,
        include_nested_clips_cap=True,
    )
    conn.close()

    # Missing all flags -> bad_args, nothing written.
    snap0 = kit.snapshot_tree(home)
    r_empty = kit.run_hook(home, ["limits-set"])
    assert r_empty["ok"] is False
    assert r_empty["code"] == "bad_args"
    kit.assert_tree_unchanged(snap0, kit.snapshot_tree(home), "limits-set no flags")

    # Single bad flag combined with valid flags must refuse atomically (nothing half-saved in YAML or DB!).
    bad_combos = [
        ["--paid-per-day", "1", "--min-gap-minutes", "4"],
        ["--paid-per-day", "1", "--min-gap-minutes", "181"],
        ["--min-gap-minutes", "30", "--paid-per-day", "0"],
        ["--min-gap-minutes", "30", "--paid-per-day", "3"],
        ["--paid-per-day", "1", "--disk-cap-gb", "0"],
        ["--paid-per-day", "1", "--disk-cap-gb", "501"],
        ["--paid-per-day", "1", "--posting-hours", "10:00-10:00"],
        ["--paid-per-day", "1", "--posting-hours", "25:00-12:00"],
        ["--paid-per-day", "1", "--posting-hours", "not-hours"],
        ["--paid-per-day", "1", "--hold-new-clips", "true", "--disk-cap-gb", "999"],
    ]
    for flags in bad_combos:
        r_bad = kit.run_hook(home, ["limits-set", *flags])
        assert r_bad["ok"] is False
        assert r_bad["code"] == "invalid_limit", f"flags={flags} -> {r_bad}"
        kit.assert_tree_unchanged(snap0, kit.snapshot_tree(home), f"limits-set atomic refusal {flags}")

    # Busy SQLite when hold_new_clips is updated alongside YAML fields -> db_locked BEFORE writing YAML!
    yaml_before = (home / "accounts.yaml").read_bytes()
    with kit.hold_db_write_lock(home / "state.db"):
        r_lock = kit.run_hook(
            home,
            ["limits-set", "--paid-per-day", "1", "--hold-new-clips", "true"],
        )
        assert r_lock["ok"] is False
        assert r_lock["code"] == "db_locked"
    assert (home / "accounts.yaml").read_bytes() == yaml_before

    # Valid update across all 5 fields at boundary values; comments, unrelated keys, and nested clips cap preserved.
    r_ok = kit.run_hook(
        home,
        [
            "limits-set",
            "--posting-hours", "00:00-23:59",
            "--paid-per-day", "1",
            "--min-gap-minutes", "180",
            "--disk-cap-gb", "500",
            "--hold-new-clips", "true",
        ],
    )
    assert r_ok["ok"] is True
    assert r_ok["posting_hours"] == "00:00-23:59"
    assert r_ok["paid_per_day"] == 1
    assert r_ok["min_gap_minutes"] == 180
    assert r_ok["disk_cap_gb"] == 500
    assert r_ok["hold_new_clips"] is True

    raw_yaml = (home / "accounts.yaml").read_text(encoding="utf-8")
    assert kit.YAML_COMMENT_HEADER.strip() in raw_yaml
    assert kit.YAML_COMMENT_INLINE.strip() in raw_yaml
    assert f"{kit.UNRELATED_KEY_NAME}: {kit.UNRELATED_KEY_VALUE}" in raw_yaml
    parsed = yaml.safe_load(raw_yaml)
    assert parsed["settings"]["custom_nested_keep"] == "preserve-me-42"
    assert parsed["settings"]["clips"]["editable_max_gb"] == 500
    assert parsed["settings"]["clips"]["extra_clip_setting"] == "keep-me"

    # Repeat call is idempotent.
    r_rep = kit.run_hook(home, ["limits-set", "--paid-per-day", "1", "--hold-new-clips", "true"])
    assert r_rep["ok"] is True

    # Running loop uses new limits on its next pass: with hold_new_clips=True, db.save_clip holds new clips!
    cfg = config.load(home)
    conn = db.connect(cfg)
    try:
        kit.seed_campaign(conn, cid="cr-hold-check", source="contentrewards", status="joined")
        from autoclip.types import ClipRecord

        new_path = kit.make_dummy_mp4(home / "clips" / "clip-new-held.mp4")
        rec = ClipRecord(
            id="clip-new-held",
            campaign_id="cr-hold-check",
            source_sha256="sha-new-held",
            path=str(new_path),
            duration_s=25.0,
            score=80.0,
            best_platform="instagram",
            caption_text="Hold test #Ad",
            hashtags=["#podcast"],
            title="Hold test",
        )
        db.save_clip(conn, rec, status="ready")
        row = conn.execute("SELECT status FROM clips WHERE id='clip-new-held'").fetchone()
        assert row is not None and row[0] == "excluded", "hold_new_clips=True must hold newly saved clips on next pass"
    finally:
        conn.close()

    # Updating posting_hours outside now causes the bot loop on next pass to skip, while Post now is still allowed (AH5).
    r_excl = kit.run_hook(home, ["limits-set", "--posting-hours", kit.active_hours_excluding_now("UTC")])
    assert r_excl["ok"] is True
    from autoclip import loop

    cfg_excl = config.load(home)
    conn = db.connect(cfg_excl)
    try:
        kit.seed_clip(conn, home, clip_id="clip-hours-next", campaign_id="cr-hold-check", platform="instagram", status="ready")
        loop_res = loop.post_stage(conn, cfg_excl, account_id="ig1", dry_run=True)
        assert all(item.get("action") == "skip" for item in loop_res), (
            f"expected bot loop to skip outside updated posting_hours, got {loop_res!r}"
        )
    finally:
        conn.close()
    ev = tmp_path / "hours_ev.jsonl"
    r_pn = kit.run_hook(
        home,
        ["post-now", "--clip", "clip-hours-next", "--account", "ig1"],
        fake_upload=True,
        upload_events=ev,
    )
    assert r_pn["ok"] is True, f"AH5: manual post-now is not bound by posting_hours: {r_pn!r}"
    assert len(kit.read_jsonl(ev)) == 1


# ---------------------------------------------------------------------------
# AH9: adlabel-status and adlabel-fix
# ---------------------------------------------------------------------------


def test_ah9_adlabel_status_and_fix_counts_dry_run_paused_limits_and_dedupe(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        kit.seed_campaign(conn, cid="cr-dl", source="contentrewards", status="joined", platforms=["instagram", "youtube"])
        # Paid post WITH label (handed text contains #Ad).
        kit.seed_clip(conn, home, clip_id="c-with", campaign_id="cr-dl", platform="instagram", status="posted")
        kit.seed_post(conn, clip_id="c-with", account_id="ig1", platform="instagram", status="published", idempotency_key="ik-with")
        conn.execute(
            "INSERT OR REPLACE INTO kv(key, value) VALUES (?,?)",
            ("handed_text:ik-with", json.dumps({"title": "", "body": "Great clip #Ad"})),
        )
        # Paid post WITHOUT label (handed text has no disclosure).
        kit.seed_clip(conn, home, clip_id="c-without", campaign_id="cr-dl", platform="instagram", status="posted")
        kit.seed_post(conn, clip_id="c-without", account_id="ig1", platform="instagram", status="published", idempotency_key="ik-without")
        conn.execute(
            "INSERT OR REPLACE INTO kv(key, value) VALUES (?,?)",
            ("handed_text:ik-without", json.dumps({"title": "", "body": "Great clip with no tag"})),
        )
        # Paid post with UNKNOWN label (no handed text recorded).
        kit.seed_clip(conn, home, clip_id="c-unk", campaign_id="cr-dl", platform="youtube", status="posted")
        kit.seed_post(conn, clip_id="c-unk", account_id="yt1", platform="youtube", status="published", idempotency_key="ik-unk")
        conn.commit()
    finally:
        conn.close()

    # adlabel-status is strictly read-only and reports 3-way counts.
    before = kit.snapshot_tree(home)
    st = kit.run_hook(home, ["adlabel-status"])
    kit.assert_tree_unchanged(before, kit.snapshot_tree(home), "adlabel-status read-only")
    assert st["ok"] is True
    assert st["total"] == 3
    assert st["with_label"] + st["without_label"] + st["unknown"] == st["total"]
    assert st["with_label"] >= 1
    assert isinstance(st["by_platform"], dict)
    assert st["running"] is False
    assert isinstance(st["limit_max"], int) and st["limit_max"] >= 1

    # Empty new home never creates state.db.
    empty_home = tmp_path / "empty-adlabel-home"
    r_emp = kit.run_hook(empty_home, ["adlabel-status"])
    assert r_emp["ok"] is True
    assert r_emp["total"] == 0
    assert not empty_home.exists()

    # Busy DB -> db_locked on adlabel-status.
    with kit.hold_db_write_lock(home / "state.db"):
        assert kit.run_hook(home, ["adlabel-status"])["code"] == "db_locked"

    # adlabel-fix invalid limits (non-positive / non-int) -> invalid_limit.
    for bad_lim in ("0", "-1", "abc"):
        r_bad = kit.run_hook(home, ["adlabel-fix", "--limit", bad_lim], fake_adlabel=True)
        assert r_bad["ok"] is False, f"--limit {bad_lim} should fail: {r_bad!r}"
        assert r_bad["code"] in ("invalid_limit", "bad_args"), f"--limit {bad_lim}: {r_bad!r}"

    # adlabel-fix --dry-run is strictly read-only and spawns no background job.
    before_dry = kit.snapshot_tree(home)
    r_dry = kit.run_hook(home, ["adlabel-fix", "--limit", "2", "--dry-run"], fake_adlabel=True)
    kit.assert_tree_unchanged(before_dry, kit.snapshot_tree(home), "adlabel-fix --dry-run")
    assert r_dry["ok"] is True

    # adlabel-fix live refuses when paused -> bot_paused.
    kit.run_hook(home, ["bot-pause", "--reason", "hold backfill"])
    r_paused = kit.run_hook(home, ["adlabel-fix", "--limit", "2"], fake_adlabel=True)
    assert r_paused["ok"] is False
    assert r_paused["code"] == "bot_paused"
    kit.run_hook(home, ["bot-resume"])

    # Live adlabel-fix spawns a detached process; second call while alive returns already_running=True.
    started_marker = tmp_path / "adlabel_started.pid"
    adlabel_events = tmp_path / "adlabel_events.jsonl"
    spawned_pid: int | None = None
    try:
        r_start = kit.run_hook(
            home,
            ["adlabel-fix", "--limit", "2"],
            fake_adlabel=True,
            adlabel_delay_s=8.0,
            adlabel_started=started_marker,
            adlabel_events=adlabel_events,
        )
        assert r_start["ok"] is True
        assert r_start.get("started") is True
        assert r_start.get("running") is True
        spawned_pid = int(r_start["pid"])
        kit.wait_for_file(started_marker, timeout_s=15.0)

        # Repeat call while alive must NOT start a second process.
        r_second = kit.run_hook(
            home,
            ["adlabel-fix", "--limit", "2"],
            fake_adlabel=True,
            adlabel_delay_s=8.0,
            adlabel_events=adlabel_events,
        )
        assert r_second["ok"] is True
        assert r_second.get("started") is False
        assert r_second.get("already_running") is True
        assert r_second.get("running") is True
        assert int(r_second["pid"]) == spawned_pid
        assert len(kit.read_jsonl(adlabel_events)) == 1
    finally:
        if spawned_pid is not None:
            try:
                abkit.REAL_OS_KILL(spawned_pid, signal.SIGKILL)
            except OSError:
                pass




def test_ah9_adlabel_fix_refuses_limit_above_5(tmp_path: Path):
    """AH9 specifies --limit 1..5; limit 6 must be refused with invalid_limit."""
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    conn.close()

    r = kit.run_hook(home, ["adlabel-fix", "--limit", "6"], fake_adlabel=True, adlabel_delay_s=0.1)
    stray = r.get("pid")
    if isinstance(stray, int):
        try:
            abkit.REAL_OS_KILL(stray, signal.SIGKILL)
        except OSError:
            pass
        kit.wait_for_pid_exit(stray, timeout_s=5.0)
    assert r["ok"] is False, f"--limit 6 accepted despite AH9 1..5 range: {r!r}"
    assert r["code"] == "invalid_limit"

# ---------------------------------------------------------------------------
# AH13: status warm-up progress, paused_by_hand, and exact 12 accounts[] keys
# ---------------------------------------------------------------------------


def test_ah13_status_preserves_account_keys_and_exposes_warmup_and_ad_label(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        kit.seed_campaign(conn, cid="cr-st", source="contentrewards", status="joined", platforms=["instagram", "youtube"])
        kit.seed_clip(conn, home, clip_id="c-st-1", campaign_id="cr-st", platform="instagram", status="ready")
        kit.seed_post(conn, clip_id="c-st-1", account_id="ig1", platform="instagram", status="published", idempotency_key="ik-st-1")
        conn.execute(
            "INSERT OR REPLACE INTO kv(key, value) VALUES (?,?)",
            ("handed_text:ik-st-1", json.dumps({"title": "", "body": "Paid clip #Ad"})),
        )
        conn.commit()
    finally:
        conn.close()

    before = kit.snapshot_tree(home)
    st = kit.run_hook(home, ["status"])
    kit.assert_tree_unchanged(before, kit.snapshot_tree(home), "status read-only")

    assert st["ok"] is True
    assert "paused_by_hand" in st and st["paused_by_hand"] is False
    assert "paused_by_hand" in st["bot"] and st["bot"]["paused_by_hand"] is False

    # Exact 12 keys preserved on accounts[] (AB2 + AH13).
    assert isinstance(st["accounts"], list) and len(st["accounts"]) >= 3
    for acct in st["accounts"]:
        assert set(acct.keys()) == abkit.ACCOUNT_KEYS, f"accounts[] key drift: {set(acct.keys())}"
        assert "next_slot_at" in acct

    # account_warmup map + desk.accounts[] warmup fields.
    aw = st.get("account_warmup")
    assert isinstance(aw, dict)
    assert "ig_warm" in aw and "ig1" in aw
    # ig_warm is 2 days old -> in warmup, integer warmup_day >= 1 and warmup_days >= warmup_day.
    assert isinstance(aw["ig_warm"]["warmup_day"], int) and aw["ig_warm"]["warmup_day"] >= 1
    assert isinstance(aw["ig_warm"]["warmup_days"], int) and aw["ig_warm"]["warmup_days"] >= aw["ig_warm"]["warmup_day"]
    # ig1 is 20 days old -> warmup complete -> MUST be null, NEVER 0!
    assert aw["ig1"]["warmup_day"] is None
    assert aw["ig1"]["warmup_days"] is None

    desk = st.get("desk")
    assert isinstance(desk, dict)
    desk_accts = {a["account"]: a for a in desk.get("accounts", []) if isinstance(a, dict) and "account" in a}
    assert desk_accts["ig_warm"]["warmup_day"] == aw["ig_warm"]["warmup_day"]
    assert desk_accts["ig_warm"]["warmup_days"] == aw["ig_warm"]["warmup_days"]
    assert desk_accts["ig1"]["warmup_day"] is None
    assert desk_accts["ig1"]["warmup_days"] is None

    # Per-clip ad_label on desk.stored_clips[] and desk.posts[] (CONTRACT-NOTES #1).
    valid_labels = {"none", "hashtag", "platform switch", "missing"}
    for row in desk.get("stored_clips", []):
        assert row.get("ad_label") in valid_labels, f"stored_clips ad_label={row.get('ad_label')!r}"

    # Empty new home creates nothing; works while loop.lock is held; busy DB -> db_locked.
    empty_home = tmp_path / "empty-status-home"
    r_emp = kit.run_hook(empty_home, ["status"])
    assert r_emp["ok"] is True
    assert not empty_home.exists()

    with abkit.hold_loop_lock(home / "loop.lock"):
        assert kit.run_hook(home, ["status"])["ok"] is True

    with kit.hold_db_write_lock(home / "state.db"):
        r_lock = kit.run_hook(home, ["status"])
        assert r_lock["ok"] is False
        assert r_lock["code"] == "db_locked"


def test_ah13_status_desk_posts_include_ad_label(tmp_path: Path):
    """CONTRACT-NOTES #1: each entry of status.desk.posts[] must include ad_label."""
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        kit.seed_campaign(conn, cid="cr-st2", source="contentrewards", status="joined", platforms=["instagram"])
        kit.seed_clip(conn, home, clip_id="c-st-2", campaign_id="cr-st2", platform="instagram", status="posted")
        kit.seed_post(conn, clip_id="c-st-2", account_id="ig1", platform="instagram", status="published", idempotency_key="ik-st-2")
        conn.execute(
            "INSERT OR REPLACE INTO kv(key, value) VALUES (?,?)",
            ("handed_text:ik-st-2", json.dumps({"title": "", "body": "Paid clip #Ad"})),
        )
        conn.commit()
    finally:
        conn.close()

    st = kit.run_hook(home, ["status"])
    assert st["ok"] is True
    posts = (st.get("desk") or {}).get("posts", [])
    assert len(posts) >= 1
    valid_labels = {"none", "hashtag", "platform switch", "missing"}
    for row in posts:
        assert row.get("ad_label") in valid_labels, f"desk.posts[] missing valid ad_label: {row!r}"
