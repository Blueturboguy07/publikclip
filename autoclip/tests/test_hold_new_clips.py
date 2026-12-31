"""Tests for J4b: New clips can be held from the start (docs/INVARIANTS.md).

Covers every sentence of J4b through real code paths:
  S1. While `autoclip hold-new on` is in force (kv key `hold_new_clips` holds the reason),
      every clip that would be stored with status ready is stored as excluded together with
      `clip_hold:<id>` (reason, ts, by='hold-new'), in one transaction. Checked through the
      real clip lane (`loop.heavy_job` -> `clip.run` -> repeated `save_clip`), posting scans
      (`loop.scan_clips` / `loop.pick_clip`), and a single-transaction rollback check.
  S2. No other connection ever sees the clip with status ready (checked both deterministically
      mid-save before commit and with a concurrent polling SQLite connection).
  S3. Storing a clip that already exists changes neither its status nor its hold, so a
      released clip stays released (before and after repeated saves by `save_clip` and the
      clip lane), and an already-held clip keeps its original hold metadata.
  S4. A clip stored as excluded for another reason gets no hold and cannot be released
      (checked through real quality exclusions in `clip.run`, direct `save_clip`, and
      warm-up rejection in `warmup._keep`).
  S5. `hold-new off` (or absent key) gives today's behaviour and releases nothing that is held.
  CLI: `autoclip hold-new` on, off, status, custom --reason, empty and whitespace --reason.
  Janitor: keeps a `hold-new`-held clip file for 72h like `clip-hold`, deletes it at 72h,
      deletes unheld quality-excluded files immediately, and keeps released files.
  Warm-up and unpaid clips: valid warm-up clips are held until `clip-release`, rejected
      warm-up clips must not keep a hold, and `unpaid.add` (status='unpaid') is not held.
"""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from autoclip import cli, clip as clipmod, config, db, janitor, loop, unpaid, warmup
from autoclip.types import Campaign, ClipRecord, Source
from conftest import iso, make_campaign

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
CREATED = NOW - timedelta(days=30)
FAR_FUTURE = "2030-06-30T00:00:00+00:00"
HOOK_LAYER = {
    "type": "text_info",
    "role": "hook_overlay",
    "start_s": 0.0,
    "end_s": 2.4,
    "text": "Watch the pacing",
    "adds_info": False,
}
CARD_LAYER = {
    "type": "card",
    "start_s": 3.0,
    "end_s": 7.5,
    "text": "Key takeaway for editors",
    "adds_info": True,
}
LICENCE = "Footage: Open Table by Rae Holt, CC BY 4.0, https://example.org/open-table"


# ---------------------------------------------------------------------------
# Helpers (temp homes on tmp_path, never touching any live user directory)
# ---------------------------------------------------------------------------

def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _make_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, accounts: list[dict[str, Any]] | None = None):
    home = tmp_path / "autoclip_home"
    pk_home = tmp_path / "publikclip_home"
    home.mkdir(parents=True, exist_ok=True)
    pk_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(pk_home))

    acct_list = accounts or [
        {"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": iso(CREATED)},
        {"id": "yt1", "platform": "youtube", "niche": "podcasts", "created_at": iso(CREATED)},
    ]
    (home / "accounts.yaml").write_text(json.dumps({"accounts": acct_list}), encoding="utf-8")
    settings_data = {
        "clips_per_source": 3,
        "loop_sleep_s": 0,
        "clip_buffer": 10,
        "min_free_gb": 0,
    }
    (home / "settings.yaml").write_text(json.dumps(settings_data), encoding="utf-8")
    cfg = config.load()
    cfg.ensure_dirs()
    conn = db.connect(cfg)
    return home, cfg, conn


def _seed_campaign_and_source(
    conn: sqlite3.Connection,
    cfg: config.Config,
    cid: str = "cr-hold-1",
    tag: str = "src1",
    platforms: list[str] | None = None,
) -> tuple[Campaign, Source]:
    plats = list(platforms or ["instagram", "youtube"])
    camp = make_campaign(
        id=cid,
        source="contentrewards",
        url=f"https://www.contentrewards.example/c/{cid}",
        title=f"Podcast Campaign {cid}",
        brief_text="Clip the best podcast moments with captions and a clear hook.",
        platforms=plats,
        cpm_by_platform={p: 3.0 for p in plats},
        ends_at=FAR_FUTURE,
        score=50.0,
    )
    db.save_campaign(conn, camp, status="joined")
    src_path = cfg.sources_dir / f"{tag}.mp4"
    src_path.parent.mkdir(parents=True, exist_ok=True)
    payload = f"fake-source-bytes-{cid}-{tag}".encode("utf-8")
    src_path.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    src = Source(campaign_id=cid, path=str(src_path), sha256=sha)
    db.save_source(conn, src)
    return camp, src


