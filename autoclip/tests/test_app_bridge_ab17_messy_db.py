"""AB17 messy-database resilience tests for duplicate_file and duplicate_phash.

Written strictly from docs/INVARIANTS.md (AB17, M1-M4):
1. Many posted clips where only one matches (placed first, middle, last) or none match,
   while all other rows have dirty/broken states: deleted file, empty path, directory path,
   unreadable file (chmod 000), different size, broken row JSON, missing phash, wrong-length
   phash, non-hex phash, and broken segments.
2. Matching clip whose own file is gone on disk: duplicate_file has nothing to compare,
   while duplicate_phash still refuses (and distinct phash / disjoint same-source succeeds).
3. Single posted clip with multiple posts (mixed failed/published/lost across same and
   different platforms).
4. Hypothesis property test drawing a mixed messy set in random order and comparing
   use_edit against a simple independent oracle computed purely in the test.
"""
from __future__ import annotations

import atexit
import json
import os
import shutil
import tempfile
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

ALL_PLATFORMS = ("instagram", "youtube", "tiktok")
P_SCAN = frozenset({"published", "unknown", "lost", "pending"})
SEG_A = [{"start": 100.0, "end": 140.0}]          # 40s
SEG_OVERLAP = [{"start": 110.0, "end": 150.0}]    # 30s/40s = 0.75 > 0.2
SEG_DISJOINT = [{"start": 250.0, "end": 290.0}]   # 0s <= 0.2
PHASH_MAX_DIST = 10
SAME_SOURCE_MAX_OVERLAP = 0.2

_MP4_CACHE_DIR: Path | None = None
_MP4_CACHE: dict[tuple, Path] = {}


def _cached_mp4(dest: Path, *, duration_s: int = 20, width: int = 360, height: int = 640, pattern: str = "bars_a") -> Path:
    global _MP4_CACHE_DIR
    key = (duration_s, width, height, pattern)
    if key not in _MP4_CACHE:
        if _MP4_CACHE_DIR is None:
            _MP4_CACHE_DIR = Path(tempfile.mkdtemp(prefix="ab17_messy_mp4_"))
            atexit.register(shutil.rmtree, _MP4_CACHE_DIR, True)
        src = _MP4_CACHE_DIR / f"v_{duration_s}_{width}x{height}_{pattern}.mp4"
        make_real_mp4(src, duration_s=duration_s, width=width, height=height, pattern=pattern)
        _MP4_CACHE[key] = src
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_MP4_CACHE[key], dest)
    return dest


def _snapshot_state(conn, clip_id: str, clip_path: Path) -> tuple:
    row = conn.execute(
        "SELECT id, campaign_id, source_sha256, path, status, score, job_id, clip_index, json "
        "FROM clips WHERE id=?",
        (clip_id,),
    ).fetchone()
    assert row is not None
    ev = clip_path.with_suffix(".evidence.json")
    return (sha256_file(clip_path), tuple(row), ev.read_bytes() if ev.is_file() else None)


def _seed_campaign(conn, cid: str, platforms: list[str]) -> None:
    from autoclip import db

    db.save_campaign(
        conn,
        make_campaign(
            id=cid,
            platforms=list(platforms),
            cpm_by_platform={p: 4.0 for p in platforms},
            ends_at="2027-06-01T00:00:00+00:00",
            required_tags=[],
            required_mentions=[],
        ),
        status="joined",
    )


def _insert_post(conn, *, clip_id: str, platform: str, status: str, ik: str) -> None:
    conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (clip_id, f"acct_{platform}", platform, ik, status, f"https://example.com/{platform}/{ik}", NOW.isoformat()),
    )


def _insert_raw_clip(
    conn,
    *,
    clip_id: str,
    campaign_id: str,
    source_sha: str,
    path_str: str,
    json_text: str,
    status: str = "posted",
) -> None:
    conn.execute(
        "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (clip_id, campaign_id, source_sha, path_str, status, 80.0, json_text, NOW.isoformat()),
    )


