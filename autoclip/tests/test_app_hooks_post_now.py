"""CLI tests for App Hook AH5 (post-now).

Written strictly from docs/INVARIANTS.md (AH5, AB3, EC, DL, D1 to D3), ux-contract.md, and CONTRACT-NOTES.md.
Calls `autoclip app post-now` as a real OS process against a real home folder and SQLite database,
replacing ONLY the social upload boundary via tests/app_hooks_site_hook/sitecustomize.py.
"""
from __future__ import annotations

import json
import os
import signal
from datetime import timedelta
from pathlib import Path

import abkit
import apphookkit as kit
from autoclip import config, db


def _setup_postable_home(
    tmp_path: Path,
    *,
    name: str = "home",
    active_hours: str | None = None,
    paid_per_day: int = 2,
    min_gap_between_posts_min: int = 15,
    campaign_status: str = "joined",
    requires_pre_approval: bool = False,
    intake_open: bool | None = True,
    clip_status: str = "ready",
    platform: str = "instagram",
    caption_text: str = "He quit a six figure job for this one idea #Ad",
    title: str = "Why founders quit early",
) -> tuple[Path, Path]:
    home = tmp_path / name
    events = tmp_path / f"{name}_uploads.jsonl"
    _cfg, conn = kit.seed_real_home(
        home,
        active_hours=active_hours or kit.active_hours_including_now(),
        paid_per_day=paid_per_day,
        min_gap_between_posts_min=min_gap_between_posts_min,
    )
    try:
        kit.seed_campaign(
            conn,
            cid="cr-post-1",
            source="contentrewards",
            title="Postable Podcast",
            status=campaign_status,
            platforms=["instagram", "youtube"],
            requires_pre_approval=requires_pre_approval,
            intake_open=intake_open,
        )
        kit.seed_clip(
            conn,
            home,
            clip_id="clip-1",
            campaign_id="cr-post-1",
            platform=platform,
            status=clip_status,
            title=title,
            caption_text=caption_text,
        )
    finally:
        conn.close()
    return home, events


def test_ah5_post_now_live_success_and_twice_in_a_row_posts_once(tmp_path: Path):
    home, events = _setup_postable_home(tmp_path)

    r1 = kit.run_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=events,
    )
    assert r1["ok"] is True
    uploads_after_1 = kit.read_jsonl(events)
    assert len(uploads_after_1) == 1

    # Second call for the same clip refuses with already_posted and never uploads again.
    r2 = kit.run_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=events,
    )
    assert r2["ok"] is False
    assert r2["code"] == "already_posted"
    uploads_after_2 = kit.read_jsonl(events)
    assert len(uploads_after_2) == 1


def test_ah5_post_now_dry_run_posts_nothing_and_is_strictly_readonly(tmp_path: Path):
    home, events = _setup_postable_home(tmp_path)
    before = kit.snapshot_tree(home)

    r = kit.run_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig1", "--dry-run"],
        fake_upload=True,
        upload_events=events,
    )
    after = kit.snapshot_tree(home)
    kit.assert_tree_unchanged(before, after, "post-now --dry-run read-only")
    assert r["ok"] is True
    assert kit.read_jsonl(events) == []


def test_ah5_post_now_two_at_the_same_moment_posts_at_most_once(tmp_path: Path):
    home, events = _setup_postable_home(tmp_path)
    entered = tmp_path / "entered.pid"

    p1 = kit.spawn_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=events,
        upload_delay_s=0.8,
        upload_entered=entered,
    )
    # Wait until p1 has entered upload (holding the per-clip lock), then fire p2 concurrently.
    kit.wait_for_file(entered, timeout_s=60.0)
    p2 = kit.spawn_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=events,
        upload_delay_s=0.1,
    )

    out2, err2 = p2.communicate(timeout=120.0)
    out1, err1 = p1.communicate(timeout=120.0)
    res1 = kit.assert_single_json_contract(p1.returncode, out1, err1, cmd_desc="post-now concurrent #1")
    res2 = kit.assert_single_json_contract(p2.returncode, out2, err2, cmd_desc="post-now concurrent #2")

    uploads = kit.read_jsonl(events)
    assert len(uploads) == 1, f"Expected exactly 1 social upload across concurrent calls, got {len(uploads)}"

    oks = [r for r in (res1, res2) if r["ok"]]
    fails = [r for r in (res1, res2) if not r["ok"]]
    assert len(oks) == 1, f"Expected 1 ok and 1 refusal, got res1={res1} res2={res2}"
    assert len(fails) == 1
    assert fails[0]["code"] == "already_posted"


