"""Blind specification example tests for App-Bridge invariants AB13-AB20.

Authored solely from autoclip/docs/INVARIANTS.md (AB13 through AB20).
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from ab_editable_kit import (
    FakeDisk,
    GB,
    NOW,
    age_tree,
    make_real_mp4,
    seed_clip_row,
    seed_home,
    seed_job_folder,
    set_age,
    sha256_file,
)
from abkit import run_bridge

pytestmark = pytest.mark.allow_ffmpeg


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    monkeypatch.delenv("PUBLIKCLIP_HOME", raising=False)
    monkeypatch.delenv("AUTOCLIP_DATA", raising=False)
    monkeypatch.delenv("AUTOCLIP_HOME", raising=False)


# ===========================================================================
# AB13: Editable job & source retention and post-grace window
# ===========================================================================

def test_ab13_settings_defaults_keep_editable_true_and_editable_max_gb_20(tmp_path):
    """AB13: settings.clips.keep_editable defaults to True and editable_max_gb defaults to 20.0."""
    from autoclip import config

    home = tmp_path / "defaults_home"
    home.mkdir()
    (home / "accounts.yaml").write_text("settings:\n  llm_engine: claude\naccounts: []\n", encoding="utf-8")
    cfg = config.load(home)
    clips_settings = getattr(cfg, "clips", None) or (cfg.settings.get("clips") if hasattr(cfg, "settings") else None)
    keep_ed = (
        getattr(cfg, "keep_editable", None)
        if hasattr(cfg, "keep_editable")
        else (clips_settings.get("keep_editable") if isinstance(clips_settings, dict) else getattr(clips_settings, "keep_editable", None))
    )
    max_gb = (
        getattr(cfg, "editable_max_gb", None)
        if hasattr(cfg, "editable_max_gb")
        else (clips_settings.get("editable_max_gb") if isinstance(clips_settings, dict) else getattr(clips_settings, "editable_max_gb", None))
    )
    assert keep_ed is True, f"AB13: keep_editable must default to True, got {keep_ed!r}"
    assert float(max_gb) == pytest.approx(20.0), f"AB13: editable_max_gb must default to 20.0, got {max_gb!r}"


def test_ab13_clip_run_keeps_job_folder_when_keep_editable_true_and_legacy_when_false(tmp_path, monkeypatch):
    """AB13: clip.run keeps publikclip job folder when keep_editable=True and removes it when False."""
    from autoclip import clip, db
    from autoclip.types import Source
    from conftest import make_campaign

    for keep_flag in (True, False):
        home = tmp_path / f"clip_run_{keep_flag}"
        pk = tmp_path / f"pk_{keep_flag}"
        cfg = seed_home(home, publikclip_home=pk, keep_editable=keep_flag)
        conn = db.connect(cfg)
        try:
            camp = make_campaign(id=f"cr-{keep_flag}", platforms=["instagram"], ends_at="2027-06-01T00:00:00+00:00")
            db.save_campaign(conn, camp, status="joined")
            src_file = cfg.sources_dir / "source.mp4"
            src_file.parent.mkdir(parents=True, exist_ok=True)
            make_real_mp4(src_file, duration_s=18, pattern="bars_a")
            src = Source(sha256=f"sha-{keep_flag}", campaign_id=camp.id, path=str(src_file))
            db.save_source(conn, src)

            jid = f"job-run-{keep_flag}"
            job_dir = pk / "jobs" / jid
            (job_dir / "clips").mkdir(parents=True, exist_ok=True)
            out_mp4 = job_dir / "clips" / "clip_1.mp4"
            make_real_mp4(out_mp4, duration_s=18, pattern="bars_b")
            seed_job_folder(
                pk,
                jid,
                source_path=src_file,
                clip_index=1,
                render_file=out_mp4,
                edited=False,
                extra_output_fields={
                    "segments": [{"start": 0.0, "end": 18.0}],
                    "duration": 18.0,
                    "score": 8.6,
                    "mode": "spoken",
                },
            )
            monkeypatch.setattr(clip, "_run_pipeline", lambda _cfg, _src, _opt: (job_dir, {"job_id": jid}))
            monkeypatch.setattr(clip, "_compute_phash", lambda _p: "a" * 16, raising=False)
            monkeypatch.setattr(clip, "_probe_duration", lambda _p: 18.0, raising=False)

            ready = clip.run(conn, cfg, src, camp)
            assert len(ready) == 1
            if keep_flag:
                assert job_dir.exists(), "AB13: clip.run must keep job folder when keep_editable=True"
                assert jid in db.bot_job_ids(conn), "AB20: clip.run must record job_id in bot_jobs"
            else:
                assert not job_dir.exists(), "AB13: clip.run must follow legacy deletion when keep_editable=False"
        finally:
            conn.close()


def test_ab13_janitor_post_grace_both_conditions_shared_source_and_orphan_bot_job(tmp_path, monkeypatch):
    """AB13: janitor keeps active editable jobs, enforces BOTH 1h post-grace conditions, protects shared sources,
    and waits job_retention_h for clip-less bot_jobs."""
    from autoclip import db, janitor

    disk = FakeDisk(free_gb=500.0)
    monkeypatch.setattr(shutil, "disk_usage", disk)
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True, editable_max_gb=20.0, job_retention_h=24.0)
    conn = db.connect(cfg)
    try:
        # 1. Ready clip: old mtime (48h), must still be kept along with its source
        src_ready = cfg.sources_dir / "ready_src.mp4"
        src_ready.parent.mkdir(parents=True, exist_ok=True)
        src_ready.write_bytes(b"R" * 4096)
        set_age(src_ready, 72.0, NOW)
        c_ready = cfg.clips_dir / "c_ready.mp4"
        c_ready.parent.mkdir(parents=True, exist_ok=True)
        c_ready.write_bytes(b"C" * 1024)
        j_ready = seed_job_folder(pk, "job-ready", source_path=src_ready, age_hours=72.0, now=NOW)
        seed_clip_row(
            conn, cfg, clip_id="c-ready", campaign_id="cr-13",
            source_path=src_ready, source_sha="sha-ready", clip_path=c_ready,
            job_id="job-ready", clip_index=1, status="ready", created_at=NOW - timedelta(hours=72),
        )

        # 2. Live hand-held clip (hold 2h ago < HOLD_KEEP_H): must be kept
        src_held = cfg.sources_dir / "held_src.mp4"
        src_held.write_bytes(b"H" * 4096)
        set_age(src_held, 72.0, NOW)
        c_held = cfg.clips_dir / "c_held.mp4"
        c_held.write_bytes(b"C" * 1024)
        j_held = seed_job_folder(pk, "job-held", source_path=src_held, age_hours=72.0, now=NOW)
        seed_clip_row(
            conn, cfg, clip_id="c-held", campaign_id="cr-13",
            source_path=src_held, source_sha="sha-held", clip_path=c_held,
            job_id="job-held", clip_index=1, held=True, hold_at=NOW - timedelta(hours=2),
            created_at=NOW - timedelta(hours=72),
        )

        # 3. Spent (posted) failing condition (a): posted 2h ago, but folder mtime only 30m old -> KEPT
        src_g1 = cfg.sources_dir / "g1_src.mp4"
        src_g1.write_bytes(b"1" * 4096)
        set_age(src_g1, 72.0, NOW)
        c_g1 = cfg.clips_dir / "c_g1.mp4"
        c_g1.write_bytes(b"C" * 1024)
        j_g1 = seed_job_folder(pk, "job-grace-mtime", source_path=src_g1, age_hours=0.5, now=NOW)
        seed_clip_row(
            conn, cfg, clip_id="c-g1", campaign_id="cr-13",
            source_path=src_g1, source_sha="sha-g1", clip_path=c_g1,
            job_id="job-grace-mtime", clip_index=1, status="posted", created_at=NOW - timedelta(hours=72),
        )
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("c-g1", "ig_ed", "instagram", "ik-g1", "published", "https://instagram.com/reel/g1", (NOW - timedelta(hours=2)).isoformat()),
        )

        # 4. Spent (posted) failing condition (b): folder mtime 3h old, but posted 30m ago -> KEPT
        src_g2 = cfg.sources_dir / "g2_src.mp4"
        src_g2.write_bytes(b"2" * 4096)
        set_age(src_g2, 72.0, NOW)
        c_g2 = cfg.clips_dir / "c_g2.mp4"
        c_g2.write_bytes(b"C" * 1024)
        j_g2 = seed_job_folder(pk, "job-grace-posted", source_path=src_g2, age_hours=3.0, now=NOW)
        seed_clip_row(
            conn, cfg, clip_id="c-g2", campaign_id="cr-13",
            source_path=src_g2, source_sha="sha-g2", clip_path=c_g2,
            job_id="job-grace-posted", clip_index=1, status="posted", created_at=NOW - timedelta(hours=72),
        )
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("c-g2", "ig_ed", "instagram", "ik-g2", "published", "https://instagram.com/reel/g2", (NOW - timedelta(minutes=30)).isoformat()),
        )

        # 5. Spent (posted) satisfying BOTH (a) and (b), sharing source with a surviving ready job
        src_shared = cfg.sources_dir / "shared_src.mp4"
        src_shared.write_bytes(b"S" * 4096)
        set_age(src_shared, 72.0, NOW)
        c_sh_spent = cfg.clips_dir / "c_sh_spent.mp4"
        c_sh_spent.write_bytes(b"C" * 1024)
        j_sh_spent = seed_job_folder(pk, "job-shared-spent", source_path=src_shared, age_hours=2.0, now=NOW)
        seed_clip_row(
            conn, cfg, clip_id="c-sh-spent", campaign_id="cr-13",
            source_path=src_shared, source_sha="sha-shared", clip_path=c_sh_spent,
            job_id="job-shared-spent", clip_index=1, status="posted", created_at=NOW - timedelta(hours=72),
        )
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("c-sh-spent", "ig_ed", "instagram", "ik-sh", "published", "https://instagram.com/reel/sh", (NOW - timedelta(hours=2)).isoformat()),
        )
        c_sh_live = cfg.clips_dir / "c_sh_live.mp4"
        c_sh_live.write_bytes(b"C" * 1024)
        j_sh_live = seed_job_folder(pk, "job-shared-live", source_path=src_shared, age_hours=72.0, now=NOW)
        seed_clip_row(
            conn, cfg, clip_id="c-sh-live", campaign_id="cr-13",
            source_path=src_shared, source_sha="sha-shared", clip_path=c_sh_live,
            job_id="job-shared-live", clip_index=1, status="ready", created_at=NOW - timedelta(hours=72),
        )

        # 6. Spent (dropped) with unshared source, both conditions satisfied -> job AND source deleted
        src_done = cfg.sources_dir / "done_src.mp4"
        src_done.write_bytes(b"D" * 4096)
        set_age(src_done, 72.0, NOW)
        c_done = cfg.clips_dir / "c_done.mp4"
        c_done.write_bytes(b"C" * 1024)
        j_done = seed_job_folder(pk, "job-done", source_path=src_done, age_hours=2.0, now=NOW)
        seed_clip_row(
            conn, cfg, clip_id="c-done", campaign_id="cr-13",
            source_path=src_done, source_sha="sha-done", clip_path=c_done,
            job_id="job-done", clip_index=1, status="excluded", created_at=NOW - timedelta(hours=72),
        )

        # 7. Clip-less bot_jobs rows: 23h old kept, 25h old deleted
        j_orphan_young = seed_job_folder(pk, "job-orphan-23h", age_hours=23.0, now=NOW)
        db.record_bot_job(conn, "job-orphan-23h")
        j_orphan_old = seed_job_folder(pk, "job-orphan-25h", age_hours=25.0, now=NOW)
        db.record_bot_job(conn, "job-orphan-25h")
        conn.commit()

        janitor.sweep(conn, cfg, now=NOW)

        assert j_ready.exists() and src_ready.exists(), "AB13: ready clip job & source must be kept"
        assert j_held.exists() and src_held.exists(), "AB13: live held clip job & source must be kept"
        assert j_g1.exists() and src_g1.exists(), "AB13: job with newest mtime < 1h must be kept"
        assert j_g2.exists() and src_g2.exists(), "AB13: job with posted_at < 1h must be kept"
        assert not j_sh_spent.exists(), "AB13: spent job past both grace conditions must be deleted"
        assert j_sh_live.exists() and src_shared.exists(), "AB13: shared source must survive while another kept job uses it"
        assert not j_done.exists(), "AB13: spent dropped job past 1h grace must be deleted"
        assert not src_done.exists(), "AB13: unshared source of deleted spent job must be released"
        assert j_orphan_young.exists(), "AB13: clip-less bot_job under job_retention_h (24h) must be kept"
        assert not j_orphan_old.exists(), "AB13: clip-less bot_job past job_retention_h (24h) must be deleted"
    finally:
        conn.close()


# ===========================================================================
# AB14: Editable cap, disk floor, and fail-closed active-job protection
# ===========================================================================

def test_ab14_editable_cap_oldest_first_eviction_and_shared_source_dedup(tmp_path, monkeypatch):
    """AB14: over clips.editable_max_gb (1e9 bytes), evicts non-active bot-owned jobs oldest-first by
    (earliest clip created_at, newest mtime, job_id), counting shared sources once."""
    from autoclip import db, janitor

    disk = FakeDisk(free_gb=500.0)
    monkeypatch.setattr(shutil, "disk_usage", disk)
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    # Cap = 250_000 bytes (0.00025 decimal GB)
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True, editable_max_gb=0.00025)
    conn = db.connect(cfg)
    try:
        # Three jobs, each 100 KB payload + unique 50 KB source for j1, shared 50 KB source for j2 & j3.
        # Total = 3*100KB + 50KB (src1) + 50KB (shared src23) = ~400KB > 250KB.
        # Evicting oldest j1 frees 150KB -> remaining = 2*100KB + 50KB = ~250KB (check tight cap 260KB).
        cfg = seed_home(home, publikclip_home=pk, keep_editable=True, editable_max_gb=0.00027)

        src1 = cfg.sources_dir / "s1.mp4"
        src1.parent.mkdir(parents=True, exist_ok=True)
        src1.write_bytes(b"1" * 50_000)
        set_age(src1, 50.0, NOW)

        src23 = cfg.sources_dir / "s23.mp4"
        src23.write_bytes(b"2" * 50_000)
        set_age(src23, 50.0, NOW)

        j1 = seed_job_folder(pk, "job-oldest", source_path=src1, payload_bytes=100_000, age_hours=40.0, now=NOW)
        j2 = seed_job_folder(pk, "job-mid", source_path=src23, payload_bytes=100_000, age_hours=20.0, now=NOW)
        j3 = seed_job_folder(pk, "job-newest", source_path=src23, payload_bytes=100_000, age_hours=5.0, now=NOW)

        for idx, (jid, sp, sha, age_h) in enumerate([
            ("job-oldest", src1, "sha-1", 40.0),
            ("job-mid", src23, "sha-23", 20.0),
            ("job-newest", src23, "sha-23", 5.0),
        ], start=1):
            cp = cfg.clips_dir / f"c{idx}.mp4"
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_bytes(b"C" * 1024)
            seed_clip_row(
                conn, cfg, clip_id=f"c-{idx}", campaign_id="cr-14",
                source_path=sp, source_sha=sha, clip_path=cp,
                job_id=jid, clip_index=1, status="ready", created_at=NOW - timedelta(hours=age_h),
            )

        janitor.sweep(conn, cfg, now=NOW)

        assert not j1.exists(), "AB14: oldest editable job must be evicted first when over cap"
        assert not src1.exists(), "AB14: unshared source of evicted job must be deleted"
        assert j2.exists() and j3.exists(), "AB14: newer jobs fitting under cap (with deduplicated shared source) must survive"
        assert src23.exists(), "AB14: shared source must survive while surviving jobs reference it"
    finally:
        conn.close()


def test_ab14_active_job_protection_markers_cmdlines_and_unknown_fail_closed(tmp_path, monkeypatch):
    """AB14: fresh markers (<6h), matching cmdlines, and unknown process list with recent mtime (<60m)
    protect jobs even over cap and below disk floor; stale markers (>6h) and old unknown (>60m) do not."""
    from autoclip import db, janitor

    # Below disk floor (free 1 GB < min_free_gb 50 GB) AND tiny cap so every non-active job must be evicted
    disk = FakeDisk(free_gb=1.0)
    monkeypatch.setattr(shutil, "disk_usage", disk)

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True, editable_max_gb=0.00001, min_free_gb=50.0)
    conn = db.connect(cfg)
    try:
        # (a1) Fresh marker .editing (2h old < 6h) -> PROTECTED
        src_a1 = cfg.sources_dir / "sa1.mp4"
        src_a1.parent.mkdir(parents=True, exist_ok=True)
        src_a1.write_bytes(b"A" * 20_000)
        j_fresh_marker = seed_job_folder(pk, "job-fresh-marker", source_path=src_a1, payload_bytes=30_000, age_hours=10.0, now=NOW)
        m_fresh = j_fresh_marker / ".editing"
        m_fresh.write_text("1", encoding="utf-8")
        set_age(m_fresh, 2.0, NOW)

        # (a2) Fresh clips/*.cmd marker (1h old < 6h) -> PROTECTED
        src_a2 = cfg.sources_dir / "sa2.mp4"
        src_a2.write_bytes(b"B" * 20_000)
        j_fresh_cmd = seed_job_folder(pk, "job-fresh-cmd", source_path=src_a2, payload_bytes=30_000, age_hours=10.0, now=NOW)
        m_cmd = j_fresh_cmd / "clips" / "render.cmd"
        m_cmd.write_text("echo hi", encoding="utf-8")
        set_age(m_cmd, 1.0, NOW)

        # (a3) Stale marker edit.lock (8h old > 6h) -> EVICTED
        src_a3 = cfg.sources_dir / "sa3.mp4"
        src_a3.write_bytes(b"C" * 20_000)
        j_stale_marker = seed_job_folder(pk, "job-stale-marker", source_path=src_a3, payload_bytes=30_000, age_hours=10.0, now=NOW)
        m_stale = j_stale_marker / "edit.lock"
        m_stale.write_text("old", encoding="utf-8")
        set_age(m_stale, 8.0, NOW)

        # (b) Cmdline match (ffmpeg + job_id) -> PROTECTED
        src_b = cfg.sources_dir / "sb.mp4"
        src_b.write_bytes(b"D" * 20_000)
        j_cmdline = seed_job_folder(pk, "job-cmdline-live", source_path=src_b, payload_bytes=30_000, age_hours=10.0, now=NOW)

        for idx, (jid, sp, sha) in enumerate([
            ("job-fresh-marker", src_a1, "sha-a1"),
            ("job-fresh-cmd", src_a2, "sha-a2"),
            ("job-stale-marker", src_a3, "sha-a3"),
            ("job-cmdline-live", src_b, "sha-b"),
        ], start=1):
            cp = cfg.clips_dir / f"ca{idx}.mp4"
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_bytes(b"X" * 1024)
            seed_clip_row(
                conn, cfg, clip_id=f"ca-{idx}", campaign_id="cr-14a",
                source_path=sp, source_sha=sha, clip_path=cp,
                job_id=jid, clip_index=1, status="ready", created_at=NOW - timedelta(hours=10),
            )

        monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: ["ffmpeg -i input.mp4 job-cmdline-live/out.mp4"])
        janitor.sweep(conn, cfg, now=NOW)

        assert j_fresh_marker.exists() and src_a1.exists(), "AB14(a): fresh .editing marker must protect job & source"
        assert j_fresh_cmd.exists() and src_a2.exists(), "AB14(a): fresh clips/*.cmd marker must protect job & source"
        assert not j_stale_marker.exists(), "AB14(a): stale >6h marker must not pin job forever"
        assert j_cmdline.exists() and src_b.exists(), "AB14(b): active ffmpeg+job_id cmdline must protect job & source"

        # (c) Unknown process list (None): recent (<60m) PROTECTED, old (>60m) EVICTED
        src_c1 = cfg.sources_dir / "sc1.mp4"
        src_c1.write_bytes(b"E" * 20_000)
        j_unk_recent = seed_job_folder(pk, "job-unk-recent", source_path=src_c1, payload_bytes=30_000, age_hours=0.5, now=NOW)

        src_c2 = cfg.sources_dir / "sc2.mp4"
        src_c2.write_bytes(b"F" * 20_000)
        j_unk_old = seed_job_folder(pk, "job-unk-old", source_path=src_c2, payload_bytes=30_000, age_hours=2.0, now=NOW)

        for idx, (jid, sp, sha) in enumerate([
            ("job-unk-recent", src_c1, "sha-c1"),
            ("job-unk-old", src_c2, "sha-c2"),
        ], start=1):
            cp = cfg.clips_dir / f"cc{idx}.mp4"
            cp.write_bytes(b"X" * 1024)
            seed_clip_row(
                conn, cfg, clip_id=f"cc-{idx}", campaign_id="cr-14a",
                source_path=sp, source_sha=sha, clip_path=cp,
                job_id=jid, clip_index=1, status="ready", created_at=NOW - timedelta(hours=10),
            )

        monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: None)
        janitor.sweep(conn, cfg, now=NOW)

        assert j_unk_recent.exists() and src_c1.exists(), "AB14(c): unknown proc list + mtime < 60m must fail-closed (keep)"
        assert not j_unk_old.exists(), "AB14(c): unknown proc list + mtime > 60m may be evicted"
    finally:
        conn.close()


# ===========================================================================
# AB15: clip-job and status editable availability
# ===========================================================================

def test_ab15_clip_job_and_status_editable_availability_matrix(tmp_path):
    """AB15: exact (clip-job code, status editable) across no_job, missing job dir, missing source, ready/held/posted."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    conn = db.connect(cfg)
    try:
        src_ok = cfg.sources_dir / "src_ok.mp4"
        src_ok.parent.mkdir(parents=True, exist_ok=True)
        src_ok.write_bytes(b"SRC" * 100)
        src_missing = cfg.sources_dir / "src_missing.mp4"

        seed_job_folder(pk, "job-ok", source_path=src_ok)
        seed_job_folder(pk, "job-no-src", source_path=src_missing)
        # job-missing dir intentionally not created

        cfg.clips_dir.mkdir(parents=True, exist_ok=True)
        cases = [
            ("c-nojob", None, None, "ready", False),
            ("c-noidx", "job-ok", None, "ready", False),
            ("c-nodir", "job-missing", 1, "ready", False),
            ("c-nosrc", "job-no-src", 1, "ready", False),
            ("c-ready", "job-ok", 1, "ready", False),
            ("c-held", "job-ok", 1, "ready", True),
            ("c-posted", "job-ok", 1, "posted", False),
            ("c-dropped", "job-ok", 1, "excluded", False),
        ]
        for cid, jid, cidx, st, held in cases:
            cp = cfg.clips_dir / f"{cid}.mp4"
            cp.write_bytes(b"MP4")
            seed_clip_row(
                conn, cfg, clip_id=cid, campaign_id="cr-15",
                source_path=src_ok, source_sha="sha-15", clip_path=cp,
                job_id=jid, clip_index=cidx, status=st, held=held,
                record_bot_job=False,
            )
    finally:
        conn.close()

    # Check verb_clip_job codes
    assert appbridge.verb_clip_job(cfg, clip_id="c-nojob")["code"] == "no_job"
    assert appbridge.verb_clip_job(cfg, clip_id="c-noidx")["code"] == "no_job"
    assert appbridge.verb_clip_job(cfg, clip_id="c-nodir")["code"] == "job_gone"
    assert appbridge.verb_clip_job(cfg, clip_id="c-nosrc")["code"] == "job_gone"
    r_ok = appbridge.verb_clip_job(cfg, clip_id="c-ready")
    assert r_ok["ok"] is True and r_ok["job_id"] == "job-ok" and r_ok["clip_index"] == 1

    # Check status desk.stored_clips editable flags
    st_res = appbridge.verb_status(cfg, procs=lambda: [], now=NOW)
    assert st_res["ok"] is True
    by_id = {c["clip_id"]: c for c in st_res["desk"]["stored_clips"]}
    assert by_id["c-nojob"]["editable"] is False
    assert by_id["c-noidx"]["editable"] is False
    assert by_id["c-nodir"]["editable"] is False
    assert by_id["c-nosrc"]["editable"] is False
    assert by_id["c-ready"]["editable"] is True
    assert by_id["c-held"]["editable"] is True
    assert "c-posted" not in by_id or by_id["c-posted"]["editable"] is False
    assert by_id["c-dropped"]["editable"] is False

    # Verify CLI subprocess matches AB15 for clip-job
    _, cli_gone = run_bridge(home, "clip-job", "--id", "c-nosrc")
    assert cli_gone["ok"] is False and cli_gone["code"] == "job_gone"