def _seed_dirty_entry(
    conn,
    base: Path,
    *,
    kind: str,
    cid: str,
    platform: str,
    post_status: str,
    edit_mp4: Path,
    edit_phash: str,
    edit_source_sha: str,
    unreadable_paths: list[Path],
    other_phash: str,
) -> dict:
    """Insert one dirty or matching posted clip row and return a plain descriptor dict for the independent oracle."""
    p_dir = base / "posted_files"
    p_dir.mkdir(parents=True, exist_ok=True)

    # Defaults for a non-matching entry
    file_matches = False
    phash_val: str | None = other_phash
    src_sha = f"sha-src-{cid}"
    segs: object = SEG_DISJOINT
    path_str = ""
    json_text: str | None = None

    if kind == "deleted_file":
        gone = p_dir / f"{cid}_deleted.mp4"
        path_str = str(gone)
    elif kind == "empty_path":
        path_str = ""
    elif kind == "folder_path":
        folder = p_dir / f"{cid}_dir"
        folder.mkdir(parents=True, exist_ok=True)
        path_str = str(folder)
    elif kind == "unreadable_file":
        unr = p_dir / f"{cid}_unreadable.mp4"
        shutil.copy2(edit_mp4, unr)
        os.chmod(unr, 0o000)
        unreadable_paths.append(unr)
        path_str = str(unr)
        # On POSIX non-root, open() raises PermissionError so file bytes cannot be read
        file_matches = os.access(unr, os.R_OK)
    elif kind == "other_size":
        other = _cached_mp4(p_dir / f"{cid}_other.mp4", duration_s=14, pattern="bars_c")
        path_str = str(other)
    elif kind == "broken_json":
        other = _cached_mp4(p_dir / f"{cid}_bjson.mp4", duration_s=14, pattern="bars_c")
        path_str = str(other)
        json_text = "{not valid json"
        phash_val = None
        segs = None
    elif kind == "list_json":
        other = _cached_mp4(p_dir / f"{cid}_ljson.mp4", duration_s=14, pattern="bars_c")
        path_str = str(other)
        json_text = "[1, 2, 3]"
        phash_val = None
        segs = None
    elif kind == "null_json":
        other = _cached_mp4(p_dir / f"{cid}_njson.mp4", duration_s=14, pattern="bars_c")
        path_str = str(other)
        json_text = "null"
        phash_val = None
        segs = None
    elif kind == "match_file_broken_json":
        cp = p_dir / f"{cid}_exact_bjson.mp4"
        shutil.copy2(edit_mp4, cp)
        path_str = str(cp)
        json_text = "{not valid json"
        phash_val = None
        segs = None
        file_matches = True
    elif kind == "no_phash":
        other = _cached_mp4(p_dir / f"{cid}_noph.mp4", duration_s=14, pattern="bars_c")
        path_str = str(other)
        phash_val = None
    elif kind == "wrong_len_phash":
        other = _cached_mp4(p_dir / f"{cid}_shortph.mp4", duration_s=14, pattern="bars_c")
        path_str = str(other)
        phash_val = "abcd1234"
    elif kind == "nonhex_phash":
        other = _cached_mp4(p_dir / f"{cid}_nonhex.mp4", duration_s=14, pattern="bars_c")
        path_str = str(other)
        phash_val = "zzzzzzzzzzzzzzzz"
    elif kind == "broken_segments":
        other = _cached_mp4(p_dir / f"{cid}_bseg.mp4", duration_s=14, pattern="bars_c")
        path_str = str(other)
        src_sha = edit_source_sha
        segs = "not-a-list"
    elif kind == "broken_segments_dict":
        other = _cached_mp4(p_dir / f"{cid}_bsegd.mp4", duration_s=14, pattern="bars_c")
        path_str = str(other)
        src_sha = edit_source_sha
        segs = [{"start": "bad", "end": None}]
    elif kind == "match_file":
        cp = p_dir / f"{cid}_exact.mp4"
        shutil.copy2(edit_mp4, cp)
        path_str = str(cp)
        phash_val = other_phash
        file_matches = True
    elif kind == "match_file_gone":
        cp = p_dir / f"{cid}_exact_gone.mp4"
        path_str = str(cp)  # does not exist on disk
        phash_val = other_phash
        file_matches = False
    elif kind == "match_phash_other_src":
        cp = _cached_mp4(p_dir / f"{cid}_ph_other.mp4", duration_s=19, pattern="bars_d")
        assert sha256_file(cp) != sha256_file(edit_mp4)
        path_str = str(cp)
        phash_val = edit_phash
    elif kind == "match_phash_same_src_overlap":
        cp = _cached_mp4(p_dir / f"{cid}_ph_ov.mp4", duration_s=19, pattern="bars_d")
        path_str = str(cp)
        src_sha = edit_source_sha
        phash_val = edit_phash
        segs = SEG_OVERLAP
    elif kind == "match_phash_same_src_disjoint":
        cp = _cached_mp4(p_dir / f"{cid}_ph_disj.mp4", duration_s=19, pattern="bars_d")
        path_str = str(cp)
        src_sha = edit_source_sha
        phash_val = edit_phash
        segs = SEG_DISJOINT
    elif kind == "match_phash_same_src_broken_segs":
        cp = _cached_mp4(p_dir / f"{cid}_ph_bseg.mp4", duration_s=19, pattern="bars_d")
        path_str = str(cp)
        src_sha = edit_source_sha
        phash_val = edit_phash
        segs = "broken-segments"
    else:
        raise ValueError(f"Unknown kind: {kind}")

    if json_text is None:
        doc: dict = {
            "id": cid,
            "campaign_id": "cr-other",
            "path": path_str,
            "duration_s": 20.0,
            "score": 80.0,
            "best_platform": platform,
            "source_sha256": src_sha,
            "segments": segs,
        }
        if phash_val is not None:
            doc["phash"] = phash_val
        json_text = json.dumps(doc)

    _insert_raw_clip(
        conn,
        clip_id=cid,
        campaign_id="cr-other",
        source_sha=src_sha,
        path_str=path_str,
        json_text=json_text,
    )
    _insert_post(conn, clip_id=cid, platform=platform, status=post_status, ik=f"ik-{cid}-0")
    return {
        "cid": cid,
        "kind": kind,
        "file_matches": file_matches,
        "phash": phash_val,
        "source_sha": src_sha,
        "segments": segs,
        "posts": [(platform, post_status)],
    }