def _install_fake_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    entries_spec: list[dict[str, Any]],
    *,
    render_extra: dict[str, Any] | None = None,
) -> None:
    """Stub only clip._run_pipeline so clip.run builds real outputs, evidence, and DB rows."""
    call_idx = [0]

    def _fake_run_pipeline(cfg: config.Config, source: Source, options_file: Path):
        call_idx[0] += 1
        job_dir = tmp_path / f"job_{source.sha256[:8]}_{call_idx[0]}"
        job_dir.mkdir(parents=True, exist_ok=True)
        outputs: list[dict[str, Any]] = []
        score_clips: list[dict[str, Any]] = []
        for idx, spec in enumerate(entries_spec):
            mp4 = job_dir / f"clip_{idx}.mp4"
            mp4.write_bytes(f"rendered-mp4-{source.sha256[:8]}-{idx}".encode("utf-8"))
            segs = spec.get("segments", [{"start": 10.0 + idx * 30.0, "end": 35.0 + idx * 30.0}])
            entry = {
                "clip": idx,
                "path": str(mp4),
                "duration": float(spec.get("duration", 25.0)),
                "score": float(spec.get("score", 86.0)),
                "best_platform": spec.get("best_platform", "instagram"),
                "originality": list(spec.get("originality", ["card", "hook_overlay"])),
                "caption_preset": "hormozi",
                "card_style": "minimal",
                "phash": spec.get("phash", f"{(idx + 1):016x}"),
                "hook_archetype": "curiosity",
                "segments": segs,
                "captions_burned": spec.get("captions_burned", True),
                "cap_dialogue_count": spec.get("cap_dialogue_count", 6),
                "qc": spec.get("qc", {"ok": True}),
            }
            if spec.get("excluded"):
                entry["excluded"] = True
                entry["exclude_reason"] = spec.get("exclude_reason", "low_score")
            outputs.append(entry)
            score_clips.append({
                "clip": idx,
                "summary": spec.get("summary", f"He built a studio from scratch in clip {idx}"),
                "hook": spec.get("hook", f"Nobody expected what happened next in clip {idx}"),
                "title": spec.get("title", f"Studio breakdown part {idx + 1}"),
                "mode": spec.get("mode", "speech"),
            })
        render_doc = {"outputs": outputs, **(render_extra or {})}
        (job_dir / "render.json").write_text(json.dumps(render_doc), encoding="utf-8")
        (job_dir / "score.json").write_text(json.dumps({"clips": score_clips}), encoding="utf-8")
        return job_dir, {}

    monkeypatch.setattr(clipmod, "_run_pipeline", _fake_run_pipeline)