# ===========================================================================
# AB16: clip-set --action use_edit containment & preconditions
# ===========================================================================

@pytest.mark.parametrize("check_symlink", [False, True], ids=["caller-and-outside", "symlink"])
def test_ab16_use_edit_rejects_caller_path_and_outside_or_symlink_escape(tmp_path, check_symlink):
    """AB16: use_edit never accepts a caller path and rejects render.json paths resolving outside job dir."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

    outside_mp4 = tmp_path / "outside.mp4"
    make_real_mp4(outside_mp4, duration_s=18, pattern="bars_b")
    src = cfg.sources_dir / "src.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    make_real_mp4(src, duration_s=18, pattern="bars_a")

    if check_symlink:
        j_sym = seed_job_folder(pk, "job-sym", source_path=src, edited=True)
        sym_mp4 = j_sym / "clips" / "escape.mp4"
        try:
            sym_mp4.symlink_to(outside_mp4)
        except NotImplementedError as exc:
            pytest.skip(f"File symlinks unavailable: {exc}")
        except OSError as exc:
            unsupported = {errno.EACCES, errno.EPERM, errno.ENOSYS, errno.ENOTSUP}
            if exc.errno in unsupported or getattr(exc, "winerror", None) == 1314:
                pytest.skip(f"Cannot create file symlink: {exc}")
            raise
        seed_job_folder(pk, "job-sym", source_path=src, render_file=sym_mp4, edited=True)
        clip_jobs = [("c-sym", "job-sym")]
    else:
        seed_job_folder(pk, "job-rel", source_path=src, render_path_override="../../../outside.mp4", edited=True)
        seed_job_folder(pk, "job-abs", source_path=src, render_path_override=str(outside_mp4), edited=True)
        clip_jobs = [("c-rel", "job-rel"), ("c-abs", "job-abs")]

    conn = db.connect(cfg)
    try:
        cfg.clips_dir.mkdir(parents=True, exist_ok=True)
        for cid, jid in clip_jobs:
            cp = cfg.clips_dir / f"{cid}.mp4"
            make_real_mp4(cp, duration_s=16, pattern="bars_a")
            seed_clip_row(
                conn, cfg, clip_id=cid, campaign_id="cr-16",
                source_path=src, source_sha="sha-16", clip_path=cp,
                job_id=jid, clip_index=1, status="ready",
            )
    finally:
        conn.close()

    for cid, _ in clip_jobs:
        res = appbridge.verb_clip_set(cfg, clip_id=cid, action="use_edit")
        assert res["ok"] is False and res.get("code") == "invalid_edit_path", (
            f"AB16 violation for {cid}: expected invalid_edit_path, got {res!r}"
        )

    if not check_symlink:
        # A caller-supplied --path must be refused by the CLI.
        _, cli_res = run_bridge(home, "clip-set", "--id", "c-rel", "--action", "use_edit", "--path", str(outside_mp4))
        assert cli_res["ok"] is False


def test_ab16_use_edit_all_precondition_error_codes(tmp_path):
    """AB16: verifies no_job, not_editable, post_in_progress, not_edited, edit_file_missing, decode_failed."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    src = cfg.sources_dir / "src.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    make_real_mp4(src, duration_s=18, pattern="bars_a")
    cfg.clips_dir.mkdir(parents=True, exist_ok=True)

    # Good edited job for testing status/post preconditions
    j_ok = pk / "jobs" / "job-ok"
    ok_mp4 = j_ok / "clips" / "clip_1.mp4"
    make_real_mp4(ok_mp4, duration_s=20, pattern="bars_b")
    seed_job_folder(pk, "job-ok", source_path=src, render_file=ok_mp4, edited=True)

    # Not-edited job
    j_ne = pk / "jobs" / "job-not-edited"
    ne_mp4 = j_ne / "clips" / "clip_1.mp4"
    make_real_mp4(ne_mp4, duration_s=20, pattern="bars_b")
    seed_job_folder(pk, "job-not-edited", source_path=src, render_file=ne_mp4, edited=False)

    # Missing file job
    seed_job_folder(pk, "job-missing-file", source_path=src, render_path_override="clips/does_not_exist.mp4", edited=True)

    # Empty 0-byte file job
    j_empty = pk / "jobs" / "job-empty"
    empty_mp4 = j_empty / "clips" / "clip_1.mp4"
    empty_mp4.parent.mkdir(parents=True, exist_ok=True)
    empty_mp4.write_bytes(b"")
    seed_job_folder(pk, "job-empty", source_path=src, render_file=empty_mp4, edited=True)

    # Corrupt non-decodable file job
    j_bad = pk / "jobs" / "job-corrupt"
    bad_mp4 = j_bad / "clips" / "clip_1.mp4"
    bad_mp4.parent.mkdir(parents=True, exist_ok=True)
    bad_mp4.write_bytes(b"NOT_A_VALID_MP4_STREAM" * 50)
    seed_job_folder(pk, "job-corrupt", source_path=src, render_file=bad_mp4, edited=True)

    conn = db.connect(cfg)
    try:
        def _add(cid, jid, cidx=1, status="ready", held=False, post_status=None):
            cp = cfg.clips_dir / f"{cid}.mp4"
            make_real_mp4(cp, duration_s=16, pattern="bars_a")
            seed_clip_row(
                conn, cfg, clip_id=cid, campaign_id="cr-16p",
                source_path=src, source_sha="sha-16p", clip_path=cp,
                job_id=jid, clip_index=cidx, status=status, held=held,
            )
            if post_status is not None:
                conn.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES (?,?,?,?,?)",
                    (cid, "ig_ed", "instagram", f"ik-{cid}", post_status),
                )
                conn.commit()

        _add("c-nojob", None, None)
        _add("c-posted", "job-ok", status="posted")
        _add("c-dropped", "job-ok", status="excluded", held=False)
        _add("c-failed", "job-ok", status="failed")
        for ps in ("pending", "unknown", "published", "posting"):
            _add(f"c-post-{ps}", "job-ok", status="ready", post_status=ps)
        _add("c-not-edited", "job-not-edited")
        _add("c-missing", "job-missing-file")
        _add("c-empty", "job-empty")
        _add("c-corrupt", "job-corrupt")
    finally:
        conn.close()

    expected = [
        ("c-nojob", "no_job"),
        ("c-posted", "not_editable"),
        ("c-dropped", "not_editable"),
        ("c-failed", "not_editable"),
        ("c-post-pending", "post_in_progress"),
        ("c-post-unknown", "post_in_progress"),
        ("c-post-published", "post_in_progress"),
        ("c-post-posting", "post_in_progress"),
        ("c-not-edited", "not_edited"),
        ("c-missing", "edit_file_missing"),
        ("c-empty", "edit_file_missing"),
        ("c-corrupt", "decode_failed"),
    ]
    for cid, want_code in expected:
        res = appbridge.verb_clip_set(cfg, clip_id=cid, action="use_edit")
        assert res["ok"] is False and res.get("code") == want_code, (
            f"AB16 precondition {cid}: expected {want_code!r}, got {res!r}"
        )


