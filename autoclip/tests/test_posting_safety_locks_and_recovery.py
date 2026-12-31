"""Posting safety rule PS7 (Dead workers and durable publish intent).

Written strictly from docs/INVARIANTS.md ("Posting safety", PS7) and public contracts
(`post.browser.file_lock`, `loop.post_stage`, `loop.recover_orphaned_posting_clips`).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import config, db, loop, post
from autoclip.post import browser, instagram, tiktok, youtube
from autoclip.types import ClipRecord
from conftest import install_accepting_campaign_status, iso, make_campaign
from loopclock import FakeClock
from loopkit import neutralize_stages

UTC = timezone.utc
START = datetime(2026, 12, 24, 15, 0, tzinfo=UTC)
CH_YT1 = "UC" + "e" * 22
REAL_POPEN = subprocess.Popen
_ENV_N = 0


def _accounts() -> list[dict[str, Any]]:
    created = iso(START - timedelta(days=15))
    return [
        {
            "id": "ig1",
            "platform": "instagram",
            "niche": "podcasts",
            "handle": "@ig_one",
            "profile_dir": "profiles/ig1",
            "active": True,
            "posting": True,
            "created_at": created,
        },
        {
            "id": "yt1",
            "platform": "youtube",
            "niche": "podcasts",
            "handle": "@yt_one",
            "channel_id": CH_YT1,
            "profile_dir": "profiles/yt1",
            "active": True,
            "posting": True,
            "created_at": created,
        },
        {
            "id": "tt1",
            "platform": "tiktok",
            "niche": "podcasts",
            "handle": "@tt_one",
            "profile_dir": "profiles/tt1",
            "active": True,
            "posting": True,
            "created_at": created,
        },
    ]


def _build_env(make_env, monkeypatch, *, start: datetime = START):
    global _ENV_N
    _ENV_N += 1
    clock = FakeClock(start)
    clock.install(monkeypatch)
    monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)
    e = make_env(accounts=[], home_name=f"ps7-{_ENV_N}")
    raw = _accounts()
    for a in raw:
        d = e.home / a["profile_dir"] / "Default"
        d.mkdir(parents=True, exist_ok=True)
        (d / "Preferences").write_text("{}", encoding="utf-8")
    (e.home / "accounts.yaml").write_text(yaml.safe_dump({"accounts": raw}, sort_keys=False), encoding="utf-8")
    e.cfg = config.load(e.home)
    e.conn.close()
    e.conn = db.connect(e.cfg)

    camp = make_campaign(
        id="cr-ps7",
        title="Recovery Campaign",
        platforms=["instagram", "youtube", "tiktok"],
        cpm_by_platform={"instagram": 3.0, "youtube": 3.0, "tiktok": 3.0},
        ends_at="2030-06-30T00:00:00+00:00",
        required_tags=[],
        required_mentions=[],
    )
    db.save_campaign(e.conn, camp, status="joined")
    install_accepting_campaign_status(monkeypatch)
    neutralize_stages(monkeypatch)
    return e, clock, {a["id"]: a["platform"] for a in raw}


def _seed_clip(e, cid: str, *, platform: str = "instagram", status: str = "ready") -> Path:
    p = e.home / "clips" / "cr-ps7" / f"{cid}.mp4"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + cid.encode("utf-8") * 40)
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    p.with_suffix(".evidence.json").write_text(
        json.dumps({
            "clip_sha256": digest,
            "layers": [{"type": "card", "start_s": 3.0, "end_s": 7.0, "text": "Info", "adds_info": True}],
        }),
        encoding="utf-8",
    )
    rec = ClipRecord(
        id=cid,
        campaign_id="cr-ps7",
        source_sha256=f"src-{cid}",
        path=str(p),
        duration_s=24.0,
        score=88.0,
        best_platform=platform,
        originality=["card"],
        caption_preset="clean",
        card_style="dark",
        phash=digest[:16],
        caption_text=f"Unique story about {cid} #ad",
        hashtags=["#ad", "#podcast"],
        title=f"Unique story about {cid}",
    )
    db.save_clip(e.conn, rec, status=status)
    return p


def _snapshot_sqlite(src_db: Path, dst_db: Path) -> None:
    """Capture the committed state of a WAL SQLite database atomically into dst_db."""
    src = sqlite3.connect(str(src_db))
    dst = sqlite3.connect(str(dst_db))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


# ---------------------------------------------------------------------------
# PS7: post.browser.file_lock ownership markers & dead/live/legacy/corrupt cases
# ---------------------------------------------------------------------------


def test_ps7_file_lock_records_pid_and_start_and_blocks_live_owner_even_if_ancient(tmp_path):
    lock_path = tmp_path / "profile.lock"
    with browser.file_lock(lock_path, wait_seconds=0.2):
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        assert data.get("pid") == os.getpid(), data
        assert isinstance(data.get("start"), (int, float)) and data["start"] > 0, data

        # Backdate both mtime and marker ts by 10 hours: live owner MUST NOT be stolen!
        old_ts = time.time() - 36000
        data["ts"] = old_ts
        lock_path.write_text(json.dumps(data), encoding="utf-8")
        os.utime(lock_path, (old_ts, old_ts))
        with pytest.raises(browser.LockBusy):
            with browser.file_lock(lock_path, wait_seconds=0.05):
                pass


def test_ps7_file_lock_reclaims_dead_owner_and_reused_pid_generation(tmp_path):
    lock_path = tmp_path / "dead.lock"
    # Dead PID
    lock_path.write_text(json.dumps({"pid": 99999999, "start": 1000.0, "ts": time.time() - 60}), encoding="utf-8")
    with browser.file_lock(lock_path, wait_seconds=0.1):
        assert json.loads(lock_path.read_text(encoding="utf-8"))["pid"] == os.getpid()

    # Live PID (current process) but DIFFERENT start time (reused PID generation!) -> reclaimed!
    lock_path.write_text(json.dumps({"pid": os.getpid(), "start": 1.0, "ts": 1.0}), encoding="utf-8")
    with browser.file_lock(lock_path, wait_seconds=0.1):
        cur = json.loads(lock_path.read_text(encoding="utf-8"))
        assert cur["pid"] == os.getpid()
        assert cur["start"] != 1.0


def test_ps7_file_lock_legacy_marker_reclaimed_only_when_pid_started_after_marker_and_corrupt_refuses(tmp_path):
    # 1. Corrupt / unreadable ownership marker must NEVER authorize takeover!
    corrupt = tmp_path / "corrupt.lock"
    corrupt.write_text("{{{not-valid-json", encoding="utf-8")
    with pytest.raises(browser.LockBusy):
        with browser.file_lock(corrupt, wait_seconds=0.05):
            pass

    # 2. Legacy marker (no start field) whose live child started >1s AFTER marker creation -> reclaimed!
    legacy = tmp_path / "legacy.lock"
    marker_ts = time.time() - 120.0
    proc = REAL_POPEN([sys.executable, "-c", "import time; time.sleep(15)"])
    try:
        legacy.write_text(json.dumps({"pid": proc.pid, "ts": marker_ts}), encoding="utf-8")
        os.utime(legacy, (marker_ts, marker_ts))
        with browser.file_lock(legacy, wait_seconds=0.2):
            assert json.loads(legacy.read_text(encoding="utf-8"))["pid"] == os.getpid()

        # 3. Legacy marker created AFTER live child started (within <=1s or later) -> NOT stolen!
        later_ts = time.time() + 10.0
        legacy.write_text(json.dumps({"pid": proc.pid, "ts": later_ts}), encoding="utf-8")
        os.utime(legacy, (later_ts, later_ts))
        with pytest.raises(browser.LockBusy):
            with browser.file_lock(legacy, wait_seconds=0.05):
                pass
    finally:
        proc.terminate()
        proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# PS7: Durable publish intent committed BEFORE browser click across all 3 platforms
# ---------------------------------------------------------------------------


class _HardCrash(BaseException):
    """Simulates SIGKILL right after durable publish intent commit (before Outcome returns)."""


@pytest.mark.parametrize("platform,aid", [("instagram", "ig1"), ("youtube", "yt1"), ("tiktok", "tt1")])
def test_ps7_durable_unknown_and_posted_at_committed_before_click_survives_hard_kill(
    make_env, monkeypatch, tmp_path, platform, aid
):
    e, clock, plat_map = _build_env(make_env, monkeypatch)
    cid = f"c-durable-{platform}"
    _seed_clip(e, cid, platform=platform)
    seen_on_disk: dict[str, Any] = {}
    snap_db = tmp_path / f"crash-{platform}.db"
    clicks: list[str] = []

    def inspect_and_crash(page, mark_unknown):
        mark_unknown()
        # Open an independent SQLite connection BEFORE the browser click happens!
        c2 = sqlite3.connect(str(e.home / "state.db"))
        try:
            row = c2.execute("SELECT status, posted_at FROM posts WHERE clip_id=?", (cid,)).fetchone()
            seen_on_disk["row"] = row
        finally:
            c2.close()
        # Snapshot committed DB state at exact kill instant so no except/finally writes survive.
        _snapshot_sqlite(e.home / "state.db", snap_db)
        clicks.append(cid)
        raise _HardCrash("SIGKILL simulated at click")

    @contextlib.contextmanager
    def open_profile(profile_dir, **_k):
        acc = Path(profile_dir).name
        yield SimpleNamespace(), SimpleNamespace(
            account=acc, platform=plat_map[acc], url="", goto=lambda *a, **k: None, wait_for_timeout=lambda *_a: None
        )

    monkeypatch.setattr(browser, "open_profile", open_profile)
    monkeypatch.setattr(browser, "browser_locks", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(browser, "ensure_clear", lambda *a, **k: None)
    monkeypatch.setattr(instagram, "upload_reel", lambda ctx, page, *, mark_unknown, **k: inspect_and_crash(page, mark_unknown))
    monkeypatch.setattr(youtube, "upload_short", lambda ctx, page, *, mark_unknown, **k: inspect_and_crash(page, mark_unknown))
    monkeypatch.setattr(tiktok, "upload_video", lambda ctx, page, *, mark_unknown=None, **k: inspect_and_crash(page, mark_unknown))

    with pytest.raises(_HardCrash):
        loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id=aid, clip_id=cid)

    assert seen_on_disk["row"] is not None
    assert seen_on_disk["row"][0] == "unknown", f"PS7 ({platform}): status not committed as unknown before click"
    assert seen_on_disk["row"][1], f"PS7 ({platform}): posted_at not committed before click"

    # Restore exact crash snapshot, restart, run orphan recovery & post_stage -> ZERO second clicks!
    e.conn.close()
    for suf in ("-wal", "-shm"):
        p = Path(str(e.home / "state.db") + suf)
        if p.exists():
            p.unlink()
    shutil.copyfile(snap_db, e.home / "state.db")
    e.conn = db.connect(e.cfg)

    loop.recover_orphaned_posting_clips(e.conn, e.cfg, now=clock.now() + timedelta(hours=2), min_age_minutes=0)
    post_row = e.conn.execute("SELECT status, posted_at FROM posts WHERE clip_id=?", (cid,)).fetchone()
    assert post_row[0] == "unknown" and post_row[1]

    loop.post_stage(e.conn, e.cfg, now=clock.now() + timedelta(hours=2), account_id=aid, clip_id=cid)
    assert len(clicks) == 1, f"PS7 ({platform}): post was retried after hard crash!"


# ---------------------------------------------------------------------------
# PS7: Orphan recovery vs stamped legacy pending, unstamped pending, and live claim lock
# ---------------------------------------------------------------------------


def test_ps7_orphan_recovery_keeps_stamped_pending_as_unknown_and_recovers_unstamped_pending(make_env, monkeypatch):
    e, clock, _ = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-stamped", platform="instagram", status="posting")
    _seed_clip(e, "c-unstamped", platform="instagram", status="posting")
    _seed_clip(e, "c-blank-ts", platform="instagram", status="posting")

    old_ts = iso(clock.now() - timedelta(hours=2))
    e.conn.execute("UPDATE clips SET created_at=?", (old_ts,))
    # Stamped legacy pending -> MUST become unknown for recheck, NEVER ready!
    e.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) VALUES(?,?,?,?,?,?)",
        ("c-stamped", "ig1", "instagram", "c-stamped:ig1", "pending", old_ts),
    )
    # Unstamped pre-click pending -> recovered to ready!
    e.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) VALUES(?,?,?,?,?,?)",
        ("c-unstamped", "ig1", "instagram", "c-unstamped:ig1", "pending", None),
    )
    # Blank click timestamp counts as no click -> recovered to ready!
    e.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) VALUES(?,?,?,?,?,?)",
        ("c-blank-ts", "ig1", "instagram", "c-blank-ts:ig1", "pending", "   "),
    )
    e.conn.commit()

    loop.recover_orphaned_posting_clips(e.conn, e.cfg, now=clock.now(), min_age_minutes=30)

    stamped_post = e.conn.execute("SELECT status FROM posts WHERE clip_id='c-stamped'").fetchone()[0]
    assert stamped_post == "unknown", f"PS7: stamped pending became {stamped_post!r} instead of unknown"
    assert e.conn.execute("SELECT status FROM clips WHERE id='c-stamped'").fetchone()[0] != "ready"
    assert e.conn.execute("SELECT status FROM clips WHERE id='c-unstamped'").fetchone()[0] == "ready"
    assert e.conn.execute("SELECT status FROM clips WHERE id='c-blank-ts'").fetchone()[0] == "ready"


def test_ps7_orphan_recovery_never_touches_live_upload_holding_claim_lock(make_env, monkeypatch):
    e, clock, plat_map = _build_env(make_env, monkeypatch)
    cid = "c-live-lock"
    _seed_clip(e, cid, platform="instagram", status="ready")
    in_upload = threading.Event()
    release_upload = threading.Event()
    clicks: list[str] = []

    def slow_upload(ctx, page, *, mark_unknown, **k):
        in_upload.set()
        release_upload.wait(timeout=5.0)
        mark_unknown()
        clicks.append(cid)
        return browser.Outcome(post_id="LIVE123", post_url="https://www.instagram.com/reel/LIVE123/", notes=[])

    @contextlib.contextmanager
    def open_profile(profile_dir, **_k):
        acc = Path(profile_dir).name
        yield SimpleNamespace(), SimpleNamespace(
            account=acc, platform=plat_map[acc], url="", goto=lambda *a, **k: None, wait_for_timeout=lambda *_a: None
        )

    monkeypatch.setattr(browser, "open_profile", open_profile)
    monkeypatch.setattr(browser, "browser_locks", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(browser, "ensure_clear", lambda *a, **k: None)
    monkeypatch.setattr(instagram, "upload_reel", slow_upload)
    monkeypatch.setattr(post, "public_check", lambda *a, **k: True)
    monkeypatch.setattr(post, "public_check_detail", lambda *a, **k: (True, "ok"))

    def run_upload():
        c = db.connect(e.cfg)
        try:
            loop.post_stage(c, config.load(e.home), now=clock.now(), account_id="ig1", clip_id=cid)
        finally:
            c.close()

    t = threading.Thread(target=run_upload)
    t.start()
    assert in_upload.wait(timeout=5.0), "upload did not start"

    # While live upload holds the per-clip claim lock, even min_age_minutes=0 recovery must NOT reset it!
    loop.recover_orphaned_posting_clips(e.conn, e.cfg, now=clock.now() + timedelta(hours=5), min_age_minutes=0)
    assert e.conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0] == "posting"

    release_upload.set()
    t.join(timeout=5.0)
    assert clicks == [cid]
    assert e.conn.execute("SELECT status FROM posts WHERE clip_id=?", (cid,)).fetchone()[0] == "published"


@seed(2026122807)
@settings(max_examples=12, deadline=None, database=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    stamped=st.booleans(),
    held=st.booleans(),
    file_present=st.booleans(),
)
def test_ps7_crash_and_recovery_model(make_env, monkeypatch, stamped, held, file_present):
    with monkeypatch.context() as mp:
        e, clock, _ = _build_env(make_env, mp)
        try:
            cid = f"c-m-{int(stamped)}{int(held)}{int(file_present)}"
            clip_path = _seed_clip(e, cid, platform="instagram", status="posting")
            old_ts = iso(clock.now() - timedelta(hours=3))
            e.conn.execute("UPDATE clips SET created_at=? WHERE id=?", (old_ts, cid))
            e.conn.execute(
                "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
                "VALUES(?,?,?,?,?,?)",
                (cid, "ig1", "instagram", f"{cid}:ig1", "pending", old_ts if stamped else None),
            )
            if held:
                db.kv_set(e.conn, f"clip_hold:{cid}", json.dumps({"ts": old_ts, "reason": "held"}))
            e.conn.commit()
            if not file_present:
                clip_path.unlink()

            loop.recover_orphaned_posting_clips(e.conn, e.cfg, now=clock.now(), min_age_minutes=30)
            p_status = e.conn.execute("SELECT status FROM posts WHERE clip_id=?", (cid,)).fetchone()[0]
            c_status = e.conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0]

            if stamped:
                assert p_status == "unknown", f"stamped pending must become unknown, got {p_status!r}"
                assert c_status != "ready"
            else:
                if held:
                    assert c_status == "excluded", f"held unstamped orphan must become excluded, got {c_status!r}"
                elif file_present:
                    assert c_status == "ready"
                else:
                    assert c_status != "ready"
        finally:
            e.conn.close()