def _restore_modes(paths: list[Path]) -> None:
    for p in paths:
        try:
            if p.exists():
                os.chmod(p, 0o644)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Simple independent oracle (zero product helper calls)
# ---------------------------------------------------------------------------

def _is_valid_phash(val: object) -> bool:
    if not isinstance(val, str) or len(val) != 16:
        return False
    try:
        int(val, 16)
        return True
    except ValueError:
        return False


def _hamming_hex(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def _parse_valid_segments(segs: object) -> list[tuple[float, float]] | None:
    if not isinstance(segs, list) or not segs:
        return None
    out: list[tuple[float, float]] = []
    for item in segs:
        if not isinstance(item, dict):
            return None
        s, e = item.get("start"), item.get("end")
        if not isinstance(s, (int, float)) or not isinstance(e, (int, float)):
            return None
        if e > s:
            out.append((float(s), float(e)))
    return out if out else None


def _independent_expected_code(
    entries: list[dict],
    *,
    target_platforms: list[str],
    edit_phash: str,
    edit_source_sha: str,
    edit_segments: list[dict],
) -> str | None:
    """Compute expected AB17 duplicate decision purely from the seeded descriptors."""
    # 1. Exact-file match (checked before duplicate_phash)
    for ent in entries:
        if ent["file_matches"] and any(st_ in P_SCAN for _pl, st_ in ent["posts"]):
            return "duplicate_file"

    # 2. Perceptual-hash match on any target platform
    target_set = set(target_platforms)
    edit_segs = _parse_valid_segments(edit_segments)
    for ent in entries:
        if not any(pl in target_set and st_ in P_SCAN for pl, st_ in ent["posts"]):
            continue
        ph = ent["phash"]
        if not _is_valid_phash(ph):
            continue
        if _hamming_hex(edit_phash, ph) > PHASH_MAX_DIST:
            continue
        if ent["source_sha"] != edit_source_sha:
            return "duplicate_phash"
        other_segs = _parse_valid_segments(ent["segments"])
        if edit_segs is None or other_segs is None:
            return "duplicate_phash"
        ov = sum(max(0.0, min(e1, e2) - max(s1, s2)) for s1, e1 in edit_segs for s2, e2 in other_segs)
        shorter = min(sum(e - s for s, e in edit_segs), sum(e - s for s, e in other_segs))
        if shorter <= 0.0 or (ov / shorter) > SAME_SOURCE_MAX_OVERLAP:
            return "duplicate_phash"
    return None


# ===========================================================================
# 1. Many dirty posted clips: match first, middle, last, and no match
# ===========================================================================

DIRTY_TEN = [
    "deleted_file",
    "empty_path",
    "folder_path",
    "unreadable_file",
    "other_size",
    "broken_json",
    "list_json",
    "null_json",
    "no_phash",
    "wrong_len_phash",
    "nonhex_phash",
    "broken_segments",
    "broken_segments_dict",
]


@pytest.mark.parametrize("dup_kind", ["duplicate_file", "duplicate_phash"])
@pytest.mark.parametrize("match_pos", ["first", "middle", "last", "none"])
def test_ab17_many_dirty_posted_clips_match_first_middle_last_and_none(tmp_path, dup_kind, match_pos):
    """AB17: among 11 dirty/broken posted clip rows (deleted, empty path, folder, unreadable,
    other size, broken JSON, no phash, wrong-length phash, non-hex phash, broken segments),
    a single match placed first, middle, or last is found, and with no match the edit succeeds."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

    src = cfg.sources_dir / "src_edit.mp4"
    _cached_mp4(src, duration_s=18, pattern="bars_a")

    orig_clip = cfg.clips_dir / "c-edit.mp4"
    _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")

    edit_mp4 = pk / "jobs" / "job-messy" / "clips" / "clip_1.mp4"
    _cached_mp4(edit_mp4, duration_s=22, pattern="bars_d")
    info_e, err_e = appbridge._probe_and_hash_video(edit_mp4)
    assert err_e is None and info_e and info_e.get("phash")
    edit_phash = info_e["phash"]
    # Choose a guaranteed far phash (all bits flipped -> Hamming distance 64)
    far_phash = f"{int(edit_phash, 16) ^ ((1 << 64) - 1):016x}"
    seed_job_folder(pk, "job-messy", source_path=src, render_file=edit_mp4, edited=True)

    match_kind = "match_file" if dup_kind == "duplicate_file" else "match_phash_other_src"
    ordered_kinds = list(DIRTY_TEN)
    if match_pos == "first":
        ordered_kinds.insert(0, match_kind)
    elif match_pos == "middle":
        ordered_kinds.insert(len(ordered_kinds) // 2, match_kind)
    elif match_pos == "last":
        ordered_kinds.append(match_kind)

    unreadable_paths: list[Path] = []
    try:
        conn = db.connect(cfg)
        try:
            seed_clip_row(
                conn, cfg, clip_id="c-edit", campaign_id="cr-messy",
                source_path=src, source_sha="sha-edit-src", clip_path=orig_clip,
                job_id="job-messy", clip_index=1, duration_s=16.0, phash=far_phash,
                write_evidence=True,
            )
            _seed_campaign(conn, "cr-messy", ["instagram", "youtube", "tiktok"])
            row = conn.execute("SELECT json FROM clips WHERE id='c-edit'").fetchone()
            ed_doc = json.loads(row[0])
            ed_doc["segments"] = SEG_A
            conn.execute("UPDATE clips SET json=? WHERE id='c-edit'", (json.dumps(ed_doc),))

            for idx, kind in enumerate(ordered_kinds):
                plat = ALL_PLATFORMS[idx % len(ALL_PLATFORMS)]
                _seed_dirty_entry(
                    conn, tmp_path, kind=kind, cid=f"c-row-{idx:02d}-{kind}",
                    platform=plat, post_status="published",
                    edit_mp4=edit_mp4, edit_phash=edit_phash,
                    edit_source_sha="sha-edit-src",
                    unreadable_paths=unreadable_paths,
                    other_phash=far_phash,
                )
            conn.commit()
            before = _snapshot_state(conn, "c-edit", orig_clip)
        finally:
            conn.close()

        res = appbridge.verb_clip_set(cfg, clip_id="c-edit", action="use_edit")
        if match_pos == "none":
            assert res["ok"] is True, f"AB17: dirty rows without a match must not block/crash: {res!r}"
        else:
            assert res["ok"] is False and res.get("code") == dup_kind, (
                f"AB17: kind={dup_kind}, pos={match_pos} -> {res!r}"
            )
            conn = db.connect(cfg)
            try:
                assert _snapshot_state(conn, "c-edit", orig_clip) == before
            finally:
                conn.close()
    finally:
        _restore_modes(unreadable_paths)


def test_ab17_same_source_matching_phash_with_broken_segments_refuses_safely(tmp_path):
    """AB17 + M2: a same-source posted clip with matching phash and broken segments fails closed
    with duplicate_phash rather than crashing or allowing a duplicate."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

    src = cfg.sources_dir / "src.mp4"
    _cached_mp4(src, duration_s=18, pattern="bars_a")
    orig_clip = cfg.clips_dir / "c-bs.mp4"
    _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")
    edit_mp4 = pk / "jobs" / "job-bs" / "clips" / "clip_1.mp4"
    _cached_mp4(edit_mp4, duration_s=22, pattern="bars_d")
    info_e, err_e = appbridge._probe_and_hash_video(edit_mp4)
    assert err_e is None and info_e
    far_phash = f"{int(info_e['phash'], 16) ^ ((1 << 64) - 1):016x}"
    seed_job_folder(pk, "job-bs", source_path=src, render_file=edit_mp4, edited=True)

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-bs", campaign_id="cr-bs",
            source_path=src, source_sha="sha-shared-bs", clip_path=orig_clip,
            job_id="job-bs", clip_index=1, duration_s=16.0, phash=far_phash, write_evidence=True,
        )
        _seed_campaign(conn, "cr-bs", ["instagram", "youtube"])
        row = conn.execute("SELECT json FROM clips WHERE id='c-bs'").fetchone()
        doc = json.loads(row[0])
        doc["segments"] = SEG_A
        conn.execute("UPDATE clips SET json=? WHERE id='c-bs'", (json.dumps(doc),))

        _seed_dirty_entry(
            conn, tmp_path, kind="match_phash_same_src_broken_segs", cid="c-other-bs",
            platform="youtube", post_status="published",
            edit_mp4=edit_mp4, edit_phash=info_e["phash"],
            edit_source_sha="sha-shared-bs", unreadable_paths=[], other_phash=far_phash,
        )
        conn.commit()
        before = _snapshot_state(conn, "c-bs", orig_clip)
    finally:
        conn.close()

    res = appbridge.verb_clip_set(cfg, clip_id="c-bs", action="use_edit")
    assert res["ok"] is False and res.get("code") == "duplicate_phash", res
    conn = db.connect(cfg)
    try:
        assert _snapshot_state(conn, "c-bs", orig_clip) == before
    finally:
        conn.close()


