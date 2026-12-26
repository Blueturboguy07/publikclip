"""Quantifier gap tests for AB13-AB16 and AB18-AB20 (written strictly from docs/INVARIANTS.md).

Fills every rule that states "every", "any", or "all" where prior tests checked only a single case:
- AB13: multi-clip jobs (1 spent + 1 ready kept; ALL clips spent via mixed reasons deleted after grace;
  multiple published posts using max(posted_at); source matched by ingest.json media_path).
- AB14: every active marker pattern in BOTH <job_dir> and <job_dir>/clips plus *.cmd only in clips/;
  every active cmdline match form (job path, publikclip + job_id, ffmpeg + job_id);
  every oldest-first eviction tie-breaker (created_at, then folder newest mtime, then job_id).
- AB15 & AB16: missing/corrupt ingest.json -> job_gone + editable:false; ALL 4 blocking post statuses
  (pending, unknown, published, posting) -> post_in_progress; ALL 3 non-editable clip statuses
  (posted, excluded without hold, failed) -> not_editable, leaving file/row/evidence unchanged.
- AB18: EPERM -> file_in_use; non-lock OSError (EIO) -> replace_failed (not file_in_use) with full
  rollback, temp cleanup, and unchanged original clip and evidence.
- AB20: all 3 bot-ownership sources (bot_jobs only, clips.job_id column only, clips.json['job_id']
  with SQL job_id NULL) vs unowned folder.
"""
from __future__ import annotations

import atexit
import errno
import os
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.allow_ffmpeg

from ab_editable_kit import (
    NOW,
    make_real_mp4,
    seed_clip_row,
    seed_home,
    seed_job_folder,
    sha256_file,
)
from conftest import make_campaign


def write_blob(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"0" * size)
    return path


def set_tree_mtime(root: Path, ts: float) -> None:
    for p in sorted(root.rglob("*"), reverse=True):
        os.utime(p, (ts, ts))
    os.utime(root, (ts, ts))


_MP4_CACHE_DIR: Path | None = None
_MP4_CACHE: dict[tuple, Path] = {}


def _cached_mp4(dest: Path, *, duration_s: int = 20, width: int = 360, height: int = 640, pattern: str = "bars_a") -> Path:
    global _MP4_CACHE_DIR
    key = (duration_s, width, height, pattern)
    if key not in _MP4_CACHE:
        if _MP4_CACHE_DIR is None:
            _MP4_CACHE_DIR = Path(tempfile.mkdtemp(prefix="ab_qgap_mp4_"))
            atexit.register(shutil.rmtree, _MP4_CACHE_DIR, True)
        src = _MP4_CACHE_DIR / f"v_{duration_s}_{width}x{height}_{pattern}.mp4"
        make_real_mp4(src, duration_s=duration_s, width=width, height=height, pattern=pattern)
        _MP4_CACHE[key] = src
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_MP4_CACHE[key], dest)
    return dest


def _snapshot_clip(conn, clip_id: str, clip_path: Path) -> tuple:
    row = conn.execute(
        "SELECT id, campaign_id, source_sha256, path, status, score, job_id, clip_index, json "
        "FROM clips WHERE id=?",
        (clip_id,),
    ).fetchone()
    assert row is not None
    ev = clip_path.with_suffix(".evidence.json")
    return (sha256_file(clip_path), tuple(row), ev.read_bytes() if ev.is_file() else None)


# ===========================================================================
# AB13 quantifier gaps: multi-clip jobs, max(posted_at), media_path matching
# ===========================================================================