def test_ah5_post_now_killed_in_the_middle_never_double_posts(tmp_path: Path):
    home, events = _setup_postable_home(tmp_path)
    entered = tmp_path / "mid_kill.pid"

    proc = kit.spawn_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=events,
        upload_delay_s=15.0,
        upload_entered=entered,
        mark_unknown=True,
    )
    kit.wait_for_file(entered, timeout_s=60.0)

    # Kill the post-now process abruptly right in the middle of the social upload.
    if os.name == "nt":
        proc.kill()
    else:
        abkit.REAL_OS_KILL(proc.pid, signal.SIGKILL)
    proc.communicate(timeout=10.0)

    # Database must remain intact and readable.
    st = kit.run_hook(home, ["status"])
    assert st["ok"] is True

    # A follow-up post-now for the same clip must NOT perform a fresh upload because an in-flight/unknown post exists.
    r_retry = kit.run_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=events,
    )
    assert r_retry["ok"] is False
    assert r_retry["code"] in ("already_posted", "post_refused")
    assert len(kit.read_jsonl(events)) == 0


def test_ah5_post_now_allowed_outside_posting_hours(tmp_path: Path):
    """AH5: posting hours bind the bot loop, not a manual press of Post now."""
    home, events = _setup_postable_home(tmp_path, active_hours=kit.active_hours_excluding_now("UTC"))
    r = kit.run_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=events,
    )
    assert r["ok"] is True, f"AH5: post-now outside posting hours must succeed: {r!r}"
    assert len(kit.read_jsonl(events)) == 1


def test_ah5_post_now_refuses_minimum_gap(tmp_path: Path):
    home, events = _setup_postable_home(tmp_path, min_gap_between_posts_min=60)
    conn = db.connect(config.load(home))
    try:
        kit.seed_clip(conn, home, clip_id="clip-prev", campaign_id="cr-post-1", platform="instagram", status="posted")
        recent = (kit.now_utc() - timedelta(minutes=2)).isoformat()
        kit.seed_post(conn, clip_id="clip-prev", account_id="ig1", platform="instagram", status="published", posted_at=recent)
    finally:
        conn.close()

    r = kit.run_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=events,
    )
    assert r["ok"] is False
    assert r["code"] == "post_refused"
    assert kit.read_jsonl(events) == []


def test_ah5_post_now_refuses_daily_limit(tmp_path: Path):
    home, events = _setup_postable_home(tmp_path, paid_per_day=1, min_gap_between_posts_min=5)
    conn = db.connect(config.load(home))
    try:
        kit.seed_clip(conn, home, clip_id="clip-earlier", campaign_id="cr-post-1", platform="instagram", status="posted")
        earlier = (kit.now_utc() - timedelta(minutes=30)).isoformat()
        kit.seed_post(conn, clip_id="clip-earlier", account_id="ig1", platform="instagram", status="published", posted_at=earlier)
    finally:
        conn.close()

    r = kit.run_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=events,
    )
    assert r["ok"] is False
    assert r["code"] == "post_refused"
    assert kit.read_jsonl(events) == []


def test_ah5_post_now_refuses_paused_bot(tmp_path: Path):
    home, events = _setup_postable_home(tmp_path)
    kit.run_hook(home, ["bot-pause", "--reason", "manual pause"])
    r = kit.run_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=events,
    )
    assert r["ok"] is False
    assert r["code"] == "post_refused"
    assert kit.read_jsonl(events) == []


def test_ah5_post_now_refuses_stopped_inactive_posting_off_and_wrong_account(tmp_path: Path):
    home, events = _setup_postable_home(tmp_path)

    # 1. posting == False
    r_off = kit.run_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig_off"],
        fake_upload=True,
        upload_events=events,
    )
    assert r_off["ok"] is False
    assert r_off["code"] == "post_refused"

    # 2. active == False
    r_inact = kit.run_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig_inactive"],
        fake_upload=True,
        upload_events=events,
    )
    assert r_inact["ok"] is False
    assert r_inact["code"] == "post_refused"

    # 3. Stopped account via login_required / blocked event in account_events
    conn = db.connect(config.load(home))
    try:
        db.record_event(conn, "ig1", "login_required", "session expired")
    finally:
        conn.close()

    r_stopped = kit.run_hook(
        home,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=events,
    )
    assert r_stopped["ok"] is False
    assert r_stopped["code"] == "post_refused"

    # 4. Wrong account check recorded via appbridge.verb_account_check on a clean home
    home2, events2 = _setup_postable_home(tmp_path, name="home_wrong_acct")
    from autoclip import appbridge

    cfg2 = config.load(home2)
    abkit.seed_profile_dir(home2, "profiles/ig1")
    chk = appbridge.verb_account_check(
        cfg2,
        account_id="ig1",
        opener=abkit.make_opener(abkit.make_instagram_page(handle="someone_else")),
        now=kit.now_utc(),
    )
    assert chk["ok"] is True and chk["state"] == "wrong_account"
    conn2 = db.connect(cfg2)
    try:
        assert db.account_wrong_account(conn2, "ig1") is True
    finally:
        conn2.close()

    r_wrong = kit.run_hook(
        home2,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=events2,
    )
    assert r_wrong["ok"] is False
    assert r_wrong["code"] == "post_refused"
    assert kit.read_jsonl(events) == []
    assert kit.read_jsonl(events2) == []


