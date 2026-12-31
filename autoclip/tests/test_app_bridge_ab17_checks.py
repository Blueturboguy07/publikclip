"""AB17 exhaustive pre-replacement check tests (written strictly from docs/INVARIANTS.md).

Covers qc_failed, compliance_failed, duplicate_phash, and duplicate_file across:
- multi-platform campaigns with an earlier post on any single platform, in every order;
- no campaign (missing campaign row / empty campaign_id) with and without best_platform;
- post statuses: published, unknown, lost, pending count; others (failed, failed_safe, rejected, cancelled) do not;
- clip's own earlier row / non-blocking post never counts against itself;
- similar picture from another source vs same source with and without overlapping segments (matching loop.scan_clips);
- Hypothesis property test comparing use_edit directly against the picker's own decision across platforms,
  orders, posted platform, post status, source identity, and segment overlap;
- file bytes, DB row, and <clip>.evidence.json verified unchanged after every refusal.
"""
from __future__ import annotations

import atexit
import dataclasses
import itertools
import json
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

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


_MP4_CACHE_DIR: Path | None = None
_MP4_CACHE: dict[tuple, Path] = {}


def _cached_mp4(dest: Path, *, duration_s: int = 20, width: int = 360, height: int = 640, pattern: str = "bars_a") -> Path:
    global _MP4_CACHE_DIR
    key = (duration_s, width, height, pattern)
    if key not in _MP4_CACHE:
        if _MP4_CACHE_DIR is None:
            _MP4_CACHE_DIR = Path(tempfile.mkdtemp(prefix="ab17_mp4_cache_"))
            atexit.register(shutil.rmtree, _MP4_CACHE_DIR, True)
        src = _MP4_CACHE_DIR / f"v_{duration_s}_{width}x{height}_{pattern}.mp4"
        make_real_mp4(src, duration_s=duration_s, width=width, height=height, pattern=pattern)
        _MP4_CACHE[key] = src
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_MP4_CACHE[key], dest)
    return dest

ALL_PLATFORMS = ("instagram", "youtube", "tiktok")
SEG_A = [{"start": 100.0, "end": 140.0}]          # 40s
SEG_OVERLAP = [{"start": 110.0, "end": 150.0}]    # 30s overlap / 40s = 0.75 > 0.2
SEG_DISJOINT = [{"start": 250.0, "end": 290.0}]   # 0s overlap <= 0.2


def _snapshot_state(conn, clip_id: str, clip_path: Path, ev_path: Path) -> tuple:
    row = conn.execute(
        "SELECT id, campaign_id, source_sha256, path, status, score, job_id, clip_index, json "
        "FROM clips WHERE id=?",
        (clip_id,),
    ).fetchone()
    assert row is not None
    ev_bytes = ev_path.read_bytes() if ev_path.is_file() else None
    return (sha256_file(clip_path), tuple(row), ev_bytes)


def _seed_campaign_with_platforms(conn, campaign_id: str, platforms: list[str], **over) -> None:
    from autoclip import db

    camp = make_campaign(
        id=campaign_id,
        platforms=list(platforms),
        cpm_by_platform={p: 4.0 for p in platforms},
        ends_at="2027-06-01T00:00:00+00:00",
        required_tags=[],
        required_mentions=[],
        **over,
    )
    db.save_campaign(conn, camp, status="joined")


def _insert_post(conn, *, clip_id: str, platform: str, status: str, ik: str) -> None:
    conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            clip_id,
            f"acct_{platform}",
            platform,
            ik,
            status,
            f"https://example.com/{platform}/{ik}",
            NOW.isoformat(),
        ),
    )


def _set_clip_segments_and_phash(conn, clip_id: str, *, phash: str | None = None, segments: list[dict] | None = None) -> None:
    row = conn.execute("SELECT json FROM clips WHERE id=?", (clip_id,)).fetchone()
    data = json.loads(row[0])
    if phash is not None:
        data["phash"] = phash
    if segments is not None:
        data["segments"] = segments
    conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(data), clip_id))


def _set_clip_best_platform_and_campaign(conn, clip_id: str, *, campaign_id: str, best_platform: str | None) -> None:
    row = conn.execute("SELECT json FROM clips WHERE id=?", (clip_id,)).fetchone()
    data = json.loads(row[0])
    data["campaign_id"] = campaign_id
    data["best_platform"] = best_platform
    conn.execute(
        "UPDATE clips SET campaign_id=?, json=? WHERE id=?",
        (campaign_id, json.dumps(data), clip_id),
    )