# ===========================================================================
# AB17: use_edit checks, refreshed metadata, evidence, cover removal, immutability
# ===========================================================================

def test_ab17_use_edit_success_refreshes_metadata_evidence_and_preserves_immutable_fields(tmp_path):
    """AB17: successful use_edit refreshes duration_s/phash/caption_preset/evidence.json, deletes stale cover,
    and preserves exact_caption, caption_text, hashtags, title, campaign_id, hand hold, status, and post_next."""
    from autoclip import appbridge, db, exactcaption

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    src = cfg.sources_dir / "src.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    make_real_mp4(src, duration_s=18, pattern="bars_a")

    orig_clip = cfg.clips_dir / "c-edit-ok.mp4"
    make_real_mp4(orig_clip, duration_s=16, pattern="bars_a")
    orig_sha = sha256_file(orig_clip)

    edited_mp4 = pk / "jobs" / "job-17" / "clips" / "clip_1.mp4"
    make_real_mp4(edited_mp4, duration_s=24, pattern="bars_b")
    edited_sha = sha256_file(edited_mp4)
    assert edited_sha != orig_sha
    seed_job_folder(
        pk, "job-17", source_path=src, render_file=edited_mp4,
        edited=True, caption_preset="bold_yellow",
    )

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-edit-ok", campaign_id="cr-17",
            source_path=src, source_sha="sha-17", clip_path=orig_clip,
            job_id="job-17", clip_index=1, status="ready",
            duration_s=16.0, phash="1111111111111111",
            caption_text="Original caption", exact_caption="Exact caption locked",
            hashtags=["#one", "#two", "#three"], title="Original Title",
            held=True, hold_at=NOW - timedelta(hours=1),
            write_evidence=True, write_cover=True,
        )
        db.kv_set(conn, "post_next:ig_ed", "c-edit-ok")
        conn.commit()
    finally:
        conn.close()

    cover_path = orig_clip.with_suffix(".cover.jpg")
    ev_path = orig_clip.with_suffix(".evidence.json")
    assert cover_path.exists()

    res = appbridge.verb_clip_set(cfg, clip_id="c-edit-ok", action="use_edit")
    assert res["ok"] is True, f"AB17: valid use_edit failed: {res!r}"
    assert sha256_file(orig_clip) == edited_sha, "AB17: clip file bytes must match edited video"
    assert not cover_path.exists(), "AB17: stale <clip>.cover.jpg must be removed"

    ev = json.loads(ev_path.read_text(encoding="utf-8"))
    assert ev.get("provenance_note") == "keep-this-provenance", "AB17: evidence.json must preserve provenance"

    conn = db.connect(cfg)
    try:
        rec = db.get_clip(conn, "c-edit-ok")
        assert rec is not None
        assert rec.duration_s == pytest.approx(24.0, abs=1.0), f"AB17: duration_s not refreshed: {rec.duration_s}"
        assert rec.phash and rec.phash != "1111111111111111", f"AB17: phash not refreshed: {rec.phash!r}"
        assert rec.caption_text == "Original caption"
        assert exactcaption.get(conn, "c-edit-ok") == ("Exact caption locked", "Original Title")
        assert rec.hashtags == ["#one", "#two", "#three"]
        assert rec.title == "Original Title"
        assert rec.campaign_id == "cr-17"
        assert conn.execute("SELECT status FROM clips WHERE id=?", ("c-edit-ok",)).fetchone()[0] == "excluded"
        assert db.kv_get(conn, "clip_hold:c-edit-ok") is not None
        assert db.kv_get(conn, "post_next:ig_ed") == "c-edit-ok"
    finally:
        conn.close()