def test_ab13_multi_clip_job_kept_while_any_clip_unspent_and_swept_when_all_spent_mixed(tmp_path, monkeypatch):
    """AB13: a job with one spent clip and one still-ready clip must be KEPT; a job where EVERY clip
    is spent via a mix of reasons (posted, dropped without hold, failed, expired hold, done campaign)
    is removed once post-grace passes; source matched by ingest.json media_path is protected while kept."""
    from autoclip import db, janitor

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True, editable_max_gb=50.0)
    monkeypatch.setattr(janitor, "free_gb", lambda _p: 500.0)
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])

    # Unrelated filename so source protection MUST work via ingest.json media_path (not just source_sha256)
    src_partial = cfg.sources_dir / "arbitrary_media_name_keep.mp4"
    src_all_spent = cfg.sources_dir / "arbitrary_media_name_spent.mp4"
    write_blob(src_partial, 8_000)
    write_blob(src_all_spent, 8_000)

    j_partial = seed_job_folder(pk, "job-partial", source_path=src_partial, payload_bytes=5_000)
    j_spent = seed_job_folder(pk, "job-all-spent", source_path=src_all_spent, payload_bytes=5_000)

    old_dt = NOW - timedelta(hours=120)
    old_ts = old_dt.timestamp()
    set_tree_mtime(j_partial, old_ts)
    set_tree_mtime(j_spent, old_ts)
    os.utime(src_partial, (old_ts, old_ts))
    os.utime(src_all_spent, (old_ts, old_ts))

    conn = db.connect(cfg)
    try:
        db.record_bot_job(conn, "job-partial")
        db.record_bot_job(conn, "job-all-spent")

        # job-partial: clip 1 posted long ago, clip 2 still ready -> job + media_path source MUST survive
        seed_clip_row(
            conn, cfg, clip_id="c-p1", campaign_id="cr-live",
            source_path=src_partial, source_sha="unrelated-sha-1",
            clip_path=write_blob(cfg.clips_dir / "c-p1.mp4", 1024),
            job_id="job-partial", clip_index=1, status="posted", created_at=old_dt,
        )
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
            "VALUES (?,?,?,?,?,?)",
            ("c-p1", "acct_ig", "instagram", "ik-p1", "published", (NOW - timedelta(hours=10)).isoformat()),
        )
        seed_clip_row(
            conn, cfg, clip_id="c-p2", campaign_id="cr-live",
            source_path=src_partial, source_sha="unrelated-sha-1",
            clip_path=write_blob(cfg.clips_dir / "c-p2.mp4", 1024),
            job_id="job-partial", clip_index=2, status="ready", created_at=old_dt,
        )
        # Give sources table a different spent sha pointing at src_partial so protection MUST come from ingest.json media_path
        conn.execute("DELETE FROM sources WHERE sha256='unrelated-sha-1'")
        conn.execute("UPDATE clips SET source_sha256='' WHERE id IN ('c-p1', 'c-p2')")
        conn.execute(
            "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
            ("spent-src-row-sha", "cr-done", str(src_partial), old_dt.isoformat()),
        )

        # job-all-spent: 5 clips, ALL spent via different reasons
        seed_clip_row(
            conn, cfg, clip_id="c-s1", campaign_id="cr-live",
            source_path=src_all_spent, source_sha="unrelated-sha-2",
            clip_path=write_blob(cfg.clips_dir / "c-s1.mp4", 1024),
            job_id="job-all-spent", clip_index=1, status="posted", created_at=old_dt,
        )
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
            "VALUES (?,?,?,?,?,?)",
            ("c-s1", "acct_ig", "instagram", "ik-s1", "published", (NOW - timedelta(hours=3)).isoformat()),
        )
        seed_clip_row(
            conn, cfg, clip_id="c-s2", campaign_id="cr-live",
            source_path=src_all_spent, source_sha="unrelated-sha-2",
            clip_path=write_blob(cfg.clips_dir / "c-s2.mp4", 1024),
            job_id="job-all-spent", clip_index=2, status="excluded", created_at=old_dt,
        )
        seed_clip_row(
            conn, cfg, clip_id="c-s3", campaign_id="cr-live",
            source_path=src_all_spent, source_sha="unrelated-sha-2",
            clip_path=write_blob(cfg.clips_dir / "c-s3.mp4", 1024),
            job_id="job-all-spent", clip_index=3, status="failed", created_at=old_dt,
        )
        seed_clip_row(
            conn, cfg, clip_id="c-s4", campaign_id="cr-live",
            source_path=src_all_spent, source_sha="unrelated-sha-2",
            clip_path=write_blob(cfg.clips_dir / "c-s4.mp4", 1024),
            job_id="job-all-spent", clip_index=4, status="excluded", created_at=old_dt,
            held=True, hold_at=NOW - timedelta(hours=janitor.HOLD_KEEP_H + 5),
        )
        seed_clip_row(
            conn, cfg, clip_id="c-s5", campaign_id="cr-done",
            source_path=src_all_spent, source_sha="unrelated-sha-2",
            clip_path=write_blob(cfg.clips_dir / "c-s5.mp4", 1024),
            job_id="job-all-spent", clip_index=5, status="ready", created_at=old_dt,
            campaign_status="done",
        )
        conn.commit()

        janitor.sweep(conn, cfg, now=NOW)
    finally:
        conn.close()

    assert j_partial.exists(), "AB13: job with any unspent clip must be kept"
    assert src_partial.exists(), "AB13: source matched by ingest.json media_path must be protected"
    assert not j_spent.exists(), "AB13: job where every clip is spent (mixed reasons) must be swept after grace"