def _picker_refuses_phash(conn, cfg, *, clip_id: str, target_platforms: list[str], new_phash: str, new_duration: float) -> bool:
    """Ask the bot's own picker (loop.scan_clips, mark=False) whether it would refuse this clip as a
    phash duplicate on ANY platform in target_platforms. Restores the DB rows afterward."""
    from autoclip import loop as loop_mod

    orig_row = conn.execute("SELECT campaign_id, status, json FROM clips WHERE id=?", (clip_id,)).fetchone()
    assert orig_row is not None
    orig_camp_id, orig_status, orig_json = orig_row[0], orig_row[1], orig_row[2]
    temp_camp_id = "__picker_probe_camp__"
    need_temp_camp = not orig_camp_id or conn.execute("SELECT 1 FROM campaigns WHERE id=?", (orig_camp_id,)).fetchone() is None

    cand_data = json.loads(orig_json)
    cand_data["phash"] = new_phash
    cand_data["duration_s"] = new_duration
    if not cand_data.get("originality"):
        cand_data["originality"] = ["context_card"]
    if need_temp_camp:
        _seed_campaign_with_platforms(conn, temp_camp_id, list(dict.fromkeys(target_platforms)))
        cand_data["campaign_id"] = temp_camp_id
        conn.execute(
            "UPDATE clips SET campaign_id=?, status='ready', json=? WHERE id=?",
            (temp_camp_id, json.dumps(cand_data), clip_id),
        )
    else:
        conn.execute("UPDATE clips SET status='ready', json=? WHERE id=?", (json.dumps(cand_data), clip_id))
    try:
        for plat in dict.fromkeys(target_platforms):
            acct = dataclasses.replace(
                cfg.accounts[0],
                id=f"picker_{plat}",
                platform=plat,
                handle=f"h_{plat}",
                posting=True,
                active=True,
            )
            _cands, stats = loop_mod.scan_clips(conn, acct, NOW, None, {plat}, mark=False)
            if stats.get("duplicate", 0) > 0:
                return True
        return False
    finally:
        conn.execute(
            "UPDATE clips SET campaign_id=?, status=?, json=? WHERE id=?",
            (orig_camp_id, orig_status, orig_json, clip_id),
        )
        if need_temp_camp:
            conn.execute("DELETE FROM campaigns WHERE id=?", (temp_camp_id,))


