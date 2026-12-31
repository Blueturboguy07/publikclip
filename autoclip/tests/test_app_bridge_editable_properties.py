"""Seeded Hypothesis property tests for App-Bridge invariants AB13-AB20.

One seeded property test per rule, named with its rule id, authored solely from
autoclip/docs/INVARIANTS.md (AB13 through AB20).
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import given, seed, settings, strategies as st

pytestmark = pytest.mark.allow_ffmpeg

from ab_editable_kit import (
    FakeDisk,
    NOW,
    make_real_mp4,
    seed_clip_row,
    seed_home,
    seed_job_folder,
    set_age,
    sha256_file,
)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    monkeypatch.delenv("PUBLIKCLIP_HOME", raising=False)
    monkeypatch.delenv("AUTOCLIP_DATA", raising=False)
    monkeypatch.delenv("AUTOCLIP_HOME", raising=False)


# ===========================================================================
# AB13 property: editable job/source retention and 1-hour post-grace window
# ===========================================================================

@seed(20261225)
@settings(max_examples=36, deadline=None, database=None)
@given(
    keep_editable=st.booleans(),
    clip_kind=st.sampled_from(["ready", "held_live", "held_expired", "posted", "dropped", "failed", "campaign_done"]),
    folder_age_min=st.sampled_from([15, 45, 75, 180, 1600]),
    posted_age_min=st.sampled_from([20, 50, 75, 180]),
    shared_source=st.booleans(),
)
def test_ab13_editable_retention_and_post_grace_property(
    keep_editable, clip_kind, folder_age_min, posted_age_min, shared_source
):
    from autoclip import db, janitor

    with tempfile.TemporaryDirectory(prefix="ab13_prop_") as td:
        root = Path(td)
        home = root / "home"
        pk = root / "pk"
        cfg = seed_home(home, publikclip_home=pk, keep_editable=keep_editable, editable_max_gb=20.0, job_retention_h=24.0)
        mp = pytest.MonkeyPatch()
        try:
            mp.setattr(shutil, "disk_usage", FakeDisk(free_gb=500.0))
            mp.setattr(janitor, "_list_active_cmdlines", lambda: [])

            conn = db.connect(cfg)
            try:
                src = cfg.sources_dir / "src.mp4"
                src.parent.mkdir(parents=True, exist_ok=True)
                src.write_bytes(b"S" * 4096)
                set_age(src, 72.0, NOW)

                cfg.clips_dir.mkdir(parents=True, exist_ok=True)
                cp = cfg.clips_dir / "c1.mp4"
                cp.write_bytes(b"C" * 512)
                jdir = seed_job_folder(pk, "job-p13", source_path=src, age_hours=folder_age_min / 60.0, now=NOW)

                status = "ready"
                held = False
                hold_at = None
                camp_status = "joined"
                if clip_kind == "held_live":
                    held = True
                    hold_at = NOW - timedelta(hours=1)
                elif clip_kind == "held_expired":
                    held = True
                    hold_at = NOW - timedelta(days=30)
                elif clip_kind == "posted":
                    status = "posted"
                elif clip_kind == "dropped":
                    status = "excluded"
                elif clip_kind == "failed":
                    status = "failed"
                elif clip_kind == "campaign_done":
                    status = "ready"
                    camp_status = "done"

                seed_clip_row(
                    conn, cfg, clip_id="c-p13", campaign_id="cr-p13",
                    source_path=src, source_sha="sha-p13", clip_path=cp,
                    job_id="job-p13", clip_index=1, status=status,
                    campaign_status=camp_status, held=held, hold_at=hold_at,
                    created_at=NOW - timedelta(hours=72),
                )
                if clip_kind == "posted":
                    conn.execute(
                        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (
                            "c-p13", "ig_ed", "instagram", "ik-p13", "published",
                            "https://instagram.com/reel/p13",
                            (NOW - timedelta(minutes=posted_age_min)).isoformat(),
                        ),
                    )

                if shared_source:
                    cp2 = cfg.clips_dir / "c2.mp4"
                    cp2.write_bytes(b"C" * 512)
                    seed_job_folder(pk, "job-p13-sibling", source_path=src, age_hours=72.0, now=NOW)
                    seed_clip_row(
                        conn, cfg, clip_id="c-p13-sib", campaign_id="cr-p13-sib",
                        source_path=src, source_sha="sha-p13", clip_path=cp2,
                        job_id="job-p13-sibling", clip_index=1, status="ready",
                        created_at=NOW - timedelta(hours=72),
                    )
                conn.commit()

                janitor.sweep(conn, cfg, now=NOW)

                is_live_editable = clip_kind in ("ready", "held_live")
                past_mtime_grace = folder_age_min >= 60
                past_post_grace = (posted_age_min >= 60) if clip_kind == "posted" else True
                past_retention = folder_age_min >= 24 * 60

                if keep_editable:
                    should_keep_job = is_live_editable or not (past_mtime_grace and past_post_grace)
                else:
                    should_keep_job = not (past_retention and past_mtime_grace and past_post_grace)

                assert jdir.exists() is should_keep_job, (
                    f"AB13 mismatch: keep_editable={keep_editable}, clip_kind={clip_kind}, "
                    f"folder_age_min={folder_age_min}, posted_age_min={posted_age_min} -> "
                    f"expected job exists={should_keep_job}, got {jdir.exists()}"
                )
                if keep_editable and (should_keep_job or shared_source):
                    assert src.exists(), (
                        f"AB13: source deleted while kept job or sibling uses it "
                        f"(should_keep_job={should_keep_job}, shared_source={shared_source})"
                    )
            finally:
                conn.close()
        finally:
            mp.undo()


# ===========================================================================
# AB14 property: editable cap, disk floor, oldest-first eviction, active guard
# ===========================================================================

@seed(20261225)
@settings(max_examples=28, deadline=None, database=None)
@given(
    trigger=st.sampled_from(["over_cap", "low_disk", "under_both"]),
    active_mode=st.sampled_from(["none", "fresh_marker", "stale_marker", "cmdline", "unknown_recent", "unknown_old"]),
)
def test_ab14_editable_cap_disk_floor_and_active_protection_property(trigger, active_mode):
    from autoclip import db, janitor

    with tempfile.TemporaryDirectory(prefix="ab14_prop_") as td:
        root = Path(td)
        home = root / "home"
        pk = root / "pk"

        if trigger == "over_cap":
            # 3 jobs * 100KB = 300KB; cap = 230KB -> oldest non-active evicted, newer survive
            cap_gb = 0.00023
            free_gb = 500.0
            min_free = 10.0
        elif trigger == "low_disk":
            cap_gb = 20.0
            free_gb = 1.0
            min_free = 50.0
        else:
            cap_gb = 20.0
            free_gb = 500.0
            min_free = 10.0

        cfg = seed_home(home, publikclip_home=pk, keep_editable=True, editable_max_gb=cap_gb, min_free_gb=min_free)
        mp = pytest.MonkeyPatch()
        try:
            mp.setattr(shutil, "disk_usage", FakeDisk(free_gb=free_gb))
            if active_mode == "cmdline":
                mp.setattr(janitor, "_list_active_cmdlines", lambda: ["publikclip render job-a-old"])
            elif active_mode in ("unknown_recent", "unknown_old"):
                mp.setattr(janitor, "_list_active_cmdlines", lambda: None)
            else:
                mp.setattr(janitor, "_list_active_cmdlines", lambda: [])

            conn = db.connect(cfg)
            try:
                cfg.sources_dir.mkdir(parents=True, exist_ok=True)
                cfg.clips_dir.mkdir(parents=True, exist_ok=True)

                old_age = 0.5 if active_mode == "unknown_recent" else 12.0
                specs = [
                    ("job-a-old", 30.0, old_age),
                    ("job-b-mid", 20.0, 12.0),
                    ("job-c-new", 10.0, 12.0),
                ]
                jdirs: dict[str, Path] = {}
                for idx, (jid, created_h, mtime_h) in enumerate(specs, start=1):
                    sp = cfg.sources_dir / f"s{idx}.mp4"
                    sp.write_bytes(b"S" * 10_000)
                    set_age(sp, 50.0, NOW)
                    jd = seed_job_folder(pk, jid, source_path=sp, payload_bytes=90_000, age_hours=mtime_h, now=NOW)
                    jdirs[jid] = jd
                    cp = cfg.clips_dir / f"c{idx}.mp4"
                    cp.write_bytes(b"C" * 512)
                    seed_clip_row(
                        conn, cfg, clip_id=f"c-{idx}", campaign_id="cr-p14",
                        source_path=sp, source_sha=f"sha-{idx}", clip_path=cp,
                        job_id=jid, clip_index=1, status="ready",
                        created_at=NOW - timedelta(hours=created_h),
                    )

                if active_mode == "fresh_marker":
                    mk = jdirs["job-a-old"] / ".rendering"
                    mk.write_text("busy", encoding="utf-8")
                    set_age(mk, 1.0, NOW)
                elif active_mode == "stale_marker":
                    mk = jdirs["job-a-old"] / "render.lock"
                    mk.write_text("stale", encoding="utf-8")
                    set_age(mk, 8.0, NOW)

                janitor.sweep(conn, cfg, now=NOW)

                old_is_active = active_mode in ("fresh_marker", "cmdline", "unknown_recent")
                if old_is_active:
                    assert jdirs["job-a-old"].exists(), (
                        f"AB14 violation: active job deleted under trigger={trigger}, mode={active_mode}"
                    )
                if trigger == "under_both":
                    assert all(d.exists() for d in jdirs.values()), "AB14: under cap & above disk floor must evict nothing"
                elif trigger == "over_cap":
                    if old_is_active:
                        assert not jdirs["job-b-mid"].exists(), "AB14: next oldest non-active job must be evicted"
                        assert jdirs["job-c-new"].exists(), "AB14: newest job must survive once under cap"
                    else:
                        assert not jdirs["job-a-old"].exists(), "AB14: oldest non-active job must be evicted first"
                        assert jdirs["job-b-mid"].exists() and jdirs["job-c-new"].exists(), (
                            "AB14: eviction must stop once total <= editable_max_gb"
                        )
                elif trigger == "low_disk":
                    assert not jdirs["job-b-mid"].exists() and not jdirs["job-c-new"].exists(), (
                        "AB14: below disk floor must evict non-active editable jobs"
                    )
                    if not old_is_active:
                        assert not jdirs["job-a-old"].exists()
            finally:
                conn.close()
        finally:
            mp.undo()


# ===========================================================================
# AB15 property: clip-job and status editable availability decision table
# ===========================================================================

@seed(20261225)
@settings(max_examples=32, deadline=None, database=None)
@given(
    has_job_id=st.booleans(),
    has_clip_index=st.booleans(),
    job_dir_exists=st.booleans(),
    source_exists=st.booleans(),
    clip_state=st.sampled_from(["ready", "held", "posted", "dropped", "failed"]),
)
def test_ab15_clip_job_and_status_editable_availability_property(
    has_job_id, has_clip_index, job_dir_exists, source_exists, clip_state
):
    from autoclip import appbridge, db

    with tempfile.TemporaryDirectory(prefix="ab15_prop_") as td:
        root = Path(td)
        home = root / "home"
        pk = root / "pk"
        cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
        src = cfg.sources_dir / "src.mp4"
        cfg.sources_dir.mkdir(parents=True, exist_ok=True)
        if source_exists:
            src.write_bytes(b"SRC" * 32)
        if job_dir_exists:
            seed_job_folder(pk, "job-p15", source_path=src)

        conn = db.connect(cfg)
        try:
            cfg.clips_dir.mkdir(parents=True, exist_ok=True)
            cp = cfg.clips_dir / "c15.mp4"
            cp.write_bytes(b"MP4")
            st_map = {"ready": "ready", "held": "ready", "posted": "posted", "dropped": "excluded", "failed": "failed"}
            seed_clip_row(
                conn, cfg, clip_id="c-p15", campaign_id="cr-p15",
                source_path=src, source_sha="sha-p15", clip_path=cp,
                job_id=("job-p15" if has_job_id else None),
                clip_index=(1 if has_clip_index else None),
                status=st_map[clip_state],
                held=(clip_state == "held"),
                record_bot_job=False,
            )
        finally:
            conn.close()

        cj = appbridge.verb_clip_job(cfg, clip_id="c-p15")
        st_res = appbridge.verb_status(cfg, procs=lambda: [], now=NOW)
        assert st_res["ok"] is True
        row = next((c for c in st_res["desk"]["stored_clips"] if c["clip_id"] == "c-p15"), None)
        if clip_state == "posted":
            assert row is None or row["editable"] is False
        else:
            assert row is not None, f"AB15: expected {clip_state} clip in desk.stored_clips"

        if not has_job_id or not has_clip_index:
            assert cj["ok"] is False and cj.get("code") == "no_job"
            if row is not None:
                assert row["editable"] is False
        elif not job_dir_exists or not source_exists:
            assert cj["ok"] is False and cj.get("code") == "job_gone"
            if row is not None:
                assert row["editable"] is False
        else:
            assert cj["ok"] is True and cj["job_id"] == "job-p15" and cj["clip_index"] == 1
            if row is not None:
                want_editable = clip_state in ("ready", "held")
                assert row["editable"] is want_editable, (
                    f"AB15: clip_state={clip_state} -> expected editable={want_editable}, got {row['editable']}"
                )


# ===========================================================================
# AB16 property: use_edit containment and preconditions decision table
# ===========================================================================

@seed(20261225)
@settings(max_examples=28, deadline=None, database=None)
@given(
    scenario=st.sampled_from([
        "no_job",
        "posted",
        "dropped",
        "failed",
        "post_pending",
        "post_unknown",
        "post_published",
        "post_posting",
        "not_edited",
        "outside_rel",
        "outside_abs",
        "missing_file",
        "empty_file",
        "corrupt_file",
        "valid_ready",
        "valid_held",
    ])
)
def test_ab16_use_edit_containment_and_preconditions_property(scenario):
    from autoclip import appbridge, db

    with tempfile.TemporaryDirectory(prefix="ab16_prop_") as td:
        root = Path(td)
        home = root / "home"
        pk = root / "pk"
        cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
        src = cfg.sources_dir / "src.mp4"
        src.parent.mkdir(parents=True, exist_ok=True)
        make_real_mp4(src, duration_s=18, pattern="bars_a")

        outside = root / "escape.mp4"
        make_real_mp4(outside, duration_s=20, pattern="bars_b")

        jid = None if scenario == "no_job" else "job-p16"
        cidx = None if scenario == "no_job" else 1
        if jid is not None:
            out_mp4 = pk / "jobs" / jid / "clips" / "clip_1.mp4"
            if scenario == "outside_rel":
                seed_job_folder(pk, jid, source_path=src, render_path_override="../../../escape.mp4", edited=True)
            elif scenario == "outside_abs":
                seed_job_folder(pk, jid, source_path=src, render_path_override=str(outside), edited=True)
            elif scenario == "missing_file":
                seed_job_folder(pk, jid, source_path=src, render_path_override="clips/nope.mp4", edited=True)
            elif scenario == "empty_file":
                out_mp4.parent.mkdir(parents=True, exist_ok=True)
                out_mp4.write_bytes(b"")
                seed_job_folder(pk, jid, source_path=src, render_file=out_mp4, edited=True)
            elif scenario == "corrupt_file":
                out_mp4.parent.mkdir(parents=True, exist_ok=True)
                out_mp4.write_bytes(b"not-an-mp4" * 30)
                seed_job_folder(pk, jid, source_path=src, render_file=out_mp4, edited=True)
            else:
                make_real_mp4(out_mp4, duration_s=20, pattern="bars_b")
                seed_job_folder(pk, jid, source_path=src, render_file=out_mp4, edited=(scenario != "not_edited"))

        cp = cfg.clips_dir / "c16.mp4"
        make_real_mp4(cp, duration_s=16, pattern="bars_a")
        orig_sha = sha256_file(cp)

        conn = db.connect(cfg)
        try:
            st_map = {"posted": "posted", "dropped": "excluded", "failed": "failed"}
            seed_clip_row(
                conn, cfg, clip_id="c-p16", campaign_id="cr-p16",
                source_path=src, source_sha="sha-p16", clip_path=cp,
                job_id=jid, clip_index=cidx,
                status=st_map.get(scenario, "ready"),
                held=(scenario == "valid_held"),
            )
            if scenario.startswith("post_"):
                ps = scenario.split("_", 1)[1]
                conn.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES (?,?,?,?,?)",
                    ("c-p16", "ig_ed", "instagram", "ik-p16", ps),
                )
                conn.commit()
        finally:
            conn.close()

        res = appbridge.verb_clip_set(cfg, clip_id="c-p16", action="use_edit")
        want_code = {
            "no_job": "no_job",
            "posted": "not_editable",
            "dropped": "not_editable",
            "failed": "not_editable",
            "post_pending": "post_in_progress",
            "post_unknown": "post_in_progress",
            "post_published": "post_in_progress",
            "post_posting": "post_in_progress",
            "not_edited": "not_edited",
            "outside_rel": "invalid_edit_path",
            "outside_abs": "invalid_edit_path",
            "missing_file": "edit_file_missing",
            "empty_file": "edit_file_missing",
            "corrupt_file": "decode_failed",
        }.get(scenario)

        if want_code is None:
            assert res["ok"] is True, f"AB16 valid scenario {scenario} failed: {res!r}"
            assert sha256_file(cp) != orig_sha
        else:
            assert res["ok"] is False and res.get("code") == want_code, (
                f"AB16 scenario {scenario}: expected code={want_code!r}, got {res!r}"
            )
            assert sha256_file(cp) == orig_sha


# ===========================================================================
# AB17 property: use_edit checks, refreshed metadata, and field immutability
# ===========================================================================

@seed(20261225)
@settings(max_examples=18, deadline=None, database=None)
@given(
    outcome=st.sampled_from(["ok", "qc_failed", "compliance_failed", "duplicate_file"]),
    held=st.booleans(),
    has_post_next=st.booleans(),
)
def test_ab17_use_edit_checks_metadata_and_immutability_property(outcome, held, has_post_next):
    from autoclip import appbridge, db, exactcaption

    with tempfile.TemporaryDirectory(prefix="ab17_prop_") as td:
        root = Path(td)
        home = root / "home"
        pk = root / "pk"
        cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
        src = cfg.sources_dir / "src.mp4"
        src.parent.mkdir(parents=True, exist_ok=True)
        make_real_mp4(src, duration_s=18, pattern="bars_a")

        orig_clip = cfg.clips_dir / "c17.mp4"
        make_real_mp4(orig_clip, duration_s=16, pattern="bars_a")
        orig_sha = sha256_file(orig_clip)

        edit_mp4 = pk / "jobs" / "job-p17" / "clips" / "clip_1.mp4"
        if outcome == "compliance_failed":
            make_real_mp4(edit_mp4, width=1920, height=1080, duration_s=22, pattern="bars_b")
        else:
            make_real_mp4(edit_mp4, width=1080, height=1920, duration_s=22, pattern="bars_b")
        edit_sha = sha256_file(edit_mp4)
        seed_job_folder(
            pk, "job-p17", source_path=src, render_file=edit_mp4,
            edited=True, captions_burned=(outcome != "qc_failed"), caption_preset="clean_white",
        )

        conn = db.connect(cfg)
        try:
            seed_clip_row(
                conn, cfg, clip_id="c-p17", campaign_id="cr-p17",
                source_path=src, source_sha="sha-p17", clip_path=orig_clip,
                job_id="job-p17", clip_index=1, duration_s=16.0, phash="1111222233334444",
                caption_text="Immutable caption", exact_caption="Exact text",
                hashtags=["#x", "#y", "#z"], title="Immutable Title",
                held=held, write_evidence=True, write_cover=True,
            )
            if has_post_next:
                db.kv_set(conn, "post_next:ig_ed", "c-p17")
            if outcome == "duplicate_file":
                pclip = cfg.clips_dir / "posted_dup.mp4"
                shutil.copyfile(edit_mp4, pclip)
                seed_clip_row(
                    conn, cfg, clip_id="c-posted-17", campaign_id="cr-p17",
                    source_path=src, source_sha="sha-p17", clip_path=pclip,
                    job_id=None, clip_index=None, status="posted",
                    duration_s=22.0, phash="0000000000000000",
                )
                rj = json.loads(conn.execute("SELECT json FROM clips WHERE id=?", ("c-posted-17",)).fetchone()[0])
                rj["clip_sha256"] = edit_sha
                conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(rj), "c-posted-17"))
                conn.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    ("c-posted-17", "ig_ed", "instagram", "ik-p17-dup", "published", "https://instagram.com/reel/d", NOW.isoformat()),
                )
            conn.commit()
        finally:
            conn.close()

        cover = orig_clip.with_suffix(".cover.jpg")
        res = appbridge.verb_clip_set(cfg, clip_id="c-p17", action="use_edit")

        conn = db.connect(cfg)
        try:
            rec = db.get_clip(conn, "c-p17")
            if outcome == "ok":
                assert res["ok"] is True, f"AB17 ok failed: {res!r}"
                assert sha256_file(orig_clip) == edit_sha
                assert not cover.exists()
                assert rec.duration_s == pytest.approx(22.0, abs=1.0)
                assert rec.phash != "1111222233334444"
            else:
                assert res["ok"] is False and res.get("code") == outcome, f"AB17 {outcome}: {res!r}"
                assert sha256_file(orig_clip) == orig_sha
                assert cover.exists()
                assert rec.duration_s == pytest.approx(16.0)
                assert rec.phash == "1111222233334444"

            # Immutable fields under BOTH pass and fail
            assert rec.caption_text == "Immutable caption"
            assert exactcaption.get(conn, "c-p17") == ("Exact text", "Immutable Title")
            assert rec.hashtags == ["#x", "#y", "#z"]
            assert rec.title == "Immutable Title"
            assert rec.campaign_id == "cr-p17"
            assert (db.kv_get(conn, "clip_hold:c-p17") is not None) is held
            assert conn.execute("SELECT status FROM clips WHERE id=?", ("c-p17",)).fetchone()[0] == ("excluded" if held else "ready")
            if has_post_next:
                assert db.kv_get(conn, "post_next:ig_ed") == "c-p17"
        finally:
            conn.close()


# ===========================================================================
# AB18 property: atomic replacement and file_in_use rollback/temp cleanup
# ===========================================================================

@seed(20261225)
@settings(max_examples=16, deadline=None, database=None)
@given(
    fault=st.sampled_from(["none", "perm", "win5", "win32", "win33"]),
    held=st.booleans(),
)
def test_ab18_use_edit_atomic_replace_and_file_in_use_rollback_property(fault, held):
    from autoclip import appbridge, db

    with tempfile.TemporaryDirectory(prefix="ab18_prop_") as td:
        root = Path(td)
        home = root / "home"
        pk = root / "pk"
        cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
        src = cfg.sources_dir / "src.mp4"
        src.parent.mkdir(parents=True, exist_ok=True)
        make_real_mp4(src, duration_s=18, pattern="bars_a")

        orig_clip = cfg.clips_dir / "c18.mp4"
        make_real_mp4(orig_clip, duration_s=16, pattern="bars_a")
        orig_sha = sha256_file(orig_clip)

        edit_mp4 = pk / "jobs" / "job-p18" / "clips" / "clip_1.mp4"
        make_real_mp4(edit_mp4, duration_s=22, pattern="bars_b")
        edit_sha = sha256_file(edit_mp4)
        seed_job_folder(pk, "job-p18", source_path=src, render_file=edit_mp4, edited=True)

        conn = db.connect(cfg)
        try:
            seed_clip_row(
                conn, cfg, clip_id="c-p18", campaign_id="cr-p18",
                source_path=src, source_sha="sha-p18", clip_path=orig_clip,
                job_id="job-p18", clip_index=1, duration_s=16.0, phash="9999888877776666",
                held=held,
            )
        finally:
            conn.close()

        before_files = set(p.name for p in cfg.clips_dir.iterdir())
        real_replace = os.replace
        mp = pytest.MonkeyPatch()
        try:
            if fault != "none":
                def _fail_replace(a, b):
                    if Path(b).resolve() == orig_clip.resolve():
                        if fault == "perm":
                            raise PermissionError(errno.EACCES, "locked")
                        e = OSError(errno.EACCES, "sharing violation")
                        e.winerror = {"win5": 5, "win32": 32, "win33": 33}[fault]
                        raise e
                    return real_replace(a, b)
                mp.setattr(os, "replace", _fail_replace)

            res = appbridge.verb_clip_set(cfg, clip_id="c-p18", action="use_edit")
        finally:
            mp.undo()

        assert set(p.name for p in cfg.clips_dir.iterdir()) == before_files, "AB18: leftover sibling temp file"
        conn = db.connect(cfg)
        try:
            rec = db.get_clip(conn, "c-p18")
            if fault == "none":
                assert res["ok"] is True
                assert sha256_file(orig_clip) == edit_sha
                assert rec.duration_s == pytest.approx(22.0, abs=1.0)
            else:
                assert res["ok"] is False and res.get("code") == "file_in_use"
                assert sha256_file(orig_clip) == orig_sha
                assert rec.duration_s == pytest.approx(16.0)
                assert rec.phash == "9999888877776666"
        finally:
            conn.close()


# ===========================================================================
# AB19 property: idempotency of repeated use_edit calls
# ===========================================================================

@seed(20261225)
@settings(max_examples=12, deadline=None, database=None)
@given(
    repeats=st.integers(min_value=2, max_value=4),
    held=st.booleans(),
)
def test_ab19_use_edit_idempotency_property(repeats, held):
    from autoclip import appbridge, db

    with tempfile.TemporaryDirectory(prefix="ab19_prop_") as td:
        root = Path(td)
        home = root / "home"
        pk = root / "pk"
        cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
        src = cfg.sources_dir / "src.mp4"
        src.parent.mkdir(parents=True, exist_ok=True)
        make_real_mp4(src, duration_s=18, pattern="bars_a")

        orig_clip = cfg.clips_dir / "c19.mp4"
        make_real_mp4(orig_clip, duration_s=16, pattern="bars_a")
        edit_mp4 = pk / "jobs" / "job-p19" / "clips" / "clip_1.mp4"
        make_real_mp4(edit_mp4, duration_s=22, pattern="bars_b")
        edit_sha = sha256_file(edit_mp4)
        seed_job_folder(pk, "job-p19", source_path=src, render_file=edit_mp4, edited=True)

        conn = db.connect(cfg)
        try:
            seed_clip_row(
                conn, cfg, clip_id="c-p19", campaign_id="cr-p19",
                source_path=src, source_sha="sha-p19", clip_path=orig_clip,
                job_id="job-p19", clip_index=1, duration_s=16.0, held=held,
            )
        finally:
            conn.close()

        first_phash = None
        for idx in range(repeats):
            res = appbridge.verb_clip_set(cfg, clip_id="c-p19", action="use_edit")
            assert res["ok"] is True, f"AB19 repeat {idx+1}/{repeats} failed: {res!r}"
            assert sha256_file(orig_clip) == edit_sha
            conn = db.connect(cfg)
            try:
                rec = db.get_clip(conn, "c-p19")
                if first_phash is None:
                    first_phash = rec.phash
                else:
                    assert rec.phash == first_phash
                assert (db.kv_get(conn, "clip_hold:c-p19") is not None) is held
            finally:
                conn.close()


# ===========================================================================
# AB20 property: unowned folder NEVER deleted, NEVER counted, video NEVER deleted
# ===========================================================================

@seed(20261225)
@settings(max_examples=36, deadline=None, database=None)
@given(
    ownership=st.sampled_from(["unowned", "bot_jobs", "clips_col", "clips_json"]),
    keep_editable=st.booleans(),
    over_cap=st.booleans(),
    low_disk=st.booleans(),
    age_h=st.sampled_from([2.0, 30.0]),
)
def test_ab20_unowned_folder_never_deleted_counted_or_evicted_property(
    ownership, keep_editable, over_cap, low_disk, age_h
):
    from autoclip import db, janitor

    with tempfile.TemporaryDirectory(prefix="ab20_prop_") as td:
        root = Path(td)
        home = root / "home"
        pk = root / "pk"

        # Cap = 150 KB when testing cap accounting (small bot job is 60 KB < 150 KB; target folder is 400 KB > 150 KB)
        cap_gb = 0.00015 if over_cap else 20.0
        free_gb = 1.0 if low_disk else 500.0
        min_free = 50.0 if low_disk else 10.0

        cfg = seed_home(
            home, publikclip_home=pk, keep_editable=keep_editable,
            editable_max_gb=cap_gb, min_free_gb=min_free, job_retention_h=24.0,
        )
        mp = pytest.MonkeyPatch()
        try:
            mp.setattr(shutil, "disk_usage", FakeDisk(free_gb=free_gb))
            mp.setattr(janitor, "_list_active_cmdlines", lambda: [])

            conn = db.connect(cfg)
            try:
                cfg.sources_dir.mkdir(parents=True, exist_ok=True)
                cfg.clips_dir.mkdir(parents=True, exist_ok=True)

                # Target folder (400 KB payload + 100 KB source video)
                t_src = cfg.sources_dir / "target_vid.mp4"
                t_src.write_bytes(b"T" * 100_000)
                set_age(t_src, 72.0, NOW)
                t_dir = seed_job_folder(pk, "job-target", source_path=t_src, payload_bytes=400_000, age_hours=age_h, now=NOW)

                if ownership == "bot_jobs":
                    db.record_bot_job(conn, "job-target")
                elif ownership == "clips_col":
                    tcp = cfg.clips_dir / "ct.mp4"
                    tcp.write_bytes(b"C" * 256)
                    seed_clip_row(
                        conn, cfg, clip_id="c-t", campaign_id="cr-p20",
                        source_path=t_src, source_sha="sha-t", clip_path=tcp,
                        job_id="job-target", clip_index=1, status="excluded",
                        created_at=NOW - timedelta(hours=72), record_bot_job=False,
                    )
                elif ownership == "clips_json":
                    tcp = cfg.clips_dir / "ct.mp4"
                    tcp.write_bytes(b"C" * 256)
                    seed_clip_row(
                        conn, cfg, clip_id="c-t", campaign_id="cr-p20",
                        source_path=t_src, source_sha="sha-t", clip_path=tcp,
                        job_id=None, clip_index=None, status="excluded",
                        created_at=NOW - timedelta(hours=72), record_bot_job=False,
                    )
                    rj = json.loads(conn.execute("SELECT json FROM clips WHERE id=?", ("c-t",)).fetchone()[0])
                    rj["job_id"] = "job-target"
                    conn.execute("UPDATE clips SET json=?, job_id=NULL WHERE id=?", (json.dumps(rj), "c-t"))

                # Companion small bot-owned ready job (30 KB + 30 KB source = 60 KB < 150 KB cap)
                b_src = cfg.sources_dir / "bot_small.mp4"
                b_src.write_bytes(b"B" * 30_000)
                set_age(b_src, 72.0, NOW)
                b_dir = seed_job_folder(pk, "job-bot-small", source_path=b_src, payload_bytes=30_000, age_hours=10.0, now=NOW)
                bcp = cfg.clips_dir / "cb.mp4"
                bcp.write_bytes(b"C" * 256)
                seed_clip_row(
                    conn, cfg, clip_id="c-b", campaign_id="cr-p20",
                    source_path=b_src, source_sha="sha-b", clip_path=bcp,
                    job_id="job-bot-small", clip_index=1, status="ready",
                    created_at=NOW - timedelta(hours=10), record_bot_job=True,
                )
                conn.commit()

                janitor.sweep(conn, cfg, now=NOW)

                if ownership == "unowned":
                    assert t_dir.exists(), (
                        f"AB20 CRITICAL VIOLATION: unowned folder deleted "
                        f"(keep_editable={keep_editable}, over_cap={over_cap}, low_disk={low_disk}, age_h={age_h})"
                    )
                    assert t_src.exists(), (
                        f"AB20 CRITICAL VIOLATION: unowned folder's source video deleted "
                        f"(keep_editable={keep_editable}, over_cap={over_cap}, low_disk={low_disk}, age_h={age_h})"
                    )
                    if keep_editable and not low_disk:
                        assert b_dir.exists(), (
                            "AB20 CRITICAL VIOLATION: unowned folder was counted toward editable_max_gb, "
                            "evicting an under-cap bot-owned job"
                        )
                elif ownership in ("clips_col", "clips_json"):
                    # Spent dropped bot-owned clip past 1h grace (age_h >= 2h):
                    # when keep_editable=True -> deleted; when keep_editable=False -> deleted iff age_h >= 24h
                    should_delete = True if keep_editable else (age_h >= 24.0)
                    assert (not t_dir.exists()) is should_delete, (
                        f"AB20 ownership={ownership}, keep_editable={keep_editable}, age_h={age_h}: "
                        f"expected deleted={should_delete}, got exists={t_dir.exists()}"
                    )
                elif ownership == "bot_jobs":
                    # Clip-less bot_jobs row waits job_retention_h (24h)
                    should_delete = age_h >= 24.0
                    assert (not t_dir.exists()) is should_delete, (
                        f"AB20/AB13 clip-less bot_jobs age_h={age_h}: "
                        f"expected deleted={should_delete}, got exists={t_dir.exists()}"
                    )
            finally:
                conn.close()
        finally:
            mp.undo()