def test_ab13_multi_post_job_waits_for_latest_posted_at(tmp_path, monkeypatch):
    """AB13: when a job has multiple published posts with different posted_at times, post-grace waits
    for at least 1 hour since the LATEST posted_at (max(posted_at)), not the earliest."""
    from autoclip import db, janitor

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True, editable_max_gb=50.0)
    monkeypatch.setattr(janitor, "free_gb", lambda _p: 500.0)
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])

    src = cfg.sources_dir / "src_max_post.mp4"
    write_blob(src, 8_000)
    jdir = seed_job_folder(pk, "job-max-post", source_path=src, payload_bytes=5_000)
    old_ts = (NOW - timedelta(hours=10)).timestamp()
    set_tree_mtime(jdir, old_ts)
    os.utime(src, (old_ts, old_ts))

    conn = db.connect(cfg)
    try:
        db.record_bot_job(conn, "job-max-post")
        seed_clip_row(
            conn, cfg, clip_id="c-mp1", campaign_id="cr-mp",
            source_path=src, source_sha="sha-mp",
            clip_path=write_blob(cfg.clips_dir / "c-mp1.mp4", 1024),
            job_id="job-max-post", clip_index=1, status="posted",
        )
        seed_clip_row(
            conn, cfg, clip_id="c-mp2", campaign_id="cr-mp",
            source_path=src, source_sha="sha-mp",
            clip_path=write_blob(cfg.clips_dir / "c-mp2.mp4", 1024),
            job_id="job-max-post", clip_index=2, status="posted",
        )
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
            "VALUES (?,?,?,?,?,?)",
            ("c-mp1", "acct_ig", "instagram", "ik-mp1", "published", (NOW - timedelta(hours=5)).isoformat()),
        )
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
            "VALUES (?,?,?,?,?,?)",
            ("c-mp2", "acct_yt", "youtube", "ik-mp2", "published", (NOW - timedelta(minutes=20)).isoformat()),
        )
        conn.commit()

        janitor.sweep(conn, cfg, now=NOW)
        assert jdir.exists(), "AB13: max(posted_at) is only 20m ago; job must remain during 1h post-grace"
        assert src.exists(), "AB13: source must remain protected during post-grace"

        janitor.sweep(conn, cfg, now=NOW + timedelta(minutes=50))
        assert not jdir.exists(), "AB13: job must be swept once max(posted_at) is >= 1h old"
    finally:
        conn.close()


# ===========================================================================
# AB14 quantifier gaps: ALL marker patterns/locations, ALL cmdlines, ALL tie-breakers
# ===========================================================================