@pytest.mark.parametrize(
    "platforms,posted_platform",
    [
        (perm, posted)
        for perm in itertools.permutations(ALL_PLATFORMS)
        for posted in ALL_PLATFORMS
    ],
)
def test_ab17_duplicate_phash_every_platform_order_in_multi_platform_campaign(tmp_path, platforms, posted_platform):
    """AB17: campaign with 3 platforms in every order and an earlier post on just one of them
    must refuse use_edit with duplicate_phash and leave file, row, and evidence unchanged."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

    src_posted = cfg.sources_dir / "src_posted.mp4"
    src_edit = cfg.sources_dir / "src_edit.mp4"
    src_posted.parent.mkdir(parents=True, exist_ok=True)
    _cached_mp4(src_posted, duration_s=18, pattern="bars_a")
    _cached_mp4(src_edit, duration_s=19, pattern="bars_a")

    posted_mp4 = cfg.clips_dir / "c-posted.mp4"
    _cached_mp4(posted_mp4, duration_s=20, pattern="bars_d")
    info_p, err_p = appbridge._probe_and_hash_video(posted_mp4)
    assert err_p is None and info_p and info_p.get("phash")

    orig_clip = cfg.clips_dir / "c-target.mp4"
    _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")

    # Distinct file sha256 (duration 22 vs 20) with identical visual pattern bars_d
    edit_mp4 = pk / "jobs" / "job-ord" / "clips" / "clip_1.mp4"
    _cached_mp4(edit_mp4, duration_s=22, pattern="bars_d")
    assert sha256_file(edit_mp4) != sha256_file(posted_mp4)
    seed_job_folder(pk, "job-ord", source_path=src_edit, render_file=edit_mp4, edited=True)

    # Pick a best_platform that differs from posted_platform so checking only best_platform would miss it
    other_best = next(p for p in platforms if p != posted_platform)

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-posted", campaign_id="cr-other",
            source_path=src_posted, source_sha="sha-src-posted", clip_path=posted_mp4,
            job_id=None, clip_index=None, status="posted", duration_s=20.0, phash=info_p["phash"],
            write_evidence=False,
        )
        _insert_post(conn, clip_id="c-posted", platform=posted_platform, status="published", ik="ik-ord")

        seed_clip_row(
            conn, cfg, clip_id="c-target", campaign_id="cr-multi",
            source_path=src_edit, source_sha="sha-src-edit", clip_path=orig_clip,
            job_id="job-ord", clip_index=1, duration_s=16.0, phash="1111111111111111",
            write_evidence=True,
        )
        _seed_campaign_with_platforms(conn, "cr-multi", list(platforms))
        _set_clip_best_platform_and_campaign(conn, "c-target", campaign_id="cr-multi", best_platform=other_best)
        conn.commit()

        ev_path = orig_clip.with_suffix(".evidence.json")
        before = _snapshot_state(conn, "c-target", orig_clip, ev_path)
    finally:
        conn.close()

    res = appbridge.verb_clip_set(cfg, clip_id="c-target", action="use_edit")
    assert res["ok"] is False and res.get("code") == "duplicate_phash", (
        f"AB17: platforms={platforms}, posted={posted_platform}, best={other_best} -> {res!r}"
    )

    conn = db.connect(cfg)
    try:
        after = _snapshot_state(conn, "c-target", orig_clip, orig_clip.with_suffix(".evidence.json"))
    finally:
        conn.close()
    assert after == before, "AB17: refused edit must leave file, DB row, and evidence unchanged"


@pytest.mark.parametrize(
    "best_platform,posted_platform,expect_refuse",
    [
        ("instagram", "instagram", True),
        ("youtube", "youtube", True),
        ("tiktok", "tiktok", True),
        ("instagram", "youtube", False),
        ("youtube", "tiktok", False),
        (None, "instagram", True),
        (None, "youtube", True),
        (None, "tiktok", True),
        ("", "tiktok", True),
    ],
)
def test_ab17_duplicate_phash_no_campaign_with_and_without_best_platform(
    tmp_path, best_platform, posted_platform, expect_refuse
):
    """AB17: with no campaign row, use_edit checks best_platform when set, or all 3 platforms when unset."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

    src_posted = cfg.sources_dir / "src_p.mp4"
    src_edit = cfg.sources_dir / "src_e.mp4"
    src_posted.parent.mkdir(parents=True, exist_ok=True)
    _cached_mp4(src_posted, duration_s=18, pattern="bars_a")
    _cached_mp4(src_edit, duration_s=19, pattern="bars_a")

    posted_mp4 = cfg.clips_dir / "c-posted.mp4"
    _cached_mp4(posted_mp4, duration_s=20, pattern="bars_d")
    info_p, err_p = appbridge._probe_and_hash_video(posted_mp4)
    assert err_p is None and info_p

    orig_clip = cfg.clips_dir / "c-nocamp.mp4"
    _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")
    edit_mp4 = pk / "jobs" / "job-nc" / "clips" / "clip_1.mp4"
    _cached_mp4(edit_mp4, duration_s=22, pattern="bars_d")
    seed_job_folder(pk, "job-nc", source_path=src_edit, render_file=edit_mp4, edited=True)

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-posted", campaign_id="cr-p",
            source_path=src_posted, source_sha="sha-p", clip_path=posted_mp4,
            job_id=None, clip_index=None, status="posted", duration_s=20.0, phash=info_p["phash"],
            write_evidence=False,
        )
        _insert_post(conn, clip_id="c-posted", platform=posted_platform, status="published", ik="ik-nc")

        seed_clip_row(
            conn, cfg, clip_id="c-nocamp", campaign_id="cr-missing",
            source_path=src_edit, source_sha="sha-e", clip_path=orig_clip,
            job_id="job-nc", clip_index=1, duration_s=16.0, phash="1111111111111111",
            write_evidence=True,
        )
        # Remove the campaign row so camp is None
        conn.execute("DELETE FROM campaigns WHERE id='cr-missing'")
        _set_clip_best_platform_and_campaign(conn, "c-nocamp", campaign_id="", best_platform=best_platform)
        conn.commit()
        before = _snapshot_state(conn, "c-nocamp", orig_clip, orig_clip.with_suffix(".evidence.json"))
    finally:
        conn.close()

    res = appbridge.verb_clip_set(cfg, clip_id="c-nocamp", action="use_edit")
    if expect_refuse:
        assert res["ok"] is False and res.get("code") == "duplicate_phash", res
        conn = db.connect(cfg)
        try:
            assert _snapshot_state(conn, "c-nocamp", orig_clip, orig_clip.with_suffix(".evidence.json")) == before
        finally:
            conn.close()
    else:
        assert res["ok"] is True, res