def test_ah5_post_now_refuses_closed_campaign_missing_approval_and_missing_ad_label(tmp_path: Path):
    # 1. Closed campaign (status='done')
    home_closed, ev_closed = _setup_postable_home(tmp_path, name="closed", campaign_status="done")
    r_closed = kit.run_hook(
        home_closed,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=ev_closed,
    )
    assert r_closed["ok"] is False
    assert r_closed["code"] == "post_refused"
    assert kit.read_jsonl(ev_closed) == []

    # 2. Missing approval: campaign requires pre-approval (D1 to D3)
    home_pre, ev_pre = _setup_postable_home(tmp_path, name="preapproval", requires_pre_approval=True)
    r_pre = kit.run_hook(
        home_pre,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=ev_pre,
    )
    assert r_pre["ok"] is False
    assert r_pre["code"] == "post_refused"
    assert kit.read_jsonl(ev_pre) == []

    # 3. Missing approval: clip held for owner review (excluded + clip_hold)
    home_held, ev_held = _setup_postable_home(tmp_path, name="held", clip_status="excluded")
    conn = db.connect(config.load(home_held))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO kv(key, value) VALUES (?,?)",
            ("clip_hold:clip-1", json.dumps({"reason": "owner review", "ts": kit.now_utc().isoformat(), "by": "hold-new"})),
        )
        conn.commit()
    finally:
        conn.close()
    r_held = kit.run_hook(
        home_held,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=ev_held,
    )
    assert r_held["ok"] is False
    assert r_held["code"] == "post_refused"
    assert kit.read_jsonl(ev_held) == []

    # 4. Missing ad label: paid clip whose stored exact caption lacks any disclosure tag (#Ad/#Advertisement/#Sponsored)
    home_dl, ev_dl = _setup_postable_home(tmp_path, name="missing_adlabel")
    conn_dl = db.connect(config.load(home_dl))
    try:
        conn_dl.execute(
            "INSERT OR REPLACE INTO kv(key, value) VALUES (?,?)",
            ("exact_caption:clip-1", json.dumps({"caption": "Paid promo with zero disclosure tag", "title": "Clean title"})),
        )
        conn_dl.commit()
    finally:
        conn_dl.close()
    r_dl = kit.run_hook(
        home_dl,
        ["post-now", "--clip", "clip-1", "--account", "ig1"],
        fake_upload=True,
        upload_events=ev_dl,
    )
    assert r_dl["ok"] is False
    assert r_dl["code"] == "post_refused"
    assert kit.read_jsonl(ev_dl) == []


def test_ah5_post_now_bad_args_unknown_ids_empty_home_loop_lock_and_db_lock(tmp_path: Path):
    home, events = _setup_postable_home(tmp_path)

    for bad in (["post-now"], ["post-now", "--clip", "clip-1"], ["post-now", "--account", "ig1"]):
        r = kit.run_hook(home, bad)
        assert r["ok"] is False
        assert r["code"] == "bad_args"

    r_no_acct = kit.run_hook(home, ["post-now", "--clip", "clip-1", "--account", "missing-acct"])
    assert r_no_acct["ok"] is False
    assert r_no_acct["code"] == "no_such_account"

    r_no_clip = kit.run_hook(home, ["post-now", "--clip", "missing-clip", "--account", "ig1"])
    assert r_no_clip["ok"] is False
    assert r_no_clip["code"] == "no_such_clip"

    empty_home = tmp_path / "empty-post-home"
    r_emp = kit.run_hook(empty_home, ["post-now", "--clip", "c1", "--account", "a1"])
    assert r_emp["ok"] is False
    assert r_emp["code"] in ("no_such_account", "no_such_clip")

    with kit.hold_db_write_lock(home / "state.db"):
        r_lock = kit.run_hook(
            home,
            ["post-now", "--clip", "clip-1", "--account", "ig1"],
            fake_upload=True,
            upload_events=events,
        )
        assert r_lock["ok"] is False
        assert r_lock["code"] == "db_locked"
    assert kit.read_jsonl(events) == []

    # Works while loop.lock is held.
    with abkit.hold_loop_lock(home / "loop.lock"):
        r_live = kit.run_hook(
            home,
            ["post-now", "--clip", "clip-1", "--account", "ig1"],
            fake_upload=True,
            upload_events=events,
        )
        assert r_live["ok"] is True
        assert len(kit.read_jsonl(events)) == 1