@pytest.mark.parametrize(
    "rel_marker,expect_kept",
    [
        (".editing", True),
        (".rendering", True),
        ("edit.lock", True),
        ("render.lock", True),
        ("work.tmp", True),
        ("work.lock", True),
        ("work.part", True),
        ("work.rendering", True),
        ("clips/.editing", True),
        ("clips/.rendering", True),
        ("clips/edit.lock", True),
        ("clips/render.lock", True),
        ("clips/work.tmp", True),
        ("clips/work.lock", True),
        ("clips/work.part", True),
        ("clips/work.rendering", True),
        ("clips/render_job.cmd", True),
        ("top_level.cmd", False),  # *.cmd only in <job_dir>/clips per AB14
    ],
)
def test_ab14_every_active_marker_pattern_in_job_dir_and_clips_dir(tmp_path, monkeypatch, rel_marker, expect_kept):
    """AB14: every documented active marker pattern in <job_dir> and <job_dir>/clips protects the job
    and source from over-cap eviction in janitor.sweep, while *.cmd outside clips/ does not."""
    from autoclip import db, janitor

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True, editable_max_gb=0.00001)
    monkeypatch.setattr(janitor, "free_gb", lambda _p: 500.0)
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])

    src = cfg.sources_dir / "src.mp4"
    write_blob(src, 20_000)
    jdir = seed_job_folder(pk, "job-mk", source_path=src, payload_bytes=30_000)
    old_ts = (NOW - timedelta(hours=12)).timestamp()
    set_tree_mtime(jdir, old_ts)

    marker = jdir / rel_marker
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("busy", encoding="utf-8")
    recent_ts = (NOW - timedelta(minutes=10)).timestamp()
    os.utime(marker, (recent_ts, recent_ts))
    # Keep job dir mtime old so only the marker itself triggers active status
    os.utime(jdir, (old_ts, old_ts))
    if (jdir / "clips").is_dir():
        os.utime(jdir / "clips", (old_ts, old_ts))

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-mk", campaign_id="cr-mk",
            source_path=src, source_sha="sha-mk",
            clip_path=write_blob(cfg.clips_dir / "c-mk.mp4", 1024),
            job_id="job-mk", clip_index=1, status="ready",
            created_at=NOW - timedelta(hours=12),
        )
        conn.commit()
        janitor.sweep(conn, cfg, now=NOW)
    finally:
        conn.close()

    assert jdir.exists() is expect_kept, (
        f"AB14: over-cap sweep with marker {rel_marker!r} expected kept={expect_kept}, got exists={jdir.exists()}"
    )


@pytest.mark.parametrize(
    "cmdline_template,expect_kept",
    [
        ("python3 studio.py --dir {jdir}", True),
        ("publikclip render --job {jid}", True),
        ("/usr/local/bin/ffmpeg -i in.mp4 {jid}/clips/c1.mp4", True),
        ("ffmpeg -i unrelated.mp4 out.mp4", False),
        ("vim notes.txt", False),
    ],
)
def test_ab14_every_active_cmdline_match_form(tmp_path, monkeypatch, cmdline_template, expect_kept):
    """AB14: active process matching in janitor.sweep covers full job path, publikclip + job_id,
    and ffmpeg + job_id."""
    from autoclip import db, janitor

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True, editable_max_gb=0.00001)
    monkeypatch.setattr(janitor, "free_gb", lambda _p: 500.0)

    src = cfg.sources_dir / "src.mp4"
    write_blob(src, 20_000)
    jid = "job-cmd-42"
    jdir = seed_job_folder(pk, jid, source_path=src, payload_bytes=30_000)
    old_ts = (NOW - timedelta(hours=12)).timestamp()
    set_tree_mtime(jdir, old_ts)

    cmd = cmdline_template.format(jdir=str(jdir), jid=jid)
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [cmd])

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-cmd", campaign_id="cr-cmd",
            source_path=src, source_sha="sha-cmd",
            clip_path=write_blob(cfg.clips_dir / "c-cmd.mp4", 1024),
            job_id=jid, clip_index=1, status="ready",
            created_at=NOW - timedelta(hours=12),
        )
        conn.commit()
        janitor.sweep(conn, cfg, now=NOW)
    finally:
        conn.close()

    assert jdir.exists() is expect_kept, f"AB14: cmd={cmd!r} expected kept={expect_kept}"