@pytest.mark.parametrize("post_status,should_block", [
    ("published", True),
    ("unknown", True),
    ("pending", True),
    ("failed", False),
    ("failed_safe", False),
    ("rejected", False),
    ("cancelled", False),
    ("lost", True),
])
@pytest.mark.parametrize("dup_kind", ["duplicate_phash", "duplicate_file"])
def test_ab17_post_statuses_blocking_vs_nonblocking(tmp_path, post_status, should_block, dup_kind):
    """AB17: posts with status published, unknown, and pending count for duplicate_phash and duplicate_file;
    other statuses do not."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

    src_p = cfg.sources_dir / "src_p.mp4"
    src_e = cfg.sources_dir / "src_e.mp4"
    src_p.parent.mkdir(parents=True, exist_ok=True)
    _cached_mp4(src_p, duration_s=18, pattern="bars_a")
    _cached_mp4(src_e, duration_s=19, pattern="bars_a")

    posted_mp4 = cfg.clips_dir / "c-other.mp4"
    _cached_mp4(posted_mp4, duration_s=20, pattern="bars_d")
    info_p, err_p = appbridge._probe_and_hash_video(posted_mp4)
    assert err_p is None and info_p

    orig_clip = cfg.clips_dir / "c-mine.mp4"
    _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")
    edit_mp4 = pk / "jobs" / "job-st" / "clips" / "clip_1.mp4"
    if dup_kind == "duplicate_file":
        edit_mp4.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(posted_mp4, edit_mp4)
    else:
        _cached_mp4(edit_mp4, duration_s=22, pattern="bars_d")
    seed_job_folder(pk, "job-st", source_path=src_e, render_file=edit_mp4, edited=True)

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-other", campaign_id="cr-st",
            source_path=src_p, source_sha="sha-other", clip_path=posted_mp4,
            job_id=None, clip_index=None, status="posted", duration_s=20.0, phash=info_p["phash"],
            write_evidence=False,
        )
        _insert_post(conn, clip_id="c-other", platform="youtube", status=post_status, ik=f"ik-{post_status}")

        seed_clip_row(
            conn, cfg, clip_id="c-mine", campaign_id="cr-st",
            source_path=src_e, source_sha="sha-mine", clip_path=orig_clip,
            job_id="job-st", clip_index=1, duration_s=16.0, phash="1111111111111111",
            write_evidence=True,
        )
        _seed_campaign_with_platforms(conn, "cr-st", ["instagram", "youtube", "tiktok"])
        conn.commit()
        before = _snapshot_state(conn, "c-mine", orig_clip, orig_clip.with_suffix(".evidence.json"))
    finally:
        conn.close()

    res = appbridge.verb_clip_set(cfg, clip_id="c-mine", action="use_edit")
    if should_block:
        assert res["ok"] is False and res.get("code") == dup_kind, (
            f"AB17: status={post_status}, kind={dup_kind} -> expected {dup_kind}, got {res!r}"
        )
        conn = db.connect(cfg)
        try:
            assert _snapshot_state(conn, "c-mine", orig_clip, orig_clip.with_suffix(".evidence.json")) == before
        finally:
            conn.close()
    else:
        assert res["ok"] is True, (
            f"AB17: non-blocking status={post_status}, kind={dup_kind} must not block use_edit, got {res!r}"
        )


@pytest.mark.parametrize("own_post_status", ["failed", "failed_safe", "rejected", "lost"])
def test_ab17_clip_own_earlier_entry_never_counts_against_itself(tmp_path, own_post_status):
    """AB17/AB19: the clip's own row (same sha256/phash) and its own earlier non-blocking post rows
    (including failed, failed_safe, rejected, and lost) never count against itself."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

    src = cfg.sources_dir / "src.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    _cached_mp4(src, duration_s=18, pattern="bars_a")

    orig_clip = cfg.clips_dir / "c-self.mp4"
    _cached_mp4(orig_clip, duration_s=20, pattern="bars_d")
    info_s, err_s = appbridge._probe_and_hash_video(orig_clip)
    assert err_s is None and info_s

    # Identical bytes AND identical phash to the clip's own existing file
    edit_mp4 = pk / "jobs" / "job-self" / "clips" / "clip_1.mp4"
    edit_mp4.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(orig_clip, edit_mp4)
    seed_job_folder(pk, "job-self", source_path=src, render_file=edit_mp4, edited=True)

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-self", campaign_id="cr-self",
            source_path=src, source_sha="sha-self", clip_path=orig_clip,
            job_id="job-self", clip_index=1, duration_s=20.0, phash=info_s["phash"],
            write_evidence=True,
        )
        _seed_campaign_with_platforms(conn, "cr-self", ["instagram", "youtube", "tiktok"])
        # Seed clip's own earlier post row on a target platform
        _insert_post(conn, clip_id="c-self", platform="instagram", status=own_post_status, ik=f"ik-self-{own_post_status}")
        conn.commit()
    finally:
        conn.close()

    res = appbridge.verb_clip_set(cfg, clip_id="c-self", action="use_edit")
    assert res["ok"] is True, f"AB17/AB19: clip's own earlier entry tripped duplicate check: {res!r}"