def _clip_row(conn: sqlite3.Connection, clip_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()


def _hold_payload(conn: sqlite3.Connection, clip_id: str) -> dict[str, Any] | None:
    raw = db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{clip_id}")
    return json.loads(raw) if raw is not None else None


def _scan_and_pick(conn: sqlite3.Connection, cfg: config.Config, account_id: str = "ig1"):
    acct = cfg.account(account_id)
    assert acct is not None
    active = {a.platform for a in cfg.active_accounts()}
    cands, stats = loop.scan_clips(conn, acct, NOW, None, active, mark=False)
    picked = loop.pick_clip(conn, acct, NOW, None, active)
    return cands, stats, picked


def _log_lines(home: Path) -> list[dict[str, Any]]:
    log_path = home / "logs" / "loop.jsonl"
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Sentence 1 + Sentence 3 (clip lane, posting scan, repeated save, release)
# ---------------------------------------------------------------------------

def test_clip_lane_holds_new_clip_and_posting_scan_refuses_it_before_and_after_repeated_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """S1 + S3: clip lane under hold-new on stores clip as excluded with clip_hold:<id>
    (reason, ts, by='hold-new'), and scan_clips/pick_clip do not offer it before or after
    a repeated save by the loop."""
    _home, cfg, conn = _make_world(tmp_path, monkeypatch)
    try:
        camp, src = _seed_campaign_and_source(conn, cfg, cid="cr-lane-1", tag="lane1")
        _install_fake_pipeline(monkeypatch, tmp_path, [{"summary": "Real clip lane story about founders"}])
        monkeypatch.setattr(janitor, "disk_ok", lambda _c, _cfg: True)

        rc, out, _ = _run_cli(["hold-new", "on", "--reason", "check captions and hook"])
        assert rc == 0
        assert "check captions and hook" in out

        before = datetime.now(timezone.utc) - timedelta(seconds=2)
        msg = loop.heavy_job(cfg)
        after = datetime.now(timezone.utc) + timedelta(seconds=2)
        assert "clip" in msg

        rows = conn.execute("SELECT id, status, path FROM clips WHERE campaign_id=?", (camp.id,)).fetchall()
        assert len(rows) == 1
        clip_id = rows[0]["id"]
        assert rows[0]["status"] == "excluded"
        assert Path(rows[0]["path"]).is_file(), "janitor triggered by heavy_job must keep held clip file"

        hold = _hold_payload(conn, clip_id)
        assert hold is not None
        assert hold["reason"] == "check captions and hook"
        assert hold["by"] == "hold-new"
        ts = datetime.fromisoformat(hold["ts"])
        assert ts.tzinfo is not None
        assert before <= ts <= after

        # Posting scan must NOT offer the held clip.
        cands, _stats, picked = _scan_and_pick(conn, cfg, "ig1")
        assert cands == []
        assert picked is None

        # Repeated save (as the loop does after clip.run) must keep it held and unpostable.
        rec = db.get_clip(conn, clip_id)
        assert rec is not None
        db.save_clip(conn, rec, status="ready")

        row_after = _clip_row(conn, clip_id)
        assert row_after is not None and row_after["status"] == "excluded"
        assert _hold_payload(conn, clip_id) == hold

        cands2, _stats2, picked2 = _scan_and_pick(conn, cfg, "ig1")
        assert cands2 == []
        assert picked2 is None
    finally:
        conn.close()


def test_clip_release_makes_clip_postable_and_repeated_save_keeps_it_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """S3: clip-release moves a hold-new clip to ready and removes clip_hold:<id>;
    posting scan offers it; later repeated saves (direct and via clip lane) keep it ready."""
    _home, cfg, conn = _make_world(tmp_path, monkeypatch)
    try:
        camp, src = _seed_campaign_and_source(conn, cfg, cid="cr-rel-1", tag="rel1")
        _install_fake_pipeline(monkeypatch, tmp_path, [{"summary": "Release flow verification story"}])
        monkeypatch.setattr(janitor, "disk_ok", lambda _c, _cfg: True)

        assert _run_cli(["hold-new", "on", "--reason", "manual review"])[0] == 0
        loop.heavy_job(cfg)

        clip_id = conn.execute("SELECT id FROM clips WHERE campaign_id=?", (camp.id,)).fetchone()["id"]
        assert _clip_row(conn, clip_id)["status"] == "excluded"
        assert _scan_and_pick(conn, cfg, "ig1")[2] is None

        # Release via CLI.
        rc, out, _ = _run_cli(["clip-release", clip_id])
        assert rc == 0
        assert f"released {clip_id}" in out
        assert _clip_row(conn, clip_id)["status"] == "ready"
        assert _hold_payload(conn, clip_id) is None

        cands, _stats, picked = _scan_and_pick(conn, cfg, "ig1")
        assert len(cands) == 1 and cands[0][1].id == clip_id
        assert picked is not None and picked[0].id == clip_id

        # Repeated save directly AND through clip.run while hold-new is STILL on.
        rec = db.get_clip(conn, clip_id)
        assert rec is not None
        db.save_clip(conn, rec, status="ready")
        for r in clipmod.run(conn, cfg, src, camp):
            db.save_clip(conn, r, status="ready")

        assert _clip_row(conn, clip_id)["status"] == "ready"
        assert _hold_payload(conn, clip_id) is None
        cands2, _stats2, picked2 = _scan_and_pick(conn, cfg, "ig1")
        assert len(cands2) == 1 and cands2[0][1].id == clip_id
        assert picked2 is not None and picked2[0].id == clip_id
    finally:
        conn.close()


def test_resaving_existing_held_clip_preserves_original_hold_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """S3: storing an existing clip changes neither its status nor its existing hold entry."""
    _home, cfg, conn = _make_world(tmp_path, monkeypatch)
    try:
        camp, src = _seed_campaign_and_source(conn, cfg, cid="cr-exist-1", tag="exist1")
        p1 = cfg.clips_dir / camp.id / "c_auto.mp4"
        p2 = cfg.clips_dir / camp.id / "c_manual.mp4"
        p1.parent.mkdir(parents=True, exist_ok=True)
        p1.write_bytes(b"clip-a")
        p2.write_bytes(b"clip-b")

        c_auto = ClipRecord(id="c_auto", campaign_id=camp.id, source_sha256=src.sha256, path=str(p1), score=80.0)
        c_manual = ClipRecord(id="c_manual", campaign_id=camp.id, source_sha256=src.sha256, path=str(p2), score=80.0)

        # Save c_manual with hold-new off, then hold via clip-hold.
        db.save_clip(conn, c_manual, status="ready")
        assert _run_cli(["clip-hold", "c_manual", "--reason", "manual reason"])[0] == 0
        manual_hold_before = _hold_payload(conn, "c_manual")
        assert manual_hold_before is not None and manual_hold_before["by"] == "cli"

        # Save c_auto under reason one.
        assert _run_cli(["hold-new", "on", "--reason", "reason one"])[0] == 0
        db.save_clip(conn, c_auto, status="ready")
        auto_hold_before = _hold_payload(conn, "c_auto")
        assert auto_hold_before is not None and auto_hold_before["reason"] == "reason one"

        # Change hold-new reason to reason two and re-save both clips.
        assert _run_cli(["hold-new", "on", "--reason", "reason two"])[0] == 0
        db.save_clip(conn, c_auto, status="ready")
        db.save_clip(conn, c_manual, status="ready")

        assert _clip_row(conn, "c_auto")["status"] == "excluded"
        assert _hold_payload(conn, "c_auto") == auto_hold_before
        assert _clip_row(conn, "c_manual")["status"] == "excluded"
        assert _hold_payload(conn, "c_manual") == manual_hold_before
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Sentence 1 (single transaction) + Sentence 2 (second connection never sees ready)
# ---------------------------------------------------------------------------

def test_save_clip_writes_excluded_and_hold_in_one_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """S1: writing clips and clip_hold:<id> happens in one transaction; if writing the kv hold
    fails, no clip row is committed."""
    _home, cfg, conn = _make_world(tmp_path, monkeypatch)
    try:
        camp, src = _seed_campaign_and_source(conn, cfg, cid="cr-tx-1", tag="tx1")
        assert _run_cli(["hold-new", "on", "--reason", "atomic check"])[0] == 0

        # Abort any insert of a clip_hold:* row in kv.
        conn.execute(
            "CREATE TRIGGER abort_clip_hold BEFORE INSERT ON kv "
            "WHEN NEW.key LIKE 'clip_hold:%' "
            "BEGIN SELECT RAISE(ABORT, 'simulated kv failure'); END"
        )
        conn.commit()

        rec = ClipRecord(id="txclip01", campaign_id=camp.id, source_sha256=src.sha256, path="x.mp4", score=80.0)
        with pytest.raises(sqlite3.IntegrityError, match="simulated kv failure"):
            db.save_clip(conn, rec, status="ready")
        conn.rollback()

        # Verify on a fresh connection that nothing was committed to clips or kv.
        conn2 = sqlite3.connect(str(cfg.db_path))
        conn2.row_factory = sqlite3.Row
        try:
            assert conn2.execute("SELECT * FROM clips WHERE id='txclip01'").fetchone() is None
            assert conn2.execute("SELECT * FROM kv WHERE key='clip_hold:txclip01'").fetchone() is None
        finally:
            conn2.close()
    finally:
        conn.close()


def test_second_connection_polling_during_save_never_sees_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """S2: a second connection probing mid-save and polling concurrently across many saves
    never sees status='ready' and never sees a clip row without its clip_hold:<id>."""
    _home, cfg, conn = _make_world(tmp_path, monkeypatch)
    try:
        camp, src = _seed_campaign_and_source(conn, cfg, cid="cr-race-1", tag="race1")
        assert _run_cli(["hold-new", "on", "--reason", "race check"])[0] == 0

        # Part A: deterministic mid-transaction probe from a second connection right before
        # and right after kv_set (still before save_clip commits).
        conn_probe = sqlite3.connect(str(cfg.db_path), timeout=5.0)
        conn_probe.row_factory = sqlite3.Row
        observations: list[tuple[str, str | None, str | None]] = []
        real_kv_set = db.kv_set

        def _probe(tag: str, cid: str) -> None:
            r_clip = conn_probe.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()
            r_hold = conn_probe.execute("SELECT value FROM kv WHERE key=?", (f"clip_hold:{cid}",)).fetchone()
            observations.append((tag, r_clip["status"] if r_clip else None, r_hold["value"] if r_hold else None))

        def _spying_kv_set(c, key, value, commit=True):
            if key.startswith(db.CLIP_HOLD_PREFIX):
                cid = key[len(db.CLIP_HOLD_PREFIX):]
                _probe("before_kv_set", cid)
                real_kv_set(c, key, value, commit=commit)
                _probe("after_kv_set", cid)
            else:
                real_kv_set(c, key, value, commit=commit)

        monkeypatch.setattr(db, "kv_set", _spying_kv_set)
        try:
            rec0 = ClipRecord(id="probeclip0", campaign_id=camp.id, source_sha256=src.sha256, path="p0.mp4", score=80.0)
            db.save_clip(conn, rec0, status="ready")
            _probe("after_commit", "probeclip0")
        finally:
            monkeypatch.setattr(db, "kv_set", real_kv_set)
            conn_probe.close()

        assert len(observations) == 3
        # Neither clips row nor kv row may be visible to another connection before commit.
        assert observations[0] == ("before_kv_set", None, None)
        assert observations[1] == ("after_kv_set", None, None)
        assert observations[2][0] == "after_commit"
        assert observations[2][1] == "excluded"
        assert observations[2][2] is not None

        # Part B: concurrent reader thread polling continuously across 40 saves.
        stop = threading.Event()
        ready_seen: list[str] = []
        unheld_seen: list[str] = []
        polls = [0]

        def _poller() -> None:
            rconn = sqlite3.connect(str(cfg.db_path), timeout=5.0)
            rconn.row_factory = sqlite3.Row
            try:
                while not stop.is_set():
                    rows = rconn.execute(
                        "SELECT c.id, c.status, k.value AS hold "
                        "FROM clips c LEFT JOIN kv k ON k.key = 'clip_hold:' || c.id"
                    ).fetchall()
                    polls[0] += 1
                    for r in rows:
                        if r["status"] == "ready":
                            ready_seen.append(r["id"])
                        if r["hold"] is None:
                            unheld_seen.append(r["id"])
            finally:
                rconn.close()

        t = threading.Thread(target=_poller, daemon=True)
        t.start()
        try:
            for i in range(40):
                rec = ClipRecord(
                    id=f"raceclip_{i:03d}",
                    campaign_id=camp.id,
                    source_sha256=src.sha256,
                    path=f"r{i}.mp4",
                    score=80.0,
                )
                db.save_clip(conn, rec, status="ready")
            time.sleep(0.02)
        finally:
            stop.set()
            t.join(timeout=5.0)

        assert polls[0] > 0
        assert ready_seen == [], f"second connection observed status='ready': {ready_seen}"
        assert unheld_seen == [], f"second connection observed clip without hold: {unheld_seen}"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Sentence 4 (clip excluded for another reason gets no hold & cannot be released)
# ---------------------------------------------------------------------------

def test_quality_excluded_clip_gets_no_hold_and_cannot_be_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """S4: clips excluded for quality (both explicit entry.excluded and subtitle QC failure
    in clip.run, plus direct save_clip with status='excluded' or 'failed') get no clip_hold:<id>
    and cannot be released via clip-release."""
    _home, cfg, conn = _make_world(tmp_path, monkeypatch)
    try:
        camp, src = _seed_campaign_and_source(conn, cfg, cid="cr-qc-1", tag="qc1")
        _install_fake_pipeline(
            monkeypatch,
            tmp_path,
            [
                {"excluded": True, "exclude_reason": "low_score", "summary": "Low score clip"},
                {"captions_burned": False, "summary": "Missing burned captions clip"},
            ],
        )

        assert _run_cli(["hold-new", "on", "--reason", "check everything"])[0] == 0

        recs = clipmod.run(conn, cfg, src, camp)
        assert recs == []

        rows = conn.execute("SELECT id, status FROM clips WHERE campaign_id=?", (camp.id,)).fetchall()
        assert len(rows) == 2
        for r in rows:
            cid = r["id"]
            assert r["status"] == "excluded"
            assert _hold_payload(conn, cid) is None, f"quality-excluded clip {cid} must not get a hold"
            rc, out, _ = _run_cli(["clip-release", cid])
            assert rc == 1
            assert "not released" in out
            assert _clip_row(conn, cid)["status"] == "excluded"

        # Direct save_clip with status='excluded' and status='failed' also gets no hold.
        for cid, st in [("direct_excl", "excluded"), ("direct_fail", "failed")]:
            p = cfg.clips_dir / camp.id / f"{cid}.mp4"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"mp4")
            db.save_clip(
                conn,
                ClipRecord(id=cid, campaign_id=camp.id, source_sha256=src.sha256, path=str(p), score=50.0),
                status=st,
            )
            assert _clip_row(conn, cid)["status"] == st
            assert _hold_payload(conn, cid) is None
            rc, _out, _ = _run_cli(["clip-release", cid])
            assert rc == 1
            assert _clip_row(conn, cid)["status"] == st
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Sentence 5 (hold-new off / absent key = as before; releases nothing)
# ---------------------------------------------------------------------------