def test_ab14_eviction_all_three_oldest_first_tie_breakers(tmp_path, monkeypatch):
    """AB14: eviction order breaks ties by (1) earliest clip created_at, (2) job folder newest mtime,
    then (3) lexicographical job_id."""
    from autoclip import db, janitor

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True, editable_max_gb=0.0009)
    monkeypatch.setattr(janitor, "free_gb", lambda _p: 500.0)
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])

    t_same = NOW - timedelta(hours=10)
    t_oldest = NOW - timedelta(hours=20)

    specs = [
        ("job-z-oldest-created", t_oldest, 2),
        ("job-y-older-mtime", t_same, 8),
        ("job-a-tie-id-first", t_same, 3),
        ("job-b-tie-id-second", t_same, 3),
    ]

    conn = db.connect(cfg)
    dirs = {}
    try:
        for idx, (jid, created_at, mtime_h) in enumerate(specs, 1):
            src = cfg.sources_dir / f"src_{idx}.mp4"
            write_blob(src, 100_000)
            jdir = seed_job_folder(pk, jid, source_path=src, payload_bytes=300_000)
            ts = (NOW - timedelta(hours=mtime_h)).timestamp()
            set_tree_mtime(jdir, ts)
            db.record_bot_job(conn, jid)
            seed_clip_row(
                conn, cfg, clip_id=f"c-tb-{idx}", campaign_id="cr-tb",
                source_path=src, source_sha=f"sha-tb-{idx}",
                clip_path=write_blob(cfg.clips_dir / f"c-tb-{idx}.mp4", 1024),
                job_id=jid, clip_index=1, status="ready", created_at=created_at,
            )
            dirs[jid] = jdir
        conn.commit()

        janitor.sweep(conn, cfg, now=NOW)
        assert not dirs["job-z-oldest-created"].exists(), "AB14 tie-breaker 1 (created_at) failed"
        assert not dirs["job-y-older-mtime"].exists(), "AB14 tie-breaker 2 (folder newest mtime) failed"
        assert dirs["job-a-tie-id-first"].exists() and dirs["job-b-tie-id-second"].exists()

        cfg2 = seed_home(home, publikclip_home=pk, keep_editable=True, editable_max_gb=0.0005)
        janitor.sweep(conn, cfg2, now=NOW)
        assert not dirs["job-a-tie-id-first"].exists(), "AB14 tie-breaker 3 (job_id) failed"
        assert dirs["job-b-tie-id-second"].exists(), "AB14: newest job by all tie-breakers must survive"
    finally:
        conn.close()


# ===========================================================================
# AB15 & AB16 quantifier gaps: bad ingest.json, ALL 4 blocking post statuses, ALL non-editable clip statuses
# ===========================================================================

def test_ab15_missing_or_corrupt_ingest_json_returns_job_gone_and_editable_false(tmp_path):
    """AB15: missing or corrupt ingest.json in an otherwise existing job folder yields job_gone and editable=False."""
    from autoclip import appbridge, db

    for mode in ("missing", "corrupt"):
        sub = tmp_path / mode
        home = sub / "home"
        pk = sub / "pk"
        cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
        src = cfg.sources_dir / "src.mp4"
        write_blob(src, 4096)
        jdir = seed_job_folder(pk, "job-ing", source_path=src)
        ing = jdir / "ingest.json"
        if mode == "missing":
            ing.unlink()
        else:
            ing.write_text("{not-json", encoding="utf-8")

        conn = db.connect(cfg)
        try:
            seed_clip_row(
                conn, cfg, clip_id="c-ing", campaign_id="cr-ing",
                source_path=src, source_sha="sha-ing",
                clip_path=write_blob(cfg.clips_dir / "c-ing.mp4", 1024),
                job_id="job-ing", clip_index=1, status="ready",
            )
            conn.commit()
        finally:
            conn.close()

        st_res = appbridge.verb_status(cfg)
        by_id = {c["clip_id"]: c for c in st_res["desk"]["stored_clips"]}
        assert by_id["c-ing"]["editable"] is False, f"AB15: {mode} ingest.json must report editable=False"

        res = appbridge.verb_clip_job(cfg, clip_id="c-ing")
        assert res["ok"] is False and res.get("code") == "job_gone", f"AB15: {mode} ingest.json -> {res!r}"