def test_ab17_use_edit_rejects_qc_compliance_duplicate_phash_and_duplicate_file(tmp_path, monkeypatch):
    """AB17: qc_failed, compliance_failed, duplicate_phash, and duplicate_file leave clip file and DB untouched."""
    from autoclip import appbridge, clip, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    src = cfg.sources_dir / "src.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    make_real_mp4(src, duration_s=18, pattern="bars_a")

    # 1. qc_failed (captions_burned=False or subtitle_qc_failure)
    c_qc = cfg.clips_dir / "c-qc.mp4"
    make_real_mp4(c_qc, duration_s=16, pattern="bars_a")
    e_qc = pk / "jobs" / "job-qc" / "clips" / "clip_1.mp4"
    make_real_mp4(e_qc, duration_s=20, pattern="bars_b")
    seed_job_folder(pk, "job-qc", source_path=src, render_file=e_qc, edited=True, captions_burned=False)

    # 2. compliance_failed (horizontal 1920x1080 video fails vertical compliance)
    c_comp = cfg.clips_dir / "c-comp.mp4"
    make_real_mp4(c_comp, duration_s=16, pattern="bars_a")
    e_comp = pk / "jobs" / "job-comp" / "clips" / "clip_1.mp4"
    make_real_mp4(e_comp, width=1920, height=1080, duration_s=20, pattern="bars_b")
    seed_job_folder(pk, "job-comp", source_path=src, render_file=e_comp, edited=True)

    # 3. duplicate_file & duplicate_phash: first compute real phash/sha via a posted clip using bars_c
    posted_mp4 = cfg.clips_dir / "c-already-posted.mp4"
    make_real_mp4(posted_mp4, duration_s=20, pattern="bars_c")
    posted_sha = sha256_file(posted_mp4)

    c_dupf = cfg.clips_dir / "c-dupf.mp4"
    make_real_mp4(c_dupf, duration_s=16, pattern="bars_a")
    e_dupf = pk / "jobs" / "job-dupf" / "clips" / "clip_1.mp4"
    e_dupf.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(posted_mp4, e_dupf)
    seed_job_folder(pk, "job-dupf", source_path=src, render_file=e_dupf, edited=True)

    # Different bytes (duration 22s, same smptebars visual frames -> same dHash, different sha256!)
    posted_ph_mp4 = cfg.clips_dir / "c-posted-ph.mp4"
    make_real_mp4(posted_ph_mp4, duration_s=20, pattern="bars_d")
    c_dupp = cfg.clips_dir / "c-dupp.mp4"
    make_real_mp4(c_dupp, duration_s=16, pattern="bars_a")
    e_dupp = pk / "jobs" / "job-dupp" / "clips" / "clip_1.mp4"
    make_real_mp4(e_dupp, duration_s=22, pattern="bars_d")
    assert sha256_file(e_dupp) != sha256_file(posted_ph_mp4)
    seed_job_folder(pk, "job-dupp", source_path=src, render_file=e_dupp, edited=True)

    info_d, err_d = appbridge._probe_and_hash_video(posted_ph_mp4)
    assert err_d is None and info_d and info_d.get("phash")
    real_ph_d = info_d["phash"]
    info_c, err_c = appbridge._probe_and_hash_video(posted_mp4)
    assert err_c is None and info_c and info_c.get("phash")
    real_ph_c = info_c["phash"]

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-qc", campaign_id="cr-17f", source_path=src, source_sha="sha-17f",
            clip_path=c_qc, job_id="job-qc", clip_index=1, duration_s=16.0, phash="2222222222222222",
        )
        seed_clip_row(
            conn, cfg, clip_id="c-comp", campaign_id="cr-17f", source_path=src, source_sha="sha-17f",
            clip_path=c_comp, job_id="job-comp", clip_index=1, duration_s=16.0, phash="3333333333333333",
        )
        # Seed already-posted clip for duplicate_file
        seed_clip_row(
            conn, cfg, clip_id="c-posted-file", campaign_id="cr-17f", source_path=src, source_sha="sha-17f",
            clip_path=posted_mp4, job_id=None, clip_index=None, status="posted",
            duration_s=20.0, phash=real_ph_c or "ffffffffffffffff",
        )
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("c-posted-file", "ig_ed", "instagram", "ik-pf", "published", "https://instagram.com/reel/pf", NOW.isoformat()),
        )
        # Also seed clip_sha256 in evidence / json if checked via clips.json or posts
        row_json = json.loads(conn.execute("SELECT json FROM clips WHERE id=?", ("c-posted-file",)).fetchone()[0])
        row_json["clip_sha256"] = posted_sha
        conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(row_json), "c-posted-file"))

        seed_clip_row(
            conn, cfg, clip_id="c-dupf", campaign_id="cr-17f", source_path=src, source_sha="sha-17f",
            clip_path=c_dupf, job_id="job-dupf", clip_index=1, duration_s=16.0, phash="4444444444444444",
        )
        # Seed already-posted clip for duplicate_phash (distinct file sha, matching phash)
        seed_clip_row(
            conn, cfg, clip_id="c-posted-ph", campaign_id="cr-17f", source_path=src, source_sha="sha-17f",
            clip_path=posted_ph_mp4, job_id=None, clip_index=None, status="posted",
            duration_s=20.0, phash=real_ph_d or "aaaaaaaaaaaaaaaa",
        )
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("c-posted-ph", "ig_ed", "instagram", "ik-pp", "published", "https://instagram.com/reel/pp", NOW.isoformat()),
        )
        seed_clip_row(
            conn, cfg, clip_id="c-dupp", campaign_id="cr-17f", source_path=src, source_sha="sha-17f",
            clip_path=c_dupp, job_id="job-dupp", clip_index=1, duration_s=16.0, phash="5555555555555555",
        )
        conn.commit()
    finally:
        conn.close()

    orig_shas = {
        "c-qc": sha256_file(c_qc),
        "c-comp": sha256_file(c_comp),
        "c-dupf": sha256_file(c_dupf),
        "c-dupp": sha256_file(c_dupp),
    }

    r_qc = appbridge.verb_clip_set(cfg, clip_id="c-qc", action="use_edit")
    assert r_qc["ok"] is False and r_qc.get("code") == "qc_failed", f"AB17 qc_failed: {r_qc!r}"
    assert sha256_file(c_qc) == orig_shas["c-qc"]

    r_comp = appbridge.verb_clip_set(cfg, clip_id="c-comp", action="use_edit")
    assert r_comp["ok"] is False and r_comp.get("code") == "compliance_failed", f"AB17 compliance_failed: {r_comp!r}"
    assert sha256_file(c_comp) == orig_shas["c-comp"]

    # For duplicate_file: accept duplicate_file or duplicate_phash when same bytes also match phash;
    # to test pure duplicate_file without phash match, set c-posted-file's phash far away first!
    conn = db.connect(cfg)
    try:
        rj = json.loads(conn.execute("SELECT json FROM clips WHERE id=?", ("c-posted-file",)).fetchone()[0])
        rj["phash"] = "0000000000000000"
        conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(rj), "c-posted-file"))
        conn.commit()
    finally:
        conn.close()
    r_dupf = appbridge.verb_clip_set(cfg, clip_id="c-dupf", action="use_edit")
    assert r_dupf["ok"] is False and r_dupf.get("code") == "duplicate_file", f"AB17 duplicate_file: {r_dupf!r}"
    assert sha256_file(c_dupf) == orig_shas["c-dupf"]

    r_dupp = appbridge.verb_clip_set(cfg, clip_id="c-dupp", action="use_edit")
    assert r_dupp["ok"] is False and r_dupp.get("code") == "duplicate_phash", f"AB17 duplicate_phash: {r_dupp!r}"
    assert sha256_file(c_dupp) == orig_shas["c-dupp"]