def test_hold_new_off_and_absent_key_store_ready_and_release_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """S5: with no key or after `hold-new off`, new clips are stored ready with no hold and
    offered by posting scan; turning hold-new off releases nothing already held."""
    _home, cfg, conn = _make_world(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(janitor, "disk_ok", lambda _c, _cfg: True)

        # 1. Absent key: clip lane stores clip as ready and posting scan offers it.
        camp0, _src0 = _seed_campaign_and_source(conn, cfg, cid="cr-off-0", tag="off0")
        _install_fake_pipeline(monkeypatch, tmp_path, [{"summary": "Clip rendered before hold-new"}])
        loop.heavy_job(cfg)
        c0 = conn.execute("SELECT id FROM clips WHERE campaign_id=?", (camp0.id,)).fetchone()["id"]
        assert _clip_row(conn, c0)["status"] == "ready"
        assert _hold_payload(conn, c0) is None
        assert _scan_and_pick(conn, cfg, "ig1")[2][0].id == c0

        # Manually hold c0 with clip-hold.
        assert _run_cli(["clip-hold", c0, "--reason", "manual review"])[0] == 0
        c0_hold = _hold_payload(conn, c0)
        assert c0_hold is not None

        # 2. Turn hold-new on and render c1 -> held by hold-new.
        assert _run_cli(["hold-new", "on", "--reason", "hold batch"])[0] == 0
        camp1, _src1 = _seed_campaign_and_source(conn, cfg, cid="cr-off-1", tag="off1")
        _install_fake_pipeline(monkeypatch, tmp_path, [{"summary": "Clip rendered while hold-new on"}])
        loop.heavy_job(cfg)
        c1 = conn.execute("SELECT id FROM clips WHERE campaign_id=?", (camp1.id,)).fetchone()["id"]
        assert _clip_row(conn, c1)["status"] == "excluded"
        c1_hold = _hold_payload(conn, c1)
        assert c1_hold is not None and c1_hold["by"] == "hold-new"

        # 3. Turn hold-new off -> neither c0 nor c1 is released!
        rc, out, _ = _run_cli(["hold-new", "off"])
        assert rc == 0
        assert "not held" in out
        assert db.kv_get(conn, db.HOLD_NEW_KEY) is None
        assert _clip_row(conn, c0)["status"] == "excluded"
        assert _hold_payload(conn, c0) == c0_hold
        assert _clip_row(conn, c1)["status"] == "excluded"
        assert _hold_payload(conn, c1) == c1_hold
        assert _scan_and_pick(conn, cfg, "ig1")[2] is None

        # 4. New clip rendered after hold-new off is stored ready and offered by posting scan.
        camp2, _src2 = _seed_campaign_and_source(conn, cfg, cid="cr-off-2", tag="off2")
        _install_fake_pipeline(monkeypatch, tmp_path, [{"summary": "Clip rendered after hold-new off"}])
        loop.heavy_job(cfg)
        c2 = conn.execute("SELECT id FROM clips WHERE campaign_id=?", (camp2.id,)).fetchone()["id"]
        assert _clip_row(conn, c2)["status"] == "ready"
        assert _hold_payload(conn, c2) is None
        cands, _stats, picked = _scan_and_pick(conn, cfg, "ig1")
        assert [c.id for _, c, _ in cands] == [c2]
        assert picked is not None and picked[0].id == c2
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI: hold-new on / off / status / own reason / empty reason
# ---------------------------------------------------------------------------

def test_cli_hold_new_on_off_status_own_reason_and_empty_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """CLI contract for `autoclip hold-new`: status, on (default reason), on --reason custom,
    on --reason '' and whitespace (falls back to non-empty default reason so hold-new stays on),
    and off."""
    home, cfg, conn = _make_world(tmp_path, monkeypatch)
    try:
        camp, src = _seed_campaign_and_source(conn, cfg, cid="cr-cli-1", tag="cli1")

        # Initial status: off, no log line written.
        rc, out, _ = _run_cli(["hold-new", "status"])
        assert rc == 0
        assert "new clips are not held" in out
        assert db.kv_get(conn, db.HOLD_NEW_KEY) is None
        assert _log_lines(home) == []

        # On with default reason.
        rc, out, _ = _run_cli(["hold-new", "on"])
        assert rc == 0
        default_reason = db.kv_get(conn, db.HOLD_NEW_KEY)
        assert default_reason and default_reason.strip()
        assert f"new clips are held: {default_reason}" in out

        rc, out, _ = _run_cli(["hold-new", "status"])
        assert rc == 0
        assert f"new clips are held: {default_reason}" in out

        # On with custom reason (leading/trailing spaces trimmed).
        rc, out, _ = _run_cli(["hold-new", "on", "--reason", "  check audio sync  "])
        assert rc == 0
        assert db.kv_get(conn, db.HOLD_NEW_KEY) == "check audio sync"
        assert "new clips are held: check audio sync" in out

        rc, out, _ = _run_cli(["hold-new", "status"])
        assert rc == 0
        assert "new clips are held: check audio sync" in out

        # Empty reason must NOT silently turn hold-new off; must still hold new clips.
        for empty_val, cid in [("", "empty_r_clip"), ("   ", "space_r_clip")]:
            rc, out, _ = _run_cli(["hold-new", "on", "--reason", empty_val])
            assert rc == 0
            stored = db.kv_get(conn, db.HOLD_NEW_KEY)
            assert stored and stored.strip(), "empty --reason must fall back to a non-empty reason"
            assert "new clips are held:" in out
            db.save_clip(
                conn,
                ClipRecord(id=cid, campaign_id=camp.id, source_sha256=src.sha256, path=f"{cid}.mp4", score=80.0),
                status="ready",
            )
            assert _clip_row(conn, cid)["status"] == "excluded"
            hold = _hold_payload(conn, cid)
            assert hold is not None and hold["reason"] == stored and hold["by"] == "hold-new"

        # Off clears the key and logs an info event.
        rc, out, _ = _run_cli(["hold-new", "off"])
        assert rc == 0
        assert "new clips are not held" in out
        assert db.kv_get(conn, db.HOLD_NEW_KEY) is None

        rc, out, _ = _run_cli(["hold-new", "status"])
        assert rc == 0
        assert "new clips are not held" in out

        msgs = [r["msg"] for r in _log_lines(home)]
        assert "new clips are held" in msgs
        assert "new clips are not held" in msgs
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Janitor: keeps a hold-new file for HOLD_KEEP_H (72h), just like clip-hold
# ---------------------------------------------------------------------------

def test_janitor_keeps_hold_new_clip_file_like_clip_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Janitor retains a hold-new clip (mp4 + evidence sidecar) for HOLD_KEEP_H hours,
    deletes it once HOLD_KEEP_H elapses, deletes unheld quality-excluded clips immediately,
    and keeps released clips even after HOLD_KEEP_H."""
    _home, cfg, conn = _make_world(tmp_path, monkeypatch)
    try:
        camp, src = _seed_campaign_and_source(conn, cfg, cid="cr-jan-1", tag="jan1")
        _install_fake_pipeline(
            monkeypatch,
            tmp_path,
            [
                {"summary": "Held clip kept by janitor"},
                {"summary": "Held clip later released"},
                {"excluded": True, "exclude_reason": "low_score", "summary": "Quality excluded clip"},
            ],
        )
        assert _run_cli(["hold-new", "on", "--reason", "janitor check"])[0] == 0

        recs = clipmod.run(conn, cfg, src, camp)
        assert len(recs) == 2
        held_id, rel_id = recs[0].id, recs[1].id
        excl_row = conn.execute(
            "SELECT id, path FROM clips WHERE campaign_id=? AND id NOT IN (?,?)",
            (camp.id, held_id, rel_id),
        ).fetchone()
        assert excl_row is not None
        excl_mp4 = Path(excl_row["path"])
        excl_ev = excl_mp4.with_suffix(".evidence.json")

        held_mp4 = Path(_clip_row(conn, held_id)["path"])
        held_ev = held_mp4.with_suffix(".evidence.json")
        rel_mp4 = Path(_clip_row(conn, rel_id)["path"])
        rel_ev = rel_mp4.with_suffix(".evidence.json")
        for p in (held_mp4, held_ev, rel_mp4, rel_ev, excl_mp4, excl_ev):
            assert p.is_file()

        ts_hold = datetime.fromisoformat(_hold_payload(conn, held_id)["ts"])

        # Sweep just before HOLD_KEEP_H: held clips stay, quality-excluded clip is deleted.
        janitor.sweep(conn, cfg, now=ts_hold + timedelta(hours=janitor.HOLD_KEEP_H) - timedelta(seconds=5))
        assert held_mp4.is_file() and held_ev.is_file()
        assert rel_mp4.is_file() and rel_ev.is_file()
        assert not excl_mp4.exists() and not excl_ev.exists()

        # Release rel_id before 72h, then sweep at HOLD_KEEP_H: held_id deleted, rel_id kept.
        assert _run_cli(["clip-release", rel_id])[0] == 0
        janitor.sweep(conn, cfg, now=ts_hold + timedelta(hours=janitor.HOLD_KEEP_H) + timedelta(seconds=5))
        assert not held_mp4.exists() and not held_ev.exists()
        assert rel_mp4.is_file() and rel_ev.is_file()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Warm-up clips (valid held until release; rejected must not keep a hold)
# ---------------------------------------------------------------------------

def _make_warmup_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    start_day = (NOW - timedelta(days=1)).date().isoformat()
    accounts = [
        {
            "id": "yt_warm",
            "platform": "youtube",
            "niche": "gaming",
            "created_at": iso(CREATED),
            "schedule_start": start_day,
        }
    ]
    home, cfg, conn = _make_world(tmp_path, monkeypatch, accounts=accounts)
    acct = cfg.account("yt_warm")
    assert acct is not None

    item = warmup.Item(
        person="Creator Alpha",
        accounts=("yt_warm",),
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        start=10.0,
        end=40.0,
        permission_url="https://creativecommons.org/licenses/by/4.0/",
        permission_quote="Creative Commons Attribution licence (reuse allowed)",
        why="verified CC moment",
        post_by=None,
        title="Creator Alpha top moment",
    )
    # Write matching warmup_sources.yaml so warmup.ready() recognizes the item.
    list_file = home / warmup.LIST_NAME
    list_file.write_text(
        json.dumps([
            {
                "person": item.person,
                "url": item.url,
                "permission_url": item.permission_url,
                "permission_quote": item.permission_quote,
                "why": item.why,
                "start": item.start,
                "end": item.end,
                "accounts": ["yt_warm"],
                "title": item.title,
            }
        ]),
        encoding="utf-8",
    )

    footage = cfg.sources_dir / "warmup" / "witem001.mp4"
    footage.parent.mkdir(parents=True, exist_ok=True)
    footage.write_bytes(b"fake-warmup-footage-bytes")
    monkeypatch.setattr(warmup, "_fetch", lambda _cfg, _it: (footage, 0.0))
    db.kv_set(conn, f"warmup:channel:{item.url}", item.person)
    monkeypatch.setattr(warmup, "note_channel", lambda _c, _u: item.person)
    monkeypatch.setattr(warmup, "account_problem", lambda _c, _a, _it: None)
    return home, cfg, conn, acct, item


def test_warmup_clip_held_on_render_until_released(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Warm-up clips rendered through warmup.run_job -> clip.run -> warmup._keep under
    hold-new on are stored excluded with clip_hold:<id>, kept by janitor, not offered by
    warmup.ready(), and become postable after clip-release (staying ready after re-save)."""
    _home, cfg, conn, acct, item = _make_warmup_world(tmp_path, monkeypatch)
    try:
        _install_fake_pipeline(
            monkeypatch,
            tmp_path,
            [
                {
                    "segments": [{"start": 12.0, "end": 36.0}],
                    "best_platform": "youtube",
                    "originality": ["card", "hook_overlay"],
                    "title": "Creator Alpha clutch play",
                    "summary": "Creator Alpha pulls off an unbelievable comeback in overtime",
                }
            ],
        )
        assert _run_cli(["hold-new", "on", "--reason", "review warmups"])[0] == 0

        msg = warmup.run_job(conn, cfg, acct, item, now=NOW)
        assert "1 clip(s)" in msg

        rows = conn.execute("SELECT id, status, path FROM clips").fetchall()
        assert len(rows) == 1
        cid = rows[0]["id"]
        assert rows[0]["status"] == "excluded"
        assert Path(rows[0]["path"]).is_file(), "janitor at end of warmup._keep must keep held warm-up file"

        hold = _hold_payload(conn, cid)
        assert hold is not None
        assert hold["reason"] == "review warmups"
        assert hold["by"] == "hold-new"
        assert conn.execute("SELECT 1 FROM warmups WHERE clip_id=?", (cid,)).fetchone() is not None

        # warmup.ready must NOT offer the held warm-up clip.
        offered, _why = warmup.ready(conn, cfg, acct, mark=False, now=NOW)
        assert offered == []

        # Releasing makes warmup.ready offer it, and a later save_clip keeps it ready.
        rc, out, _ = _run_cli(["clip-release", cid])
        assert rc == 0 and f"released {cid}" in out
        assert _clip_row(conn, cid)["status"] == "ready"
        assert _hold_payload(conn, cid) is None

        offered2, _why2 = warmup.ready(conn, cfg, acct, mark=False, now=NOW)
        assert [c.id for c, _camp in offered2] == [cid]

        rec = db.get_clip(conn, cid)
        assert rec is not None
        db.save_clip(conn, rec, status="ready")
        assert _clip_row(conn, cid)["status"] == "ready"
        assert _hold_payload(conn, cid) is None
        offered3, _why3 = warmup.ready(conn, cfg, acct, mark=False, now=NOW)
        assert [c.id for c, _camp in offered3] == [cid]
    finally:
        conn.close()


def test_warmup_clip_excluded_by_keep_gets_no_hold_and_cannot_be_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """S4 on warm-up path: a warm-up clip rejected by warmup._keep for another reason
    (here: no information-adding layer) must not carry a clip_hold:<id> and must not be
    releasable via clip-release."""
    _home, cfg, conn, acct, item = _make_warmup_world(tmp_path, monkeypatch)
    try:
        _install_fake_pipeline(
            monkeypatch,
            tmp_path,
            [
                {
                    "segments": [{"start": 12.0, "end": 36.0}],
                    "best_platform": "youtube",
                    "originality": [],  # fails warmup._keep originality_layers(rec) < 1 check
                    "title": "Creator Alpha bare clip",
                    "summary": "Creator Alpha clip with no information-adding layer",
                }
            ],
        )
        assert _run_cli(["hold-new", "on", "--reason", "review warmups"])[0] == 0

        msg = warmup.run_job(conn, cfg, acct, item, now=NOW)
        assert "0 clip(s)" in msg

        rows = conn.execute("SELECT id, status FROM clips").fetchall()
        assert len(rows) == 1
        cid = rows[0]["id"]
        assert rows[0]["status"] == "excluded"
        assert conn.execute("SELECT 1 FROM warmups WHERE clip_id=?", (cid,)).fetchone() is None

        # J4b S4: a clip excluded for another reason gets no hold and cannot be released.
        assert _hold_payload(conn, cid) is None, (
            "warm-up clip rejected by warmup._keep must not retain clip_hold:<id>"
        )
        rc, out, _ = _run_cli(["clip-release", cid])
        assert rc == 1, f"rejected warm-up clip must not be releasable, got: {out!r}"
        assert _clip_row(conn, cid)["status"] == "excluded"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Unpaid clips (`unpaid.add` stores status='unpaid', not 'ready')
# ---------------------------------------------------------------------------

def test_unpaid_clip_stored_with_unpaid_status_is_not_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Unpaid clips added via unpaid.add are stored with status='unpaid' (not 'ready'), so
    hold-new on does not turn them into excluded or add clip_hold:<id>, and unpaid.pick
    still offers them."""
    _home, cfg, conn = _make_world(tmp_path, monkeypatch)
    try:
        acct = cfg.account("yt1")
        assert acct is not None

        assert _run_cli(["hold-new", "on", "--reason", "hold automated renders"])[0] == 0

        src_file = tmp_path / "checked_unpaid.mp4"
        raw_bytes = b"owner-checked-unpaid-video-bytes"
        src_file.write_bytes(raw_bytes)
        sha = hashlib.sha256(raw_bytes).hexdigest()
        caption = f"Knife grip breakdown\n\n{LICENCE}"

        rec = unpaid.add(
            conn,
            cfg,
            "unpaid_001",
            src_file,
            acct.id,
            caption,
            ["#cooking", "#knifeskills"],
            "Knife grip breakdown",
            sha256=sha,
            licence=LICENCE,
            layers=[HOOK_LAYER, CARD_LAYER],
            duration_s=24.0,
            phash="abcdef0123456789",
            before_paid=False,
        )

        row = _clip_row(conn, rec.id)
        assert row is not None
        assert row["status"] == unpaid.STATUS
        assert _hold_payload(conn, rec.id) is None

        refused: dict[str, str] = {}
        picked = unpaid.pick(conn, acct, before_paid=False, refused=refused)
        assert picked is not None, f"unpaid.pick refused clip: {refused}"
        assert picked[0].id == rec.id

        # Turning hold-new off leaves the unpaid clip unchanged and pickable.
        assert _run_cli(["hold-new", "off"])[0] == 0
        assert _clip_row(conn, rec.id)["status"] == unpaid.STATUS
        assert _hold_payload(conn, rec.id) is None
        picked2 = unpaid.pick(conn, acct, before_paid=False)
        assert picked2 is not None and picked2[0].id == rec.id
    finally:
        conn.close()