@pytest.mark.parametrize("post_status", ["pending", "unknown", "published", "posting"])
def test_ab16_every_blocking_post_status_returns_post_in_progress_unchanged(tmp_path, post_status):
    """AB16(c): ALL 4 blocking post statuses (pending, unknown, published, posting) refuse use_edit
    with post_in_progress and leave file, DB row, and evidence unchanged."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    src = cfg.sources_dir / "src.mp4"
    _cached_mp4(src, duration_s=18, pattern="bars_a")

    orig = cfg.clips_dir / "c-blk.mp4"
    _cached_mp4(orig, duration_s=16, pattern="bars_a")
    edit = pk / "jobs" / "job-blk" / "clips" / "clip_1.mp4"
    _cached_mp4(edit, duration_s=20, pattern="bars_b")
    seed_job_folder(pk, "job-blk", source_path=src, render_file=edit, edited=True)

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-blk", campaign_id="cr-blk",
            source_path=src, source_sha="sha-blk", clip_path=orig,
            job_id="job-blk", clip_index=1, status="ready", write_evidence=True,
        )
        conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES (?,?,?,?,?)",
            ("c-blk", "acct_ig", "instagram", f"ik-blk-{post_status}", post_status),
        )
        conn.commit()
        before = _snapshot_clip(conn, "c-blk", orig)
    finally:
        conn.close()

    res = appbridge.verb_clip_set(cfg, clip_id="c-blk", action="use_edit")
    assert res["ok"] is False and res.get("code") == "post_in_progress", res
    conn = db.connect(cfg)
    try:
        assert _snapshot_clip(conn, "c-blk", orig) == before
    finally:
        conn.close()


@pytest.mark.parametrize("clip_status", ["posted", "excluded", "failed"])
def test_ab16_every_non_editable_clip_status_returns_not_editable_unchanged(tmp_path, clip_status):
    """AB16(b): ALL non-editable clip statuses (posted, excluded without hold, failed) return
    not_editable and leave file, DB row, and evidence unchanged."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    src = cfg.sources_dir / "src.mp4"
    _cached_mp4(src, duration_s=18, pattern="bars_a")

    orig = cfg.clips_dir / "c-ne.mp4"
    _cached_mp4(orig, duration_s=16, pattern="bars_a")
    edit = pk / "jobs" / "job-ne" / "clips" / "clip_1.mp4"
    _cached_mp4(edit, duration_s=20, pattern="bars_b")
    seed_job_folder(pk, "job-ne", source_path=src, render_file=edit, edited=True)

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-ne", campaign_id="cr-ne",
            source_path=src, source_sha="sha-ne", clip_path=orig,
            job_id="job-ne", clip_index=1, status=clip_status, write_evidence=True,
        )
        conn.commit()
        before = _snapshot_clip(conn, "c-ne", orig)
    finally:
        conn.close()

    st_res = appbridge.verb_status(cfg)
    by_id = {c["clip_id"]: c for c in st_res["desk"]["stored_clips"]}
    if "c-ne" in by_id:
        assert by_id["c-ne"]["editable"] is False, f"AB15: status={clip_status} must have editable=False"

    res = appbridge.verb_clip_set(cfg, clip_id="c-ne", action="use_edit")
    assert res["ok"] is False and res.get("code") == "not_editable", res
    conn = db.connect(cfg)
    try:
        assert _snapshot_clip(conn, "c-ne", orig) == before
    finally:
        conn.close()


# ===========================================================================
# AB18 quantifier gap: EPERM -> file_in_use AND non-lock OSError -> replace_failed
# ===========================================================================