# ===========================================================================
# AB18: Atomic replacement and Windows open-file safety
# ===========================================================================

@pytest.mark.parametrize("exc_kind", ["perm", "win5", "win32", "win33", "ebusy"])
def test_ab18_use_edit_file_in_use_rolls_back_db_cleans_temp_and_keeps_original(tmp_path, monkeypatch, exc_kind):
    """AB18: PermissionError or Windows sharing errors (5/32/33) on os.replace roll back DB, delete temp file,
    preserve original clip bytes, and return code='file_in_use'."""
    from autoclip import appbridge, db

    home = tmp_path / f"home_{exc_kind}"
    pk = tmp_path / f"pk_{exc_kind}"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    src = cfg.sources_dir / "src.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    make_real_mp4(src, duration_s=18, pattern="bars_a")

    orig_clip = cfg.clips_dir / "c-lock.mp4"
    make_real_mp4(orig_clip, duration_s=16, pattern="bars_a")
    orig_sha = sha256_file(orig_clip)

    edited_mp4 = pk / "jobs" / "job-18" / "clips" / "clip_1.mp4"
    make_real_mp4(edited_mp4, duration_s=24, pattern="bars_b")
    seed_job_folder(pk, "job-18", source_path=src, render_file=edited_mp4, edited=True)

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-lock", campaign_id="cr-18",
            source_path=src, source_sha="sha-18", clip_path=orig_clip,
            job_id="job-18", clip_index=1, duration_s=16.0, phash="1234123412341234",
        )
    finally:
        conn.close()

    real_replace = os.replace
    before_names = set(p.name for p in cfg.clips_dir.iterdir())

    def _boom(src_p, dst_p):
        if Path(dst_p).resolve() == orig_clip.resolve():
            if exc_kind == "perm":
                raise PermissionError(errno.EACCES, "file is open")
            if exc_kind == "ebusy":
                raise OSError(errno.EBUSY, "device or resource busy")
            err = OSError(0, "sharing violation")
            err.winerror = {"win5": 5, "win32": 32, "win33": 33}[exc_kind]
            raise err
        return real_replace(src_p, dst_p)

    monkeypatch.setattr(os, "replace", _boom)

    res = appbridge.verb_clip_set(cfg, clip_id="c-lock", action="use_edit")
    assert res["ok"] is False and res.get("code") == "file_in_use" and res.get("error"), f"AB18: {res!r}"
    assert sha256_file(orig_clip) == orig_sha, "AB18: original clip must remain intact on file_in_use"
    assert set(p.name for p in cfg.clips_dir.iterdir()) == before_names, "AB18: sibling temp file must be removed"

    conn = db.connect(cfg)
    try:
        rec = db.get_clip(conn, "c-lock")
        assert rec.duration_s == pytest.approx(16.0), "AB18: DB duration_s must roll back on file_in_use"
        assert rec.phash == "1234123412341234", "AB18: DB phash must roll back on file_in_use"
    finally:
        conn.close()


# ===========================================================================
# AB19: Idempotency of use_edit
# ===========================================================================