@pytest.mark.parametrize(
    "same_source,posted_segs,edit_segs,expect_refuse",
    [
        (False, SEG_A, SEG_DISJOINT, True),      # another source, disjoint segments -> refused
        (False, SEG_A, SEG_OVERLAP, True),       # another source, overlapping segments -> refused
        (True, SEG_A, SEG_OVERLAP, True),        # same source, overlapping segments -> refused
        (True, SEG_A, SEG_DISJOINT, False),      # same source, disjoint segments -> allowed (M2)
        (True, SEG_A, [], True),                 # same source, missing edit segments -> refused (M2)
        (True, [], SEG_DISJOINT, True),          # same source, missing posted segments -> refused (M2)
    ],
)
def test_ab17_same_source_vs_other_source_segments_matches_picker(
    tmp_path, same_source, posted_segs, edit_segs, expect_refuse
):
    """AB17 + M2: similar picture from another source or same source with overlapping/missing segments
    is refused (duplicate_phash), while same source with disjoint segments is accepted, matching the picker."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

    src_a = cfg.sources_dir / "src_a.mp4"
    src_b = cfg.sources_dir / "src_b.mp4"
    src_a.parent.mkdir(parents=True, exist_ok=True)
    _cached_mp4(src_a, duration_s=18, pattern="bars_a")
    _cached_mp4(src_b, duration_s=19, pattern="bars_a")

    posted_mp4 = cfg.clips_dir / "c-posted-seg.mp4"
    _cached_mp4(posted_mp4, duration_s=20, pattern="bars_d")
    info_p, err_p = appbridge._probe_and_hash_video(posted_mp4)
    assert err_p is None and info_p

    orig_clip = cfg.clips_dir / "c-edit-seg.mp4"
    _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")

    edit_mp4 = pk / "jobs" / "job-seg" / "clips" / "clip_1.mp4"
    _cached_mp4(edit_mp4, duration_s=22, pattern="bars_d")
    info_e, err_e = appbridge._probe_and_hash_video(edit_mp4)
    assert err_e is None and info_e
    seed_job_folder(pk, "job-seg", source_path=src_a, render_file=edit_mp4, edited=True)

    posted_sha = "sha-shared" if same_source else "sha-other-src"
    edit_sha = "sha-shared"

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-posted-seg", campaign_id="cr-seg",
            source_path=src_a if same_source else src_b, source_sha=posted_sha,
            clip_path=posted_mp4, job_id=None, clip_index=None, status="posted",
            duration_s=20.0, phash=info_p["phash"], write_evidence=False,
        )
        _set_clip_segments_and_phash(conn, "c-posted-seg", segments=posted_segs)
        _insert_post(conn, clip_id="c-posted-seg", platform="youtube", status="published", ik="ik-seg")

        seed_clip_row(
            conn, cfg, clip_id="c-edit-seg", campaign_id="cr-seg",
            source_path=src_a, source_sha=edit_sha, clip_path=orig_clip,
            job_id="job-seg", clip_index=1, duration_s=16.0, phash="1111111111111111",
            write_evidence=True,
        )
        _seed_campaign_with_platforms(conn, "cr-seg", ["instagram", "youtube", "tiktok"])
        _set_clip_segments_and_phash(conn, "c-edit-seg", segments=edit_segs)
        conn.commit()

        picker_refuses = _picker_refuses_phash(
            conn, cfg,
            clip_id="c-edit-seg",
            target_platforms=["instagram", "youtube", "tiktok"],
            new_phash=info_e["phash"],
            new_duration=info_e["duration_s"],
        )
        assert picker_refuses is expect_refuse, (
            f"Picker M2 baseline mismatch: same_source={same_source}, posted={posted_segs}, edit={edit_segs}"
        )
        before = _snapshot_state(conn, "c-edit-seg", orig_clip, orig_clip.with_suffix(".evidence.json"))
    finally:
        conn.close()

    res = appbridge.verb_clip_set(cfg, clip_id="c-edit-seg", action="use_edit")
    if expect_refuse:
        assert res["ok"] is False and res.get("code") == "duplicate_phash", res
        conn = db.connect(cfg)
        try:
            assert _snapshot_state(conn, "c-edit-seg", orig_clip, orig_clip.with_suffix(".evidence.json")) == before
        finally:
            conn.close()
    else:
        assert res["ok"] is True, (
            f"AB17/M2: same-source disjoint segments allowed by picker must be accepted by use_edit, got {res!r}"
        )


@pytest.mark.parametrize(
    "has_campaign,platforms,best_platform,posted_platform",
    [
        (True, list(perm), next(x for x in perm if x != posted), posted)
        for perm in itertools.permutations(ALL_PLATFORMS)
        for posted in ALL_PLATFORMS
    ] + [
        (False, [], "instagram", "instagram"),
        (False, [], "youtube", "youtube"),
        (False, [], "tiktok", "tiktok"),
        (False, [], "instagram", "youtube"),
        (False, [], None, "instagram"),
        (False, [], None, "tiktok"),
    ],
)
def test_ab17_duplicate_file_every_platform_order_and_no_campaign(
    tmp_path, has_campaign, platforms, best_platform, posted_platform
):
    """AB17: byte-identical clip already posted on any platform (even a different platform than
    best_platform, or with no campaign) is refused with duplicate_file and leaves state unchanged."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

    src_p = cfg.sources_dir / "src_p.mp4"
    src_e = cfg.sources_dir / "src_e.mp4"
    src_p.parent.mkdir(parents=True, exist_ok=True)
    _cached_mp4(src_p, duration_s=18, pattern="bars_a")
    _cached_mp4(src_e, duration_s=19, pattern="bars_a")

    posted_mp4 = cfg.clips_dir / "c-posted-f.mp4"
    _cached_mp4(posted_mp4, duration_s=20, pattern="bars_c")
    info_p, err_p = appbridge._probe_and_hash_video(posted_mp4)
    assert err_p is None and info_p

    orig_clip = cfg.clips_dir / "c-df.mp4"
    _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")
    edit_mp4 = pk / "jobs" / "job-df" / "clips" / "clip_1.mp4"
    edit_mp4.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(posted_mp4, edit_mp4)
    seed_job_folder(pk, "job-df", source_path=src_e, render_file=edit_mp4, edited=True)

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-posted-f", campaign_id="cr-p",
            source_path=src_p, source_sha="sha-p", clip_path=posted_mp4,
            job_id=None, clip_index=None, status="posted", duration_s=20.0, phash=info_p["phash"],
            write_evidence=False,
        )
        _insert_post(conn, clip_id="c-posted-f", platform=posted_platform, status="published", ik="ik-df")

        seed_clip_row(
            conn, cfg, clip_id="c-df", campaign_id="cr-df",
            source_path=src_e, source_sha="sha-e", clip_path=orig_clip,
            job_id="job-df", clip_index=1, duration_s=16.0, phash="1111111111111111",
            write_evidence=True,
        )
        if has_campaign:
            _seed_campaign_with_platforms(conn, "cr-df", list(platforms))
            _set_clip_best_platform_and_campaign(conn, "c-df", campaign_id="cr-df", best_platform=best_platform)
        else:
            conn.execute("DELETE FROM campaigns WHERE id='cr-df'")
            _set_clip_best_platform_and_campaign(conn, "c-df", campaign_id="", best_platform=best_platform)
        conn.commit()
        before = _snapshot_state(conn, "c-df", orig_clip, orig_clip.with_suffix(".evidence.json"))
    finally:
        conn.close()

    res = appbridge.verb_clip_set(cfg, clip_id="c-df", action="use_edit")
    assert res["ok"] is False and res.get("code") == "duplicate_file", (
        f"AB17: has_campaign={has_campaign}, platforms={platforms}, best={best_platform}, posted={posted_platform} -> {res!r}"
    )
    conn = db.connect(cfg)
    try:
        assert _snapshot_state(conn, "c-df", orig_clip, orig_clip.with_suffix(".evidence.json")) == before
    finally:
        conn.close()