# ===========================================================================
# 2. Matching clip's own file is gone on disk
# ===========================================================================

@pytest.mark.parametrize("same_phash", [True, False])
def test_ab17_matching_clip_file_gone_on_disk(tmp_path, same_phash):
    """AB17: when the earlier posted clip's file is deleted from disk, duplicate_file has nothing
    to compare (no crash, never claims duplicate_file); duplicate_phash still refuses when phash
    matches, and the edit goes through when phash does not match."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

    src = cfg.sources_dir / "src.mp4"
    _cached_mp4(src, duration_s=18, pattern="bars_a")
    orig_clip = cfg.clips_dir / "c-gone.mp4"
    _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")
    edit_mp4 = pk / "jobs" / "job-gone" / "clips" / "clip_1.mp4"
    _cached_mp4(edit_mp4, duration_s=22, pattern="bars_d")
    info_e, err_e = appbridge._probe_and_hash_video(edit_mp4)
    assert err_e is None and info_e
    far_phash = f"{int(info_e['phash'], 16) ^ ((1 << 64) - 1):016x}"
    seed_job_folder(pk, "job-gone", source_path=src, render_file=edit_mp4, edited=True)

    # Create the earlier clip file with identical bytes, then delete it before use_edit
    deleted_clip_path = cfg.clips_dir / "c-earlier-deleted.mp4"
    shutil.copy2(edit_mp4, deleted_clip_path)
    deleted_clip_path.unlink()
    assert not deleted_clip_path.exists()

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-gone", campaign_id="cr-gone",
            source_path=src, source_sha="sha-gone-e", clip_path=orig_clip,
            job_id="job-gone", clip_index=1, duration_s=16.0, phash=far_phash, write_evidence=True,
        )
        _seed_campaign(conn, "cr-gone", ["instagram", "youtube", "tiktok"])

        other_doc = {
            "id": "c-earlier-deleted",
            "campaign_id": "cr-gone",
            "path": str(deleted_clip_path),
            "duration_s": 22.0,
            "score": 80.0,
            "best_platform": "youtube",
            "source_sha256": "sha-gone-other",
            "phash": info_e["phash"] if same_phash else far_phash,
            "segments": SEG_A,
        }
        _insert_raw_clip(
            conn,
            clip_id="c-earlier-deleted",
            campaign_id="cr-gone",
            source_sha="sha-gone-other",
            path_str=str(deleted_clip_path),
            json_text=json.dumps(other_doc),
        )
        _insert_post(conn, clip_id="c-earlier-deleted", platform="youtube", status="published", ik="ik-gone")
        conn.commit()
        before = _snapshot_state(conn, "c-gone", orig_clip)
    finally:
        conn.close()

    res = appbridge.verb_clip_set(cfg, clip_id="c-gone", action="use_edit")
    if same_phash:
        assert res["ok"] is False and res.get("code") == "duplicate_phash", (
            f"AB17: deleted file cannot trigger duplicate_file, must refuse via duplicate_phash: {res!r}"
        )
        conn = db.connect(cfg)
        try:
            assert _snapshot_state(conn, "c-gone", orig_clip) == before
        finally:
            conn.close()
    else:
        assert res["ok"] is True, (
            f"AB17: deleted file with non-matching phash must not block use_edit: {res!r}"
        )


# ===========================================================================
# 3. Single clip with several posts (failed + published/lost, same & different platforms)
# ===========================================================================

@pytest.mark.parametrize("dup_kind", ["duplicate_file", "duplicate_phash"])
@pytest.mark.parametrize(
    "posts_spec,expect_refuse",
    [
        ([("instagram", "failed"), ("instagram", "published")], True),
        ([("instagram", "published"), ("instagram", "failed")], True),
        ([("instagram", "failed"), ("youtube", "published")], True),
        ([("youtube", "published"), ("instagram", "failed")], True),
        ([("instagram", "failed_safe"), ("tiktok", "lost")], True),
        ([("instagram", "rejected"), ("youtube", "pending")], True),
        ([("instagram", "failed"), ("youtube", "failed_safe"), ("tiktok", "rejected")], False),
    ],
)
def test_ab17_one_clip_with_several_posts_mixed_statuses_and_platforms(
    tmp_path, dup_kind, posts_spec, expect_refuse
):
    """AB17: a single posted clip with several post rows (failed + published/lost/pending across
    same or different platforms) counts iff any of its posts is in P_scan on a checked platform."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

    src = cfg.sources_dir / "src.mp4"
    _cached_mp4(src, duration_s=18, pattern="bars_a")
    orig_clip = cfg.clips_dir / "c-mp.mp4"
    _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")
    edit_mp4 = pk / "jobs" / "job-mp" / "clips" / "clip_1.mp4"
    _cached_mp4(edit_mp4, duration_s=22, pattern="bars_d")
    info_e, err_e = appbridge._probe_and_hash_video(edit_mp4)
    assert err_e is None and info_e
    far_phash = f"{int(info_e['phash'], 16) ^ ((1 << 64) - 1):016x}"
    seed_job_folder(pk, "job-mp", source_path=src, render_file=edit_mp4, edited=True)

    other_mp4 = cfg.clips_dir / "c-multi-post-other.mp4"
    if dup_kind == "duplicate_file":
        shutil.copy2(edit_mp4, other_mp4)
        other_phash = far_phash
    else:
        _cached_mp4(other_mp4, duration_s=19, pattern="bars_d")
        other_phash = info_e["phash"]

    conn = db.connect(cfg)
    try:
        seed_clip_row(
            conn, cfg, clip_id="c-mp", campaign_id="cr-mp",
            source_path=src, source_sha="sha-mp-e", clip_path=orig_clip,
            job_id="job-mp", clip_index=1, duration_s=16.0, phash=far_phash, write_evidence=True,
        )
        _seed_campaign(conn, "cr-mp", ["instagram", "youtube", "tiktok"])

        other_doc = {
            "id": "c-multi-post-other",
            "campaign_id": "cr-mp",
            "path": str(other_mp4),
            "duration_s": 20.0,
            "score": 80.0,
            "best_platform": "instagram",
            "source_sha256": "sha-mp-other",
            "phash": other_phash,
            "segments": SEG_A,
        }
        _insert_raw_clip(
            conn,
            clip_id="c-multi-post-other",
            campaign_id="cr-mp",
            source_sha="sha-mp-other",
            path_str=str(other_mp4),
            json_text=json.dumps(other_doc),
        )
        for i, (plat, st_) in enumerate(posts_spec):
            _insert_post(conn, clip_id="c-multi-post-other", platform=plat, status=st_, ik=f"ik-mp-{i}")
        conn.commit()
        before = _snapshot_state(conn, "c-mp", orig_clip)
    finally:
        conn.close()

    res = appbridge.verb_clip_set(cfg, clip_id="c-mp", action="use_edit")
    if expect_refuse:
        assert res["ok"] is False and res.get("code") == dup_kind, (
            f"AB17 multi-post clip: kind={dup_kind}, posts={posts_spec} -> {res!r}"
        )
        conn = db.connect(cfg)
        try:
            assert _snapshot_state(conn, "c-mp", orig_clip) == before
        finally:
            conn.close()
    else:
        assert res["ok"] is True, f"AB17 multi-post non-blocking: {posts_spec} -> {res!r}"