@pytest.mark.parametrize("held", [False, True])
def test_ab19_use_edit_repeated_calls_succeed_with_identical_checksum_and_preserved_hold(tmp_path, held):
    """AB19: calling use_edit 3 times in a row succeeds each time without tripping self-duplicate checks."""
    from autoclip import appbridge, db

    home = tmp_path / f"home_h{int(held)}"
    pk = tmp_path / f"pk_h{int(held)}"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    src = cfg.sources_dir / "src.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    make_real_mp4(src, duration_s=18, pattern="bars_a")

    orig_clip = cfg.clips_dir / "c-idem.mp4"
    make_real_mp4(orig_clip, duration_s=16, pattern="bars_a")
    edited_mp4 = pk / "jobs" / "job-19" / "clips" / "clip_1.mp4"
    make_real_mp4(edited_mp4, duration_s=22, pattern="bars_b")
    expected_sha = sha256_file(edited_mp4)
    seed_job_folder(pk, "job-19", source_path=src, render_file=edited_mp4, edited=True)

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-idem", campaign_id="cr-19",
            source_path=src, source_sha="sha-19", clip_path=orig_clip,
            job_id="job-19", clip_index=1, duration_s=16.0, held=held,
        )
    finally:
        conn.close()

    seen_phash = None
    for i in range(3):
        res = appbridge.verb_clip_set(cfg, clip_id="c-idem", action="use_edit")
        assert res["ok"] is True, f"AB19 call {i+1} failed: {res!r}"
        assert sha256_file(orig_clip) == expected_sha
        conn = db.connect(cfg)
        try:
            rec = db.get_clip(conn, "c-idem")
            assert rec.duration_s == pytest.approx(22.0, abs=1.0)
            if seen_phash is None:
                seen_phash = rec.phash
            else:
                assert rec.phash == seen_phash
            st = conn.execute("SELECT status FROM clips WHERE id=?", ("c-idem",)).fetchone()[0]
            assert st == ("excluded" if held else "ready")
            assert (db.kv_get(conn, "clip_hold:c-idem") is not None) is held
        finally:
            conn.close()


# ===========================================================================
# AB20: Bot job ownership, unowned folder absolute safety, default ~/.publikclip
# ===========================================================================

def test_ab20_bot_jobs_recorded_on_pipeline_job_event_even_on_failure(tmp_path, monkeypatch):
    """AB20: clip._run_pipeline records job_id (and Path(ev['dir']).name fallback) on JSONL job event before failure."""
    import subprocess as sp_mod
    from autoclip import clip, db
    from autoclip.types import Source

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    src_file = cfg.sources_dir / "src.mp4"
    src_file.parent.mkdir(parents=True, exist_ok=True)
    src_file.write_bytes(b"video")
    src = Source(sha256="sha-20p", campaign_id="cr-20", path=str(src_file))

    # Case 1: explicit job_id in JSONL `job` event, followed by non-zero exit
    jdir1 = pk / "jobs" / "job-ev-explicit"
    jdir1.mkdir(parents=True)
    # Case 2: missing job_id in JSONL `job` event, fallback to Path(ev['dir']).name, followed by NoSpeech failure
    jdir2 = pk / "jobs" / "job-ev-dirfallback"
    jdir2.mkdir(parents=True)

    for ev_line, expected_jid in [
        (json.dumps({"event": "job", "job_id": "job-ev-explicit", "dir": str(jdir1)}) + "\n", "job-ev-explicit"),
        (json.dumps({"event": "job", "dir": str(jdir2)}) + "\n", "job-ev-dirfallback"),
    ]:
        class _FakeProc:
            def __init__(self, lines):
                self.stdout = iter(lines)
                self.stderr = iter([])
                self.returncode = 1
                self.pid = 99999

            def wait(self, timeout=None):
                return 1

            def poll(self):
                return 1

            def kill(self):
                pass

        opts_p = home / "opts.json"
        opts_p.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(clip, "pipeline_dir", lambda _cfg: home)
        monkeypatch.setattr(clip, "_uv", lambda: "uv")
        monkeypatch.setattr(sp_mod, "Popen", lambda *a, **kw: _FakeProc([ev_line]))
        with pytest.raises(Exception):
            clip._run_pipeline(cfg, src, opts_p)

        conn = db.connect(cfg)
        try:
            assert expected_jid in db.bot_job_ids(conn), (
                f"AB20: failed pipeline run did not record {expected_jid!r} in bot_jobs: {db.bot_job_ids(conn)!r}"
            )
        finally:
            conn.close()


def test_ab20_unowned_folder_never_deleted_never_counted_and_source_never_deleted(tmp_path, monkeypatch):
    """AB20: unowned Studio folder is NEVER deleted, NEVER counted toward editable_max_gb, and its video is NEVER deleted."""
    from autoclip import db, janitor

    # First: test cap counting (unowned 5 MB folder must NOT push 50 KB bot job over 200 KB cap!)
    disk = FakeDisk(free_gb=500.0)
    monkeypatch.setattr(shutil, "disk_usage", disk)
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    # Cap = 200_000 bytes (0.0002 GB)
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True, editable_max_gb=0.0002, min_free_gb=50.0, job_retention_h=1.0)
    conn = db.connect(cfg)
    try:
        # Huge unowned user Studio project (5 MB, 200h old) with user source video inside sources_dir AND outside
        user_vid_out = tmp_path / "user_personal_video.mp4"
        user_vid_out.write_bytes(b"U" * 500_000)
        set_age(user_vid_out, 200.0, NOW)
        u_dir_out = seed_job_folder(pk, "user-studio-proj-1", source_path=user_vid_out, payload_bytes=2_000_000, age_hours=200.0, now=NOW)

        user_vid_in = cfg.sources_dir / "user_in_sources.mp4"
        user_vid_in.parent.mkdir(parents=True, exist_ok=True)
        user_vid_in.write_bytes(b"V" * 500_000)
        set_age(user_vid_in, 200.0, NOW)
        u_dir_in = seed_job_folder(pk, "user-studio-proj-2", source_path=user_vid_in, payload_bytes=2_000_000, age_hours=200.0, now=NOW)

        # Small bot-owned editable job (40 KB + 40 KB source = 80 KB < 200 KB cap)
        bot_src = cfg.sources_dir / "bot_src.mp4"
        bot_src.write_bytes(b"B" * 40_000)
        set_age(bot_src, 200.0, NOW)
        bot_dir = seed_job_folder(pk, "bot-small-job", source_path=bot_src, payload_bytes=40_000, age_hours=200.0, now=NOW)
        bot_clip = cfg.clips_dir / "c-bot.mp4"
        bot_clip.parent.mkdir(parents=True, exist_ok=True)
        bot_clip.write_bytes(b"C" * 1024)
        seed_clip_row(
            conn, cfg, clip_id="c-bot", campaign_id="cr-20",
            source_path=bot_src, source_sha="sha-bot", clip_path=bot_clip,
            job_id="bot-small-job", clip_index=1, status="ready", created_at=NOW - timedelta(hours=200),
        )

        janitor.sweep(conn, cfg, now=NOW)

        assert u_dir_out.exists() and user_vid_out.exists(), "AB20: unowned folder & external video must NEVER be deleted"
        assert u_dir_in.exists() and user_vid_in.exists(), "AB20: unowned folder & its video must NEVER be deleted"
        assert bot_dir.exists() and bot_src.exists(), (
            "AB20: unowned folders were wrongly counted toward editable_max_gb, causing eviction of under-cap bot job"
        )

        # Second: low disk (free 1 GB < 50 GB) + keep_editable=False -> unowned folders STILL untouched
        disk.set(1.0)
        cfg_off = seed_home(home, publikclip_home=pk, keep_editable=False, editable_max_gb=0.00001, min_free_gb=50.0, job_retention_h=1.0)
        janitor.sweep(conn, cfg_off, now=NOW)

        assert u_dir_out.exists() and user_vid_out.exists(), "AB20: unowned folder deleted under low disk / keep_editable=False!"
        assert u_dir_in.exists() and user_vid_in.exists(), "AB20: unowned folder/video deleted under low disk / keep_editable=False!"
    finally:
        conn.close()