@pytest.mark.parametrize(
    "has_campaign,platforms,best_platform",
    [
        (True, ["instagram", "youtube", "tiktok"], "instagram"),
        (True, ["tiktok", "youtube", "instagram"], "tiktok"),
        (True, ["youtube", "instagram"], "youtube"),
        (False, [], "youtube"),
        (False, [], None),
    ],
)
@pytest.mark.parametrize("failure_mode", ["qc_failed", "compliance_failed"])
def test_ab17_qc_and_compliance_every_platform_order_and_no_campaign(
    tmp_path, has_campaign, platforms, best_platform, failure_mode
):
    """AB17: qc_failed and compliance_failed are enforced across multi-platform campaigns in every order
    and when no campaign exists (with or without best_platform), leaving file, row, and evidence unchanged."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

    src = cfg.sources_dir / "src.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    _cached_mp4(src, duration_s=18, pattern="bars_a")

    orig_clip = cfg.clips_dir / "c-qcc.mp4"
    _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")

    edit_mp4 = pk / "jobs" / "job-qcc" / "clips" / "clip_1.mp4"
    if failure_mode == "compliance_failed":
        _cached_mp4(edit_mp4, duration_s=20, width=1920, height=1080, pattern="bars_b")
        seed_job_folder(pk, "job-qcc", source_path=src, render_file=edit_mp4, edited=True)
    else:
        _cached_mp4(edit_mp4, duration_s=20, pattern="bars_b")
        seed_job_folder(pk, "job-qcc", source_path=src, render_file=edit_mp4, edited=True, captions_burned=False)

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-qcc", campaign_id="cr-qcc",
            source_path=src, source_sha="sha-qcc", clip_path=orig_clip,
            job_id="job-qcc", clip_index=1, duration_s=16.0, phash="1111111111111111",
            write_evidence=True,
        )
        if has_campaign:
            _seed_campaign_with_platforms(conn, "cr-qcc", list(platforms))
            _set_clip_best_platform_and_campaign(conn, "c-qcc", campaign_id="cr-qcc", best_platform=best_platform)
        else:
            conn.execute("DELETE FROM campaigns WHERE id='cr-qcc'")
            _set_clip_best_platform_and_campaign(conn, "c-qcc", campaign_id="", best_platform=best_platform)
        conn.commit()
        before = _snapshot_state(conn, "c-qcc", orig_clip, orig_clip.with_suffix(".evidence.json"))
    finally:
        conn.close()

    res = appbridge.verb_clip_set(cfg, clip_id="c-qcc", action="use_edit")
    assert res["ok"] is False and res.get("code") == failure_mode, res
    conn = db.connect(cfg)
    try:
        assert _snapshot_state(conn, "c-qcc", orig_clip, orig_clip.with_suffix(".evidence.json")) == before
    finally:
        conn.close()


def test_ab17_compliance_checked_across_all_campaign_platforms_not_only_first(tmp_path, monkeypatch):
    """AB17: when compliance.check_clip_and_caption_compliance rejects only the 2nd or 3rd platform of a
    multi-platform campaign, use_edit must still refuse with compliance_failed and leave state unchanged."""
    from autoclip import appbridge, compliance, db

    for platforms in (["instagram", "youtube", "tiktok"], ["tiktok", "instagram", "youtube"]):
        for failing_plat in platforms:
            sub = tmp_path / f"{'_'.join(platforms)}_{failing_plat}"
            home = sub / "home"
            pk = sub / "pk"
            cfg = seed_home(home, publikclip_home=pk, keep_editable=True)
            src = cfg.sources_dir / "src.mp4"
            src.parent.mkdir(parents=True, exist_ok=True)
            _cached_mp4(src, duration_s=18, pattern="bars_a")

            orig_clip = cfg.clips_dir / "c-mc.mp4"
            _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")
            edit_mp4 = pk / "jobs" / "job-mc" / "clips" / "clip_1.mp4"
            _cached_mp4(edit_mp4, duration_s=22, pattern="bars_b")
            seed_job_folder(pk, "job-mc", source_path=src, render_file=edit_mp4, edited=True)

            other_best = next(p for p in platforms if p != failing_plat)
            conn = db.connect(cfg)
            try:
                seed_clip_row(
                    conn, cfg, clip_id="c-mc", campaign_id="cr-mc",
                    source_path=src, source_sha="sha-mc", clip_path=orig_clip,
                    job_id="job-mc", clip_index=1, duration_s=16.0, phash="1111111111111111",
                    write_evidence=True,
                )
                _seed_campaign_with_platforms(conn, "cr-mc", list(platforms))
                _set_clip_best_platform_and_campaign(conn, "c-mc", campaign_id="cr-mc", best_platform=other_best)
                conn.commit()
                before = _snapshot_state(conn, "c-mc", orig_clip, orig_clip.with_suffix(".evidence.json"))
            finally:
                conn.close()

            real_check = compliance.check_clip_and_caption_compliance

            def _plat_gate(camp, meta, bundle, plat, _fail=failing_plat, _real=real_check):
                reasons = list(_real(camp, meta, bundle, plat))
                if str(plat).lower() == _fail:
                    reasons.append(f"platform_rule_failed:{_fail}")
                return reasons

            monkeypatch.setattr(compliance, "check_clip_and_caption_compliance", _plat_gate)
            try:
                res = appbridge.verb_clip_set(cfg, clip_id="c-mc", action="use_edit")
            finally:
                monkeypatch.setattr(compliance, "check_clip_and_caption_compliance", real_check)

            assert res["ok"] is False and res.get("code") == "compliance_failed", (
                f"AB17: compliance must check ALL campaign platforms {platforms}; "
                f"failing_plat={failing_plat}, best={other_best} -> {res!r}"
            )
            conn = db.connect(cfg)
            try:
                assert _snapshot_state(conn, "c-mc", orig_clip, orig_clip.with_suffix(".evidence.json")) == before
            finally:
                conn.close()


@settings(max_examples=30, deadline=None, database=None)
@given(
    has_campaign=st.booleans(),
    platforms=st.permutations(ALL_PLATFORMS).flatmap(
        lambda perm: st.integers(min_value=1, max_value=3).map(lambda k: list(perm[:k]))
    ),
    best_platform=st.sampled_from([None, "instagram", "youtube", "tiktok"]),
    posted_platform=st.sampled_from(ALL_PLATFORMS),
    post_status=st.sampled_from(["published", "unknown", "pending", "lost", "failed", "failed_safe", "rejected"]),
    same_source=st.booleans(),
    seg_kind=st.sampled_from(["disjoint", "overlap", "missing"]),
)
def test_ab17_property_use_edit_matches_picker_across_platforms_order_status_and_segments(
    has_campaign, platforms, best_platform, posted_platform, post_status, same_source, seg_kind
):
    """AB17 property: drawing campaign presence, target platforms and their order, best_platform,
    posted platform, post status, source identity, and segment overlap, use_edit refuses with
    duplicate_phash if and only if the bot's own picker (loop.scan_clips) would refuse to post the clip
    on at least one platform the clip may still go to. Every refusal leaves file, row, and evidence intact."""
    from autoclip import appbridge, db

    with tempfile.TemporaryDirectory(prefix="ab17_pick_") as td:
        base = Path(td)
        home = base / "home"
        pk = base / "pk"
        cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

        src_a = cfg.sources_dir / "src_a.mp4"
        src_b = cfg.sources_dir / "src_b.mp4"
        src_a.parent.mkdir(parents=True, exist_ok=True)
        _cached_mp4(src_a, duration_s=18, pattern="bars_a")
        _cached_mp4(src_b, duration_s=19, pattern="bars_a")

        posted_mp4 = cfg.clips_dir / "c-posted.mp4"
        _cached_mp4(posted_mp4, duration_s=20, pattern="bars_d")
        info_p, err_p = appbridge._probe_and_hash_video(posted_mp4)
        assert err_p is None and info_p

        orig_clip = cfg.clips_dir / "c-cand.mp4"
        _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")
        edit_mp4 = pk / "jobs" / "job-prop" / "clips" / "clip_1.mp4"
        _cached_mp4(edit_mp4, duration_s=22, pattern="bars_d")
        info_e, err_e = appbridge._probe_and_hash_video(edit_mp4)
        assert err_e is None and info_e
        seed_job_folder(pk, "job-prop", source_path=src_a, render_file=edit_mp4, edited=True)

        posted_segs = SEG_A if seg_kind != "missing" else []
        if seg_kind == "disjoint":
            edit_segs = SEG_DISJOINT
        elif seg_kind == "overlap":
            edit_segs = SEG_OVERLAP
        else:
            edit_segs = []

        if has_campaign:
            target_platforms = list(platforms)
        elif best_platform:
            target_platforms = [best_platform]
        else:
            target_platforms = list(ALL_PLATFORMS)

        conn = db.connect(cfg)
        try:
            seed_clip_row(
                conn, cfg, clip_id="c-posted", campaign_id="cr-other",
                source_path=src_a if same_source else src_b,
                source_sha="sha-same" if same_source else "sha-other",
                clip_path=posted_mp4, job_id=None, clip_index=None,
                status="posted", duration_s=20.0, phash=info_p["phash"],
                write_evidence=False,
            )
            _set_clip_segments_and_phash(conn, "c-posted", segments=posted_segs)
            _insert_post(conn, clip_id="c-posted", platform=posted_platform, status=post_status, ik="ik-prop")

            seed_clip_row(
                conn, cfg, clip_id="c-cand", campaign_id="cr-prop",
                source_path=src_a, source_sha="sha-same", clip_path=orig_clip,
                job_id="job-prop", clip_index=1, duration_s=16.0, phash="1111111111111111",
                write_evidence=True,
            )
            if has_campaign:
                _seed_campaign_with_platforms(conn, "cr-prop", list(platforms))
                _set_clip_best_platform_and_campaign(conn, "c-cand", campaign_id="cr-prop", best_platform=best_platform)
            else:
                conn.execute("DELETE FROM campaigns WHERE id='cr-prop'")
                _set_clip_best_platform_and_campaign(conn, "c-cand", campaign_id="", best_platform=best_platform)
            _set_clip_segments_and_phash(conn, "c-cand", segments=edit_segs)
            conn.commit()

            picker_refuses = _picker_refuses_phash(
                conn, cfg,
                clip_id="c-cand",
                target_platforms=target_platforms,
                new_phash=info_e["phash"],
                new_duration=info_e["duration_s"],
            )
            before = _snapshot_state(conn, "c-cand", orig_clip, orig_clip.with_suffix(".evidence.json"))
        finally:
            conn.close()

        res = appbridge.verb_clip_set(cfg, clip_id="c-cand", action="use_edit")
        if picker_refuses:
            assert res["ok"] is False and res.get("code") == "duplicate_phash", (
                f"AB17/picker mismatch: picker refused (has_camp={has_campaign}, plats={platforms}, "
                f"best={best_platform}, posted={posted_platform}, status={post_status}, "
                f"same_src={same_source}, seg={seg_kind}) but use_edit returned {res!r}"
            )
            conn = db.connect(cfg)
            try:
                assert _snapshot_state(conn, "c-cand", orig_clip, orig_clip.with_suffix(".evidence.json")) == before
            finally:
                conn.close()
        else:
            assert res["ok"] is True, (
                f"AB17/picker mismatch: picker accepted (has_camp={has_campaign}, plats={platforms}, "
                f"best={best_platform}, posted={posted_platform}, status={post_status}, "
                f"same_src={same_source}, seg={seg_kind}) but use_edit returned {res!r}"
            )
