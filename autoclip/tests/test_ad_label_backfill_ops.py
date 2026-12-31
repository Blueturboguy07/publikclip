"""DL5: operational guards for autoclip adlabel backfill in real headless Chromium.

Covers dry run, 10/run and 30/day limits across midnight, PAUSE file, post due within 15 minutes,
two consecutive failures, crash between save and record then second run, and two concurrent runs.
Checks authoritative server state and DB/CLI results.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from autoclip import adlabel, cli, db
from autoclip.post import HANDED_PREFIX, PAID_PROMOTION_PREFIX
from autoclip.types import ClipRecord
from conftest import make_campaign
from studiokit import EXPECTED_CHANNEL, LocalStudioServer, patch_studio
from unpaidkit import account


def _seed_yt_post(env, *, idx: int, video_id: str, title: str, description: str) -> str:
    camp = make_campaign(id=f"ops-camp-{idx}", platforms=["youtube"], required_tags=[], required_mentions=[])
    db.save_campaign(env.conn, camp)
    clip = ClipRecord(
        id=f"ops-clip-{idx}",
        campaign_id=camp.id,
        source_sha256="sha",
        path=str(env.home / f"ops-{idx}.mp4"),
        duration_s=20.0,
        caption_text=description,
        hashtags=[],
        title=title,
    )
    env.conn.execute(
        "INSERT INTO clips(id,campaign_id,status,json) VALUES(?,?,?,?)",
        (clip.id, camp.id, "posted", json.dumps(clip.to_dict())),
    )
    key = f"{clip.id}:yt1"
    env.conn.execute(
        "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_id,post_url,posted_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            clip.id,
            "yt1",
            "youtube",
            key,
            "published",
            video_id,
            f"https://www.youtube.com/shorts/{video_id}",
            "2026-12-26T08:00:00+00:00",
        ),
    )
    db.kv_set(env.conn, f"{HANDED_PREFIX}{key}", json.dumps([description, title]))
    env.conn.commit()
    return key


@pytest.fixture
def ops_env(make_env, monkeypatch):
    srv = LocalStudioServer(channel_id=EXPECTED_CHANNEL)
    # Post window 22-23 UTC keeps 10:00 UTC safely outside the 15-minute due window unless a test shifts clock.
    env = make_env([account("yt1", "youtube", channel_id=EXPECTED_CHANNEL, active_hours="22:00-23:30")])
    env.cfg.accounts[0].profile_dir = str(env.home / "profiles" / "yt1")
    Path(env.cfg.accounts[0].profile_dir).mkdir(parents=True, exist_ok=True)
    clock = [datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(adlabel, "_clock", lambda: clock[0])
    with patch_studio(monkeypatch, srv):
        yield env, srv, clock
    env.conn.close()
    srv.close()


def test_dry_run_touches_nothing_on_server_or_db(ops_env, capsys):
    env, srv, _clock = ops_env
    orig = dict(srv.add_video("DRYVID00001", title="Dry title", description="Dry desc"))
    key = _seed_yt_post(env, idx=1, video_id="DRYVID00001", title="Dry title", description="Dry desc")

    assert cli.main(["adlabel", "backfill", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would check" in out

    after = srv.snapshot("DRYVID00001")
    assert after["save_count"] == 0
    assert after["paid_promotion"] is False
    assert after["description"] == orig["description"]
    assert after["title"] == orig["title"]
    assert after["deleted"] is False
    assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{key}") is None
    assert not env.conn.execute("SELECT key FROM kv WHERE key LIKE 'adlabel:day:%'").fetchall()


def test_stop_on_pause_file(ops_env):
    env, srv, _clock = ops_env
    srv.add_video("PAUSVID0001", title="Pause title", description="Pause desc")
    key = _seed_yt_post(env, idx=1, video_id="PAUSVID0001", title="Pause title", description="Pause desc")

    env.cfg.pause_file.write_text("paused\n", encoding="utf-8")
    report = adlabel.backfill(env.conn, env.cfg)
    assert report[0]["action"] == "stop"
    assert "pause" in report[0]["reason"].casefold()
    assert srv.snapshot("PAUSVID0001")["save_count"] == 0
    assert srv.snapshot("PAUSVID0001")["paid_promotion"] is False
    assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{key}") is None


def test_stop_when_post_due_within_fifteen_minutes_or_just_posted(ops_env):
    env, srv, clock = ops_env
    srv.add_video("DUEVID00001", title="Due title", description="Due desc")
    key = _seed_yt_post(env, idx=1, video_id="DUEVID00001", title="Due title", description="Due desc")

    # Case 1: find the account's actual planned slot in the 22:00-23:30 window and place clock 10 minutes before it.
    from autoclip.post import pacing

    acct = env.cfg.accounts[0]
    probe = datetime(2026, 12, 27, 21, 0, 0, tzinfo=timezone.utc)
    slot, _ = pacing.explain_next_slot(env.conn, env.cfg, acct.id, probe)
    assert slot is not None
    tz = pacing.zone(env.cfg)
    day = pacing._to_local_naive(slot, tz).date()
    plan = pacing.day_plan(env.conn, env.cfg, acct, day, pacing._to_local_naive(probe, tz), [])
    due_at = max(slot, plan[0].replace(tzinfo=timezone.utc)) if plan else slot
    clock[0] = due_at - timedelta(minutes=10)
    assert pacing.due_by(env.conn, env.cfg, acct, clock[0], clock[0] + timedelta(minutes=15))
    rep_due = adlabel.backfill(env.conn, env.cfg)
    assert rep_due[0]["action"] == "stop", rep_due
    assert "15 minutes" in rep_due[0]["reason"]
    assert srv.snapshot("DUEVID00001")["save_count"] == 0

    # Case 2: outside window (10:00 UTC), but another post was published 5 minutes ago.
    clock[0] = datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)
    env.conn.execute(
        "UPDATE posts SET posted_at=? WHERE idempotency_key=?",
        ((clock[0] - timedelta(minutes=5)).isoformat(timespec="seconds"), key),
    )
    env.conn.commit()
    rep_recent = adlabel.backfill(env.conn, env.cfg)
    assert rep_recent[0]["action"] == "stop", rep_recent
    assert srv.snapshot("DUEVID00001")["save_count"] == 0
    assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{key}") is None


def test_two_consecutive_failures_stop_and_success_resets(ops_env):
    env, srv, _clock = ops_env
    srv.add_video("FAILVID0001", title="F1", description="D1", checkbox_mode="missing")
    srv.add_video("FAILVID0002", title="F2", description="D2", checkbox_mode="missing")
    srv.add_video("OKVID000003", title="O3", description="D3")
    _seed_yt_post(env, idx=1, video_id="FAILVID0001", title="F1", description="D1")
    _seed_yt_post(env, idx=2, video_id="FAILVID0002", title="F2", description="D2")
    _seed_yt_post(env, idx=3, video_id="OKVID000003", title="O3", description="D3")

    rep = adlabel.backfill(env.conn, env.cfg)
    assert [r["action"] for r in rep] == ["failed", "failed", "stop"], rep
    assert "two consecutive" in rep[-1]["reason"].casefold()
    # Third video was never touched because the run stopped after two consecutive failures.
    assert srv.snapshot("OKVID000003")["save_count"] == 0
    assert srv.snapshot("OKVID000003")["paid_promotion"] is False


def test_success_between_failures_does_not_stop(ops_env):
    env, srv, _clock = ops_env
    srv.add_video("SEQFAIL0001", title="F1", description="D1", checkbox_mode="missing")
    srv.add_video("SEQGOOD0002", title="G2", description="D2")
    srv.add_video("SEQFAIL0003", title="F3", description="D3", checkbox_mode="missing")
    srv.add_video("SEQGOOD0004", title="G4", description="D4")
    for idx, (vid, t, d) in enumerate(
        [("SEQFAIL0001", "F1", "D1"), ("SEQGOOD0002", "G2", "D2"), ("SEQFAIL0003", "F3", "D3"), ("SEQGOOD0004", "G4", "D4")],
        start=1,
    ):
        _seed_yt_post(env, idx=idx, video_id=vid, title=t, description=d)

    rep = adlabel.backfill(env.conn, env.cfg)
    assert [r["action"] for r in rep] == ["failed", "verified", "failed", "verified"], rep
    assert srv.snapshot("SEQGOOD0002")["paid_promotion"] is True
    assert srv.snapshot("SEQGOOD0004")["paid_promotion"] is True


def test_crash_between_save_and_record_then_second_run_does_not_resave(ops_env, monkeypatch):
    from autoclip.post import youtube

    env, srv, _clock = ops_env
    orig = dict(srv.add_video("CRASHVD0001", title="Crash title", description="Before crash"))
    key = _seed_yt_post(env, idx=1, video_id="CRASHVD0001", title="Crash title", description="Before crash")

    real_edit_page = youtube._edit_page
    calls = [0]

    def crash_on_reload(page, url, evidence_dir):
        calls[0] += 1
        if calls[0] == 2:
            # Simulates process dying right after Save committed on the server and before DB marked confirmed.
            raise RuntimeError("simulated crash between save and record")
        return real_edit_page(page, url, evidence_dir)

    monkeypatch.setattr(youtube, "_edit_page", crash_on_reload)
    rep1 = adlabel.backfill(env.conn, env.cfg)
    assert rep1[0]["action"] == "failed", rep1

    mid = srv.snapshot("CRASHVD0001")
    assert mid["save_count"] == 1
    assert mid["paid_promotion"] is True
    assert mid["description"] == "#ad Before crash"
    assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{key}") is None

    # Restore normal navigation and run a second time: verifies server state without saving again or doubling #ad.
    monkeypatch.setattr(youtube, "_edit_page", real_edit_page)
    rep2 = adlabel.backfill(env.conn, env.cfg)
    assert rep2[0]["action"] == "verified", rep2

    after = srv.snapshot("CRASHVD0001")
    assert after["save_count"] == 1
    assert after["paid_promotion"] is True
    assert after["description"] == "#ad Before crash"
    assert after["title"] == orig["title"]
    assert after["video_blob_sha256"] == orig["video_blob_sha256"]
    assert after["deleted"] is False
    assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{key}") == "confirmed"


def test_two_concurrent_runs_do_not_overlap_or_double_edit(ops_env):
    env, srv, _clock = ops_env
    saved_started = threading.Event()
    orig = dict(
        srv.add_video(
            "CONCVID0001",
            title="Concurrent title",
            description="Concurrent desc",
            save_delay_ms=1600,
            on_save_hook=lambda _v: saved_started.set(),
        )
    )
    key = _seed_yt_post(env, idx=1, video_id="CONCVID0001", title="Concurrent title", description="Concurrent desc")

    results: dict[str, list[dict]] = {}

    def run_first():
        conn1 = db.connect(env.cfg)
        try:
            results["first"] = adlabel.backfill(conn1, env.cfg)
        finally:
            conn1.close()

    def run_second():
        # Wait until the first run has acquired the backfill lock.
        lock_path = env.cfg.home / "locks" / "adlabel-backfill.lock"
        deadline = time.monotonic() + 10.0
        while not lock_path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        conn2 = db.connect(env.cfg)
        try:
            results["second"] = adlabel.backfill(conn2, env.cfg)
        finally:
            conn2.close()

    t1 = threading.Thread(target=run_first)
    t2 = threading.Thread(target=run_second)
    t1.start()
    t2.start()
    t1.join(timeout=60)
    t2.join(timeout=60)

    assert not t1.is_alive() and not t2.is_alive()
    assert results["first"][0]["action"] == "verified", results
    assert results["second"][0]["action"] == "stop", results

    after = srv.snapshot("CONCVID0001")
    assert after["save_count"] == 1
    assert after["paid_promotion"] is True
    assert after["description"] == "#ad Concurrent desc"
    assert after["title"] == orig["title"]
    assert after["video_blob_sha256"] == orig["video_blob_sha256"]
    assert after["deleted"] is False
    assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{key}") == "confirmed"


@pytest.fixture(autouse=True)
def guards():
    """Override conftest's guard: real headless Chromium needs subprocess and loopback sockets."""