@pytest.mark.parametrize(
    "err_no,expected_code",
    [
        (errno.EPERM, "file_in_use"),
        (errno.EIO, "replace_failed"),
    ],
)
def test_ab18_eperm_and_nonlock_oserror_rollback_and_cleanup(tmp_path, monkeypatch, err_no, expected_code):
    """AB18: EPERM returns file_in_use while unrelated OSError (EIO) returns replace_failed; both
    roll back DB, remove sibling temp file, and leave original clip and evidence untouched."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
    src = cfg.sources_dir / "src.mp4"
    _cached_mp4(src, duration_s=18, pattern="bars_a")

    orig = cfg.clips_dir / "c-rpl.mp4"
    _cached_mp4(orig, duration_s=16, pattern="bars_a")
    edit = pk / "jobs" / "job-rpl" / "clips" / "clip_1.mp4"
    _cached_mp4(edit, duration_s=22, pattern="bars_b")
    seed_job_folder(pk, "job-rpl", source_path=src, render_file=edit, edited=True)

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-rpl", campaign_id="cr-rpl",
            source_path=src, source_sha="sha-rpl", clip_path=orig,
            job_id="job-rpl", clip_index=1, status="ready", write_evidence=True,
        )
        conn.commit()
        before = _snapshot_clip(conn, "c-rpl", orig)
    finally:
        conn.close()

    real_replace = os.replace

    def _boom(src_p, dst_p):
        if Path(dst_p).resolve() == orig.resolve():
            raise OSError(err_no, f"simulated errno {err_no}")
        return real_replace(src_p, dst_p)

    monkeypatch.setattr(os, "replace", _boom)
    res = appbridge.verb_clip_set(cfg, clip_id="c-rpl", action="use_edit")
    assert res["ok"] is False and res.get("code") == expected_code, res
    leftovers = [p for p in orig.parent.iterdir() if ".edit-" in p.name or p.name.endswith(".tmp")]
    assert not leftovers, f"AB18: sibling temp files left behind: {leftovers}"
    conn = db.connect(cfg)
    try:
        assert _snapshot_clip(conn, "c-rpl", orig) == before
    finally:
        conn.close()


# ===========================================================================
# AB20 quantifier gap: ALL 3 bot-ownership sources vs unowned folder
# ===========================================================================

def test_ab20_all_three_bot_ownership_sources_cleaned_while_unowned_untouched(tmp_path, monkeypatch):
    """AB20: a folder in <pk>/jobs is bot-owned iff jid is in (1) bot_jobs, OR (2) clips.job_id column,
    OR (3) clips.json['job_id'] (even when SQL clips.job_id is NULL); an unowned folder is never
    deleted, never counted toward cap, and its source is never deleted."""
    from autoclip import db, janitor

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True, editable_max_gb=50.0)
    monkeypatch.setattr(janitor, "free_gb", lambda _p: 500.0)
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])

    old_ts = (NOW - timedelta(hours=72)).timestamp()

    src_1 = cfg.sources_dir / "src_own1.mp4"
    src_2 = cfg.sources_dir / "src_own2.mp4"
    src_3 = cfg.sources_dir / "src_own3.mp4"
    src_user = cfg.sources_dir / "src_user_project.mp4"
    for s in (src_1, src_2, src_3, src_user):
        write_blob(s, 8_000)
        os.utime(s, (old_ts, old_ts))

    j_bot_jobs_only = seed_job_folder(pk, "job-own-botjobs", source_path=src_1, payload_bytes=5_000)
    j_col_only = seed_job_folder(pk, "job-own-col", source_path=src_2, payload_bytes=5_000)
    j_json_only = seed_job_folder(pk, "job-own-json", source_path=src_3, payload_bytes=5_000)
    j_unowned = seed_job_folder(pk, "job-user-studio", source_path=src_user, payload_bytes=500_000)
    for jd in (j_bot_jobs_only, j_col_only, j_json_only, j_unowned):
        set_tree_mtime(jd, old_ts)

    conn = db.connect(cfg)
    try:
        # (1) bot_jobs only (no clip row -> old past job_retention_h=24h -> swept)
        db.record_bot_job(conn, "job-own-botjobs")

        # (2) clips.job_id SQL column only (NOT in bot_jobs; spent clip -> swept)
        seed_clip_row(
            conn, cfg, clip_id="c-own2", campaign_id="cr-o",
            source_path=src_2, source_sha="sha-o2",
            clip_path=write_blob(cfg.clips_dir / "c-own2.mp4", 1024),
            job_id="job-own-col", clip_index=1, status="failed", record_bot_job=False,
        )

        # (3) clips.json['job_id'] ONLY with SQL clips.job_id IS NULL (NOT in bot_jobs; spent clip -> swept)
        seed_clip_row(
            conn, cfg, clip_id="c-own3", campaign_id="cr-o",
            source_path=src_3, source_sha="sha-o3",
            clip_path=write_blob(cfg.clips_dir / "c-own3.mp4", 1024),
            job_id="job-own-json", clip_index=1, status="failed", record_bot_job=False,
        )
        conn.execute("UPDATE clips SET job_id=NULL WHERE id='c-own3'")
        conn.commit()

        janitor.sweep(conn, cfg, now=NOW)
    finally:
        conn.close()

    assert not j_bot_jobs_only.exists(), "AB20(1): folder in bot_jobs only must be owned and swept"
    assert not j_col_only.exists(), "AB20(2): folder in clips.job_id column only must be owned and swept"
    assert not j_json_only.exists(), "AB20(3): folder in clips.json['job_id'] only must be owned and swept"
    assert j_unowned.exists(), "AB20: unowned Studio folder must NEVER be deleted"
    assert src_user.exists(), "AB20: unowned Studio folder's source video must NEVER be deleted"