def test_ab20_implicit_default_home_publikclip_and_foreign_guard_without_claiming(tmp_path, monkeypatch):
    """AB20: when publikclip_home and PUBLIKCLIP_HOME are unset, janitor resolves ~/.publikclip,
    cleans bot-owned folders, honors foreign autoclip-home.txt, and never claims autoclip-home.txt when no bot jobs exist."""
    from autoclip import db, janitor

    disk = FakeDisk(free_gb=500.0)
    monkeypatch.setattr(shutil, "disk_usage", disk)
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])

    fake_user_home = tmp_path / "user_home"
    default_pk = fake_user_home / ".publikclip"
    (default_pk / "jobs").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_user_home))
    monkeypatch.setenv("HOME", str(fake_user_home))

    # Subcase A: no bot-owned folders and NO autoclip-home.txt -> must NOT create/claim autoclip-home.txt
    home_a = tmp_path / "bot_home_a"
    cfg_a = seed_home(home_a, include_pk_setting=False, keep_editable=True, job_retention_h=1.0)
    user_proj = seed_job_folder(default_pk, "personal-edit", age_hours=100.0, now=NOW)
    conn_a = db.connect(cfg_a)
    try:
        janitor.sweep(conn_a, cfg_a, now=NOW)
    finally:
        conn_a.close()
    assert user_proj.exists(), "AB20: unowned folder in ~/.publikclip/jobs must survive"
    assert not (default_pk / "autoclip-home.txt").exists(), (
        "AB20: implicit ~/.publikclip sweep with no bot-owned folders must NOT claim autoclip-home.txt"
    )

    # Subcase B: foreign autoclip-home.txt present -> honors refusal even when a bot-owned folder exists
    other_home = tmp_path / "some_other_bot_home"
    other_home.mkdir()
    marker = default_pk / "autoclip-home.txt"
    marker.write_text(str(other_home.resolve()) + "\n", encoding="utf-8")
    bot_job = seed_job_folder(default_pk, "bot-owned-foreign", age_hours=100.0, now=NOW)
    conn_a = db.connect(cfg_a)
    try:
        db.record_bot_job(conn_a, "bot-owned-foreign")
        conn_a.commit()
        janitor.sweep(conn_a, cfg_a, now=NOW)
    finally:
        conn_a.close()
    assert bot_job.exists(), "AB20/J5: foreign autoclip-home.txt must refuse deletion in ~/.publikclip/jobs"
    assert marker.read_text(encoding="utf-8").strip() == str(other_home.resolve()), (
        "AB20: foreign autoclip-home.txt must not be overwritten"
    )

    # Subcase C: remove foreign marker -> bot-owned old folder in implicit ~/.publikclip/jobs IS cleaned, user_proj KEPT
    marker.unlink()
    conn_a = db.connect(cfg_a)
    try:
        janitor.sweep(conn_a, cfg_a, now=NOW)
    finally:
        conn_a.close()
    assert not bot_job.exists(), "AB20: implicit ~/.publikclip/jobs must clean expired bot-owned folders"
    assert user_proj.exists(), "AB20: unowned folder in ~/.publikclip/jobs must remain untouched"


def _collect_leaf_values(obj) -> list:
    out = []
    if isinstance(obj, dict):
        for v in obj.values():
            out.extend(_collect_leaf_values(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_collect_leaf_values(v))
    else:
        out.append(obj)
    return out


def test_ab17_use_edit_evidence_created_when_absent_before(tmp_path):
    """AB17: when no <clip>.evidence.json exists before an accepted edit, use_edit writes one describing the NEW file."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    src = cfg.sources_dir / "src.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    make_real_mp4(src, duration_s=18, pattern="bars_a")

    orig_clip = cfg.clips_dir / "c-ev-none.mp4"
    make_real_mp4(orig_clip, duration_s=16, pattern="bars_a")
    orig_sha = sha256_file(orig_clip)
    old_phash = "1111222233334444"

    edited_mp4 = pk / "jobs" / "job-ev-none" / "clips" / "clip_1.mp4"
    make_real_mp4(edited_mp4, duration_s=24, pattern="bars_b")
    edit_sha = sha256_file(edited_mp4)
    assert edit_sha != orig_sha
    seed_job_folder(
        pk, "job-ev-none", source_path=src, render_file=edited_mp4,
        edited=True, caption_preset="karaoke_bold",
    )

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-ev-none", campaign_id="cr-ev-none",
            source_path=src, source_sha="sha-src-ev-none", clip_path=orig_clip,
            job_id="job-ev-none", clip_index=1, duration_s=16.0, phash=old_phash,
            write_evidence=False,
        )
    finally:
        conn.close()

    ev_path = orig_clip.with_suffix(".evidence.json")
    assert not ev_path.exists(), "precondition: no evidence file before use_edit"

    res = appbridge.verb_clip_set(cfg, clip_id="c-ev-none", action="use_edit")
    assert res["ok"] is True, f"AB17: expected ok=True, got {res!r}"

    conn = db.connect(cfg)
    try:
        rec = db.get_clip(conn, "c-ev-none")
        assert rec is not None
        posted_path = Path(rec.path)
    finally:
        conn.close()

    posted_sha = sha256_file(posted_path)
    assert posted_sha == edit_sha
    assert ev_path.is_file(), "AB17: accepted edit must create <clip>.evidence.json"

    ev = json.loads(ev_path.read_text(encoding="utf-8"))
    assert ev["clip_sha256"] == posted_sha
    assert ev["clip_id"] == "c-ev-none"
    assert ev["campaign_id"] == "cr-ev-none"
    assert ev["source_sha256"] == "sha-src-ev-none"
    assert abs(float(ev["duration_s"]) - float(res["duration_s"])) < 0.5
    assert abs(float(ev["duration_s"]) - 24.0) < 1.5
    assert ev["width"] == 1080 and ev["height"] == 1920
    assert ev["phash"] == res["phash"]
    assert isinstance(ev.get("phash_frames"), list) and len(ev["phash_frames"]) >= 1
    assert ev["caption_preset"] == "karaoke_bold"
    assert ev["edited"] is True
    assert isinstance(ev.get("edited_at"), str) and ev["edited_at"]

    raw_ev = json.dumps(ev)
    assert orig_sha not in raw_ev
    assert old_phash not in raw_ev


def test_ab17_use_edit_evidence_replaces_older_file_fields_and_keeps_provenance(tmp_path):
    """AB17: when an older <clip>.evidence.json already exists with older clip_sha256 and file fields,
    an accepted edit rewrites it so clip_sha256 matches the posted file and no old-file metadata remains."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    src = cfg.sources_dir / "src.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    make_real_mp4(src, duration_s=18, pattern="bars_a")

    orig_clip = cfg.clips_dir / "c-ev-old.mp4"
    make_real_mp4(orig_clip, duration_s=16, pattern="bars_a")
    orig_sha = sha256_file(orig_clip)
    old_phash = "1111111111111111"
    old_frames = ["1111111111111111", "2222222222222222", "3333333333333333"]
    old_edited_at = "2025-01-01T00:00:00+00:00"

    edited_mp4 = pk / "jobs" / "job-ev-old" / "clips" / "clip_1.mp4"
    make_real_mp4(edited_mp4, duration_s=24, pattern="bars_b")
    edit_sha = sha256_file(edited_mp4)
    assert edit_sha != orig_sha
    seed_job_folder(
        pk, "job-ev-old", source_path=src, render_file=edited_mp4,
        edited=True, caption_preset="new_preset",
    )

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-ev-old", campaign_id="cr-ev-old",
            source_path=src, source_sha="sha-src-ev-old", clip_path=orig_clip,
            job_id="job-ev-old", clip_index=1, duration_s=16.0, phash=old_phash,
            write_evidence=False,
        )
    finally:
        conn.close()

    ev_path = orig_clip.with_suffix(".evidence.json")
    ev_path.write_text(
        json.dumps({
            "clip_id": "c-ev-old",
            "campaign_id": "cr-ev-old",
            "source_sha256": "sha-src-ev-old",
            "source_path": str(src),
            "source_origin_url": "https://youtu.be/ep-ev-old",
            "provenance_note": "keep-prov-old",
            "clip_sha256": orig_sha,
            "duration_s": 16.0,
            "width": 720,
            "height": 1280,
            "phash": old_phash,
            "phash_frames": old_frames,
            "caption_preset": "old_preset",
            "edited": False,
            "edited_at": old_edited_at,
        }),
        encoding="utf-8",
    )

    res = appbridge.verb_clip_set(cfg, clip_id="c-ev-old", action="use_edit")
    assert res["ok"] is True, f"AB17: expected ok=True, got {res!r}"

    conn = db.connect(cfg)
    try:
        rec = db.get_clip(conn, "c-ev-old")
        assert rec is not None
        posted_path = Path(rec.path)
    finally:
        conn.close()

    posted_sha = sha256_file(posted_path)
    assert posted_sha == edit_sha
    ev = json.loads(ev_path.read_text(encoding="utf-8"))

    assert ev["clip_sha256"] == posted_sha
    assert abs(float(ev["duration_s"]) - 24.0) < 1.5
    assert ev["width"] == 1080 and ev["height"] == 1920
    assert ev["phash"] == res["phash"]
    assert ev["phash_frames"] != old_frames
    assert ev["caption_preset"] == "new_preset"
    assert ev["edited"] is True
    assert ev["edited_at"] != old_edited_at

    # Provenance preserved
    assert ev["source_origin_url"] == "https://youtu.be/ep-ev-old"
    assert ev["source_path"] == str(src)
    assert ev["provenance_note"] == "keep-prov-old"

    # Nothing in the evidence still belongs to the old file
    leaves = _collect_leaf_values(ev)
    raw_ev = json.dumps(ev)
    for stale in (orig_sha, old_phash, "2222222222222222", "3333333333333333", "old_preset", old_edited_at):
        assert stale not in raw_ev, f"AB17: stale old-file value {stale!r} remained in evidence"
    assert 720 not in leaves and 1280 not in leaves and 16.0 not in leaves