# ===========================================================================
# 4. Hypothesis property test with independent oracle (no product helpers)
# ===========================================================================

_ENTRY_KINDS = [
    "deleted_file",
    "empty_path",
    "folder_path",
    "unreadable_file",
    "other_size",
    "broken_json",
    "list_json",
    "null_json",
    "no_phash",
    "wrong_len_phash",
    "nonhex_phash",
    "broken_segments",
    "match_file",
    "match_file_broken_json",
    "match_file_gone",
    "match_phash_other_src",
    "match_phash_same_src_overlap",
    "match_phash_same_src_disjoint",
    "match_phash_same_src_broken_segs",
]

_POST_STATUSES = ["published", "unknown", "lost", "pending", "failed", "failed_safe", "rejected"]

_entry_st = st.tuples(
    st.sampled_from(_ENTRY_KINDS),
    st.lists(
        st.tuples(st.sampled_from(ALL_PLATFORMS), st.sampled_from(_POST_STATUSES)),
        min_size=1,
        max_size=3,
    ),
)


@settings(max_examples=35, deadline=None, database=None)
@given(
    target_platforms=st.permutations(ALL_PLATFORMS).flatmap(
        lambda perm: st.integers(min_value=1, max_value=3).map(lambda k: list(perm[:k]))
    ),
    raw_entries=st.lists(_entry_st, min_size=3, max_size=9),
    seed_order=st.randoms(use_true_random=False),
)
def test_ab17_property_messy_mixed_db_matches_independent_oracle(target_platforms, raw_entries, seed_order):
    """AB17 property: draw a messy mixed set of posted clips (dirty rows + possible file/phash matches +
    multi-post rows) in a random order and verify use_edit matches our independent in-test oracle."""
    from autoclip import appbridge, db

    entries_shuffled = list(raw_entries)
    seed_order.shuffle(entries_shuffled)

    unreadable_paths: list[Path] = []
    with tempfile.TemporaryDirectory(prefix="ab17_messy_prop_") as td:
        base = Path(td)
        home = base / "home"
        pk = base / "pk"
        cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

        src = cfg.sources_dir / "src.mp4"
        _cached_mp4(src, duration_s=18, pattern="bars_a")
        orig_clip = cfg.clips_dir / "c-prop.mp4"
        _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")
        edit_mp4 = pk / "jobs" / "job-prop" / "clips" / "clip_1.mp4"
        _cached_mp4(edit_mp4, duration_s=22, pattern="bars_d")
        info_e, err_e = appbridge._probe_and_hash_video(edit_mp4)
        assert err_e is None and info_e
        edit_phash = info_e["phash"]
        far_phash = f"{int(edit_phash, 16) ^ ((1 << 64) - 1):016x}"
        seed_job_folder(pk, "job-prop", source_path=src, render_file=edit_mp4, edited=True)

        try:
            descriptors: list[dict] = []
            conn = db.connect(cfg)
            try:
                seed_clip_row(
                    conn, cfg, clip_id="c-prop", campaign_id="cr-prop",
                    source_path=src, source_sha="sha-prop-src", clip_path=orig_clip,
                    job_id="job-prop", clip_index=1, duration_s=16.0, phash=far_phash,
                    write_evidence=True,
                )
                _seed_campaign(conn, "cr-prop", list(target_platforms))
                row = conn.execute("SELECT json FROM clips WHERE id='c-prop'").fetchone()
                ed_doc = json.loads(row[0])
                ed_doc["segments"] = SEG_A
                conn.execute("UPDATE clips SET json=? WHERE id='c-prop'", (json.dumps(ed_doc),))

                for idx, (kind, post_list) in enumerate(entries_shuffled):
                    first_plat, first_st = post_list[0]
                    cid = f"c-mix-{idx:02d}"
                    desc = _seed_dirty_entry(
                        conn, base, kind=kind, cid=cid,
                        platform=first_plat, post_status=first_st,
                        edit_mp4=edit_mp4, edit_phash=edit_phash,
                        edit_source_sha="sha-prop-src",
                        unreadable_paths=unreadable_paths,
                        other_phash=far_phash,
                    )
                    for j, (extra_plat, extra_st) in enumerate(post_list[1:], start=1):
                        _insert_post(conn, clip_id=cid, platform=extra_plat, status=extra_st, ik=f"ik-{cid}-{j}")
                        desc["posts"].append((extra_plat, extra_st))
                    descriptors.append(desc)
                conn.commit()
                before = _snapshot_state(conn, "c-prop", orig_clip)
            finally:
                conn.close()

            expected = _independent_expected_code(
                descriptors,
                target_platforms=target_platforms,
                edit_phash=edit_phash,
                edit_source_sha="sha-prop-src",
                edit_segments=SEG_A,
            )

            res = appbridge.verb_clip_set(cfg, clip_id="c-prop", action="use_edit")
            if expected is not None:
                assert res["ok"] is False and res.get("code") == expected, (
                    f"AB17 messy oracle mismatch: expected={expected}, got={res!r}, "
                    f"targets={target_platforms}, entries={entries_shuffled}"
                )
                conn = db.connect(cfg)
                try:
                    assert _snapshot_state(conn, "c-prop", orig_clip) == before
                finally:
                    conn.close()
            else:
                assert res["ok"] is True, (
                    f"AB17 messy oracle mismatch: expected accept, got={res!r}, "
                    f"targets={target_platforms}, entries={entries_shuffled}"
                )
        finally:
            _restore_modes(unreadable_paths)