def test_ab17_use_edit_two_edits_in_a_row_updates_evidence_each_time(tmp_path):
    """AB17: two accepted edits in a row each rewrite evidence to match the newly posted file
    with nothing left over from the original or first edit."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    src = cfg.sources_dir / "src.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    make_real_mp4(src, duration_s=18, pattern="bars_a")

    orig_clip = cfg.clips_dir / "c-ev-two.mp4"
    make_real_mp4(orig_clip, duration_s=16, pattern="bars_a")
    orig_sha = sha256_file(orig_clip)
    orig_phash = "1010101010101010"

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-ev-two", campaign_id="cr-ev-two",
            source_path=src, source_sha="sha-src-ev-two", clip_path=orig_clip,
            job_id="job-ev-two", clip_index=1, duration_s=16.0, phash=orig_phash,
            write_evidence=False,
        )
    finally:
        conn.close()

    ev_path = orig_clip.with_suffix(".evidence.json")
    ev_path.write_text(
        json.dumps({
            "clip_id": "c-ev-two",
            "campaign_id": "cr-ev-two",
            "source_sha256": "sha-src-ev-two",
            "provenance_note": "two-edits-prov",
            "clip_sha256": orig_sha,
            "duration_s": 16.0,
            "width": 720,
            "height": 1280,
            "phash": orig_phash,
            "phash_frames": [orig_phash, "2020202020202020", "3030303030303030"],
            "caption_preset": "orig_preset",
            "edited": False,
        }),
        encoding="utf-8",
    )

    # First edit: 22s bars_b, preset_one
    edit1_mp4 = pk / "jobs" / "job-ev-two" / "clips" / "clip_1_v1.mp4"
    make_real_mp4(edit1_mp4, duration_s=22, pattern="bars_b")
    edit1_sha = sha256_file(edit1_mp4)
    seed_job_folder(
        pk, "job-ev-two", source_path=src, render_file=edit1_mp4,
        edited=True, caption_preset="preset_one",
    )
    r1 = appbridge.verb_clip_set(cfg, clip_id="c-ev-two", action="use_edit")
    assert r1["ok"] is True, f"AB17 edit 1 failed: {r1!r}"

    posted_sha_1 = sha256_file(orig_clip)
    assert posted_sha_1 == edit1_sha and posted_sha_1 != orig_sha
    ev1 = json.loads(ev_path.read_text(encoding="utf-8"))
    assert ev1["clip_sha256"] == posted_sha_1
    assert abs(float(ev1["duration_s"]) - 22.0) < 1.5
    assert ev1["phash"] == r1["phash"]
    assert ev1["caption_preset"] == "preset_one"
    assert ev1["edited"] is True
    assert ev1["provenance_note"] == "two-edits-prov"
    raw1 = json.dumps(ev1)
    for stale in (orig_sha, orig_phash, "2020202020202020", "3030303030303030", "orig_preset"):
        assert stale not in raw1

    # Second edit: 28s bars_c, preset_two
    edit2_mp4 = pk / "jobs" / "job-ev-two" / "clips" / "clip_1_v2.mp4"
    make_real_mp4(edit2_mp4, duration_s=28, pattern="bars_c")
    edit2_sha = sha256_file(edit2_mp4)
    assert edit2_sha != edit1_sha and edit2_sha != orig_sha
    seed_job_folder(
        pk, "job-ev-two", source_path=src, render_file=edit2_mp4,
        edited=True, caption_preset="preset_two",
    )
    r2 = appbridge.verb_clip_set(cfg, clip_id="c-ev-two", action="use_edit")
    assert r2["ok"] is True, f"AB17 edit 2 failed: {r2!r}"

    posted_sha_2 = sha256_file(orig_clip)
    assert posted_sha_2 == edit2_sha
    ev2 = json.loads(ev_path.read_text(encoding="utf-8"))
    assert ev2["clip_sha256"] == posted_sha_2
    assert abs(float(ev2["duration_s"]) - 28.0) < 1.5
    assert ev2["duration_s"] != ev1["duration_s"]
    assert ev2["phash"] == r2["phash"]
    assert ev2["phash"] != ev1["phash"]
    assert ev2["phash_frames"] != ev1["phash_frames"]
    assert ev2["caption_preset"] == "preset_two"
    assert ev2["edited"] is True
    assert ev2["provenance_note"] == "two-edits-prov"

    raw2 = json.dumps(ev2)
    for stale in (orig_sha, posted_sha_1, orig_phash, ev1["phash"], "orig_preset", "preset_one"):
        assert stale not in raw2, f"AB17: stale value {stale!r} remained after 2nd edit"


@pytest.mark.parametrize("had_evidence", [True, False])
def test_ab17_use_edit_refused_edit_leaves_evidence_and_clip_unchanged(tmp_path, monkeypatch, had_evidence):
    """AB17/AB18: refused edits (compliance, qc, duplicate_file, invalid_edit_path, file_in_use) leave
    both the clip file and <clip>.evidence.json (present or absent) untouched."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    src = cfg.sources_dir / "src.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    make_real_mp4(src, duration_s=18, pattern="bars_a")

    orig_clip = cfg.clips_dir / "c-ev-refuse.mp4"
    make_real_mp4(orig_clip, duration_s=16, pattern="bars_a")
    orig_sha = sha256_file(orig_clip)

    posted_mp4 = cfg.clips_dir / "c-already-posted.mp4"
    make_real_mp4(posted_mp4, duration_s=20, pattern="bars_c")
    info_c, err_c = appbridge._probe_and_hash_video(posted_mp4)
    assert err_c is None and info_c and info_c.get("phash")

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-already-posted", campaign_id="cr-ev-ref",
            source_path=src, source_sha="sha-src-ref", clip_path=posted_mp4,
            job_id="job-posted-ref", clip_index=1, status="posted",
            phash=info_c["phash"], write_evidence=False,
        )
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("c-already-posted", "ig_ed", "instagram", "ik-ev-ref", "published", "https://instagram.com/reel/evref", NOW.isoformat()),
        )
        conn.commit()
        seed_clip_row(
            conn, cfg, clip_id="c-ev-refuse", campaign_id="cr-ev-ref",
            source_path=src, source_sha="sha-src-ref", clip_path=orig_clip,
            job_id="job-ev-ref", clip_index=1, duration_s=16.0, phash="1234123412341234",
            write_evidence=False,
        )
    finally:
        conn.close()

    ev_path = orig_clip.with_suffix(".evidence.json")
    orig_ev_bytes = None
    if had_evidence:
        orig_ev_bytes = json.dumps({
            "clip_id": "c-ev-refuse",
            "clip_sha256": orig_sha,
            "duration_s": 16.0,
            "phash": "1234123412341234",
            "caption_preset": "before_refusal",
        }, sort_keys=True).encode("utf-8")
        ev_path.write_bytes(orig_ev_bytes)
    else:
        assert not ev_path.exists()

    def _assert_untouched(case_name: str) -> None:
        assert sha256_file(orig_clip) == orig_sha, f"AB17 ({case_name}): clip bytes changed on refusal"
        if had_evidence:
            assert ev_path.is_file(), f"AB17 ({case_name}): existing evidence removed on refusal"
            assert ev_path.read_bytes() == orig_ev_bytes, f"AB17 ({case_name}): evidence modified on refusal"
        else:
            assert not ev_path.exists(), f"AB17 ({case_name}): evidence created on refusal"

    # 1. compliance_failed (horizontal video)
    bad_comp = pk / "jobs" / "job-ev-ref" / "clips" / "horiz.mp4"
    make_real_mp4(bad_comp, duration_s=20, width=1920, height=1080, pattern="bars_b")
    seed_job_folder(pk, "job-ev-ref", source_path=src, render_file=bad_comp, edited=True)
    r = appbridge.verb_clip_set(cfg, clip_id="c-ev-refuse", action="use_edit")
    assert r["ok"] is False and r["code"] == "compliance_failed", r
    _assert_untouched("compliance_failed")

    # 2. qc_failed (captions_burned=False in render.json)
    good_edit = pk / "jobs" / "job-ev-ref" / "clips" / "good.mp4"
    make_real_mp4(good_edit, duration_s=22, pattern="bars_b")
    seed_job_folder(pk, "job-ev-ref", source_path=src, render_file=good_edit, edited=True, captions_burned=False)
    r = appbridge.verb_clip_set(cfg, clip_id="c-ev-refuse", action="use_edit")
    assert r["ok"] is False and r["code"] == "qc_failed", r
    _assert_untouched("qc_failed")

    # 3. duplicate_phash / duplicate_file (exact copy of already-posted clip)
    dup_edit = pk / "jobs" / "job-ev-ref" / "clips" / "dup.mp4"
    dup_edit.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(posted_mp4, dup_edit)
    seed_job_folder(pk, "job-ev-ref", source_path=src, render_file=dup_edit, edited=True)
    r = appbridge.verb_clip_set(cfg, clip_id="c-ev-refuse", action="use_edit")
    assert r["ok"] is False and r["code"] in ("duplicate_phash", "duplicate_file"), r
    _assert_untouched("duplicate")

    # 4. invalid_edit_path (outside job folder)
    outside = tmp_path / "outside.mp4"
    make_real_mp4(outside, duration_s=22, pattern="bars_b")
    seed_job_folder(pk, "job-ev-ref", source_path=src, render_file=outside, edited=True)
    r = appbridge.verb_clip_set(cfg, clip_id="c-ev-refuse", action="use_edit")
    assert r["ok"] is False and r["code"] == "invalid_edit_path", r
    _assert_untouched("invalid_edit_path")

    # 5. file_in_use
    seed_job_folder(pk, "job-ev-ref", source_path=src, render_file=good_edit, edited=True)
    real_replace = os.replace
    def _locked(s, d):
        if Path(d).resolve() == orig_clip.resolve():
            raise PermissionError(errno.EACCES, "open in player")
        return real_replace(s, d)
    monkeypatch.setattr(os, "replace", _locked)
    r = appbridge.verb_clip_set(cfg, clip_id="c-ev-refuse", action="use_edit")
    assert r["ok"] is False and r["code"] == "file_in_use", r
    _assert_untouched("file_in_use")