@pytest.mark.parametrize("match_pos", ["first", "middle", "last"])
def test_ab17_broken_json_matching_file_still_refuses_duplicate_file(tmp_path, match_pos):
    """AB17: even when the matching posted clip itself has broken clips.json, duplicate_file
    still checks clips.path on disk and refuses the identical edited render."""
    from autoclip import appbridge, db

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = seed_home(home, publikclip_home=pk, keep_editable=True)

    src = cfg.sources_dir / "src.mp4"
    _cached_mp4(src, duration_s=18, pattern="bars_a")
    orig_clip = cfg.clips_dir / "c-bjf.mp4"
    _cached_mp4(orig_clip, duration_s=16, pattern="bars_a")
    edit_mp4 = pk / "jobs" / "job-bjf" / "clips" / "clip_1.mp4"
    _cached_mp4(edit_mp4, duration_s=22, pattern="bars_d")
    info_e, err_e = appbridge._probe_and_hash_video(edit_mp4)
    assert err_e is None and info_e
    far_phash = f"{int(info_e['phash'], 16) ^ ((1 << 64) - 1):016x}"
    seed_job_folder(pk, "job-bjf", source_path=src, render_file=edit_mp4, edited=True)

    kinds = ["deleted_file", "empty_path", "folder_path", "other_size", "list_json", "null_json"]
    if match_pos == "first":
        kinds.insert(0, "match_file_broken_json")
    elif match_pos == "middle":
        kinds.insert(len(kinds) // 2, "match_file_broken_json")
    else:
        kinds.append("match_file_broken_json")

    unreadable_paths: list[Path] = []
    try:
        conn = db.connect(cfg)
        try:
            seed_clip_row(
                conn, cfg, clip_id="c-bjf", campaign_id="cr-bjf",
                source_path=src, source_sha="sha-bjf-e", clip_path=orig_clip,
                job_id="job-bjf", clip_index=1, duration_s=16.0, phash=far_phash, write_evidence=True,
            )
            _seed_campaign(conn, "cr-bjf", ["instagram", "youtube"])
            for idx, kind in enumerate(kinds):
                _seed_dirty_entry(
                    conn, tmp_path, kind=kind, cid=f"c-bjf-row-{idx:02d}",
                    platform=ALL_PLATFORMS[idx % len(ALL_PLATFORMS)], post_status="published",
                    edit_mp4=edit_mp4, edit_phash=info_e["phash"], edit_source_sha="sha-bjf-e",
                    unreadable_paths=unreadable_paths, other_phash=far_phash,
                )
            conn.commit()
            before = _snapshot_state(conn, "c-bjf", orig_clip)
        finally:
            conn.close()

        res = appbridge.verb_clip_set(cfg, clip_id="c-bjf", action="use_edit")
        assert res["ok"] is False and res.get("code") == "duplicate_file", res
        conn = db.connect(cfg)
        try:
            assert _snapshot_state(conn, "c-bjf", orig_clip) == before
        finally:
            conn.close()
    finally:
        _restore_modes(unreadable_paths)
