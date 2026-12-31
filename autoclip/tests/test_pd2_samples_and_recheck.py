"""PD2 tests: two-consecutive-sample rule, through-the-end sampling, and post-time recheck.

Derived from PD2 in autoclip/docs/INVARIANTS.md and public functions only.
"""
from __future__ import annotations

import atexit
import functools
import math
import shutil
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import picture_qc
from test_full_fill_pd2_qc import FPS, H, W, _organic_scene_expr, _run_ffmpeg

SEED = 20261228
SAMPLE_HZ = 8
SCALE = 6  # 1080x1920 -> 180x320 inspection grid (exact 6x factor)

_BASE_DIR = Path(tempfile.mkdtemp(prefix="pd2_base_clips_"))
atexit.register(lambda: shutil.rmtree(_BASE_DIR, ignore_errors=True))


def _prop(n: int = 8):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


def _sample_time(index: int) -> float:
    """PD2 samples eight times per second starting at t = 0."""
    return round(index / SAMPLE_HZ, 3)


def _independent_on_off_model(pattern: list[bool]) -> tuple[bool, float | None]:
    """Independent PD2 model for thin border / blur band on/off patterns at fixed edge and depth.

    Returns (expected_passed, expected_first_violation_time_s).
    Two consecutive True samples fail with the time of the first sample in the pair.
    Isolated True samples (even many of them with False between them) pass.
    """
    for idx in range(len(pattern) - 1):
        if pattern[idx] and pattern[idx + 1]:
            return False, _sample_time(idx)
    return True, None


@functools.lru_cache(maxsize=8)
def _base_organic(fps: int, max_frames: int) -> Path:
    """Render one reusable full-bleed organic clip per (fps, max_frames) to avoid re-running geq."""
    out = _BASE_DIR / f"organic_{fps}fps_{max_frames}f.mp4"
    dur = (max_frames + 2) / fps
    vf = _organic_scene_expr(W, H, dur).replace(f":r={FPS}:", f":r={fps}:") + ",format=yuv420p"
    _run_ffmpeg([
        "-threads", "1", "-f", "lavfi", "-i", vf,
        "-frames:v", str(max_frames),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-g", "1",
        str(out),
    ])
    return out


def _make_border_frames(
    out: Path,
    n_frames: int,
    specs: list[tuple[int, str, int]],
    *,
    fps: int = FPS,
    color: str = "black",
) -> Path:
    """Build a 1080x1920 MP4 with solid borders drawn on specified frame indices.

    Each spec is (frame_index, edge, thickness_px) where edge is top/bottom/left/right.
    """
    src = _base_organic(fps, max(n_frames, 24 if fps == 8 else fps * 3))
    filters: list[str] = []
    # Group identical (edge, px) to keep drawbox filters compact.
    grouped: dict[tuple[str, int], list[int]] = {}
    for idx, edge, px in specs:
        grouped.setdefault((edge, px), []).append(idx)
    for (edge, px), indices in grouped.items():
        if edge == "top":
            x, y, w, h = 0, 0, W, px
        elif edge == "bottom":
            x, y, w, h = 0, H - px, W, px
        elif edge == "left":
            x, y, w, h = 0, 0, px, H
        elif edge == "right":
            x, y, w, h = W - px, 0, px, H
        else:
            raise ValueError(f"unknown edge: {edge}")
        enable = "+".join(f"eq(n,{idx})" for idx in indices)
        filters.append(f"drawbox=x={x}:y={y}:w={w}:h={h}:color={color}@1.0:t=fill:enable='{enable}'")
    filters.append("format=yuv420p")
    _run_ffmpeg([
        "-threads", "1", "-i", str(src),
        "-vf", ",".join(filters),
        "-frames:v", str(n_frames),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-g", "1",
        str(out),
    ])
    return out


def _make_blur_frames(
    out: Path,
    n_frames: int,
    specs: list[tuple[int, str, int]],
    *,
    fps: int = FPS,
) -> Path:
    """Build a 1080x1920 MP4 with smooth blur bands overlaid on specified frame indices.

    Each spec is (frame_index, edge, band_px) where edge is top/bottom/left/right.
    """
    src = _base_organic(fps, max(n_frames, 24 if fps == 8 else fps * 3))
    if not specs:
        _run_ffmpeg([
            "-threads", "1", "-i", str(src),
            "-vf", "format=yuv420p",
            "-frames:v", str(n_frames),
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-g", "1",
            str(out),
        ])
        return out

    grouped: dict[tuple[str, int], list[int]] = {}
    for idx, edge, px in specs:
        grouped.setdefault((edge, px), []).append(idx)

    items = list(grouped.items())
    parts = [f"[0:v]split={len(items) + 1}[base]" + "".join(f"[s{i}]" for i in range(len(items)))]
    cur = "base"
    for i, ((edge, px), indices) in enumerate(items):
        if edge == "top":
            cw, ch, cx, cy = W, px, 0, 0
        elif edge == "bottom":
            cw, ch, cx, cy = W, px, 0, H - px
        elif edge == "left":
            cw, ch, cx, cy = px, H, 0, 0
        elif edge == "right":
            cw, ch, cx, cy = px, H, W - px, 0
        else:
            raise ValueError(f"unknown edge: {edge}")
        enable = "+".join(f"eq(n,{idx})" for idx in indices)
        parts.append(f"[s{i}]crop={cw}:{ch}:{cx}:{cy},boxblur=28:5[b{i}]")
        nxt = f"v{i}"
        parts.append(f"[{cur}][b{i}]overlay={cx}:{cy}:enable='{enable}'[{nxt}]")
        cur = nxt
    parts.append(f"[{cur}]format=yuv420p[out]")
    _run_ffmpeg([
        "-threads", "1", "-i", str(src),
        "-filter_complex", ";".join(parts), "-map", "[out]",
        "-frames:v", str(n_frames),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-g", "1",
        str(out),
    ])
    return out


# ===========================================================================
# Group 1: "Two consecutive samples" both ways
# ===========================================================================

@pytest.mark.allow_ffmpeg
@pytest.mark.parametrize("edge", ["top", "bottom", "left", "right"])
def test_group1_thin_border_one_sample_allowed_two_consecutive_fail(tmp_path: Path, edge: str):
    """A thin border (< 4 inspection px = 18 full px) passes on one sample and fails on two in a row."""
    thin_px = 3 * SCALE  # 3 inspection pixels (< 4)

    one_hit = _make_border_frames(tmp_path / f"thin_one_{edge}.mp4", 8, [(3, edge, thin_px)])
    res_one = picture_qc.measure(one_hit)
    assert res_one["passed"] is True, f"single-sample thin border on {edge} must pass: {res_one}"
    assert res_one["frames_checked"] == 8
    assert not res_one.get("violations")

    two_hits = _make_border_frames(
        tmp_path / f"thin_two_{edge}.mp4",
        8,
        [(3, edge, thin_px), (4, edge, thin_px)],
    )
    res_two = picture_qc.measure(two_hits)
    assert res_two["passed"] is False, f"two consecutive thin borders on {edge} must fail: {res_two}"
    assert res_two["frames_checked"] == 8
    viols = res_two.get("violations") or []
    assert any(v["edge"] == edge and v["kind"] == "border" and v["time_s"] == _sample_time(3) for v in viols), (
        f"expected first violation at t={_sample_time(3)} on {edge}: {res_two}"
    )
    assert str(res_two.get("reason") or "").strip()


@pytest.mark.allow_ffmpeg
@pytest.mark.parametrize("edge", ["top", "bottom"])
def test_group1_blur_band_one_sample_allowed_two_consecutive_fail(tmp_path: Path, edge: str):
    """A blur band passes on exactly one sample and fails on two consecutive samples at the same edge and depth."""
    band_px = 30 * SCALE  # 180 full px -> 30 inspection px

    one_hit = _make_blur_frames(tmp_path / f"blur_one_{edge}.mp4", 8, [(2, edge, band_px)])
    res_one = picture_qc.measure(one_hit)
    assert res_one["passed"] is True, f"single-sample blur band on {edge} must pass: {res_one}"
    assert res_one["frames_checked"] == 8
    assert not res_one.get("violations")

    two_hits = _make_blur_frames(
        tmp_path / f"blur_two_{edge}.mp4",
        8,
        [(2, edge, band_px), (3, edge, band_px)],
    )
    res_two = picture_qc.measure(two_hits)
    assert res_two["passed"] is False, f"two consecutive blur bands on {edge} must fail: {res_two}"
    assert res_two["frames_checked"] == 8
    viols = res_two.get("violations") or []
    assert any(v["edge"] == edge and v["kind"] == "blur band" and v["time_s"] == _sample_time(2) for v in viols), (
        f"expected first blur violation at t={_sample_time(2)} on {edge}: {res_two}"
    )
    assert str(res_two.get("reason") or "").strip()


@pytest.mark.allow_ffmpeg
def test_group1_repeating_nonconsecutive_thin_and_blur_hits_allowed(tmp_path: Path):
    """Repeated thin borders or blur bands with clean samples between them pass, however often they repeat."""
    n_frames = 14  # 1.75s (< 2s), 7 separate hits on every even sample
    even_indices = list(range(0, n_frames, 2))
    assert len(even_indices) == 7

    thin_mp4 = _make_border_frames(
        tmp_path / "thin_repeating_isolated.mp4",
        n_frames,
        [(i, "top", 3 * SCALE) for i in even_indices],
    )
    res_thin = picture_qc.measure(thin_mp4)
    assert res_thin["passed"] is True, f"7 isolated thin hits with clean gaps must pass: {res_thin}"
    assert res_thin["frames_checked"] == n_frames

    blur_mp4 = _make_blur_frames(
        tmp_path / "blur_repeating_isolated.mp4",
        n_frames,
        [(i, "top", 30 * SCALE) for i in even_indices],
    )
    res_blur = picture_qc.measure(blur_mp4)
    assert res_blur["passed"] is True, f"7 isolated blur hits with clean gaps must pass: {res_blur}"
    assert res_blur["frames_checked"] == n_frames


@pytest.mark.allow_ffmpeg
def test_group1_edge_change_between_neighbours_allowed(tmp_path: Path):
    """Consecutive hits that change edge (top then bottom, or left then right) are allowed."""
    thin_swap = _make_border_frames(
        tmp_path / "thin_edge_swap.mp4",
        10,
        [
            (1, "top", 3 * SCALE),
            (2, "bottom", 3 * SCALE),
            (3, "left", 3 * SCALE),
            (4, "right", 3 * SCALE),
            (5, "top", 3 * SCALE),
            (6, "bottom", 3 * SCALE),
        ],
    )
    res_thin = picture_qc.measure(thin_swap)
    assert res_thin["passed"] is True, f"edge-changing thin hits must pass: {res_thin}"
    assert res_thin["frames_checked"] == 10

    blur_swap = _make_blur_frames(
        tmp_path / "blur_edge_swap.mp4",
        8,
        [
            (1, "top", 30 * SCALE),
            (2, "bottom", 30 * SCALE),
            (3, "top", 30 * SCALE),
            (4, "bottom", 30 * SCALE),
        ],
    )
    res_blur = picture_qc.measure(blur_swap)
    assert res_blur["passed"] is True, f"edge-changing blur hits must pass: {res_blur}"
    assert res_blur["frames_checked"] == 8


@pytest.mark.allow_ffmpeg
def test_group1_depth_change_threshold_between_neighbours(tmp_path: Path):
    """Consecutive hits on the same edge fail within 2 inspection pixels and pass when depth jumps over 2 pixels."""
    # Thin border depth 2 -> 3 inspection pixels (diff = 1 <= 2) must fail.
    thin_close = _make_border_frames(
        tmp_path / "thin_depth_2_to_3.mp4",
        8,
        [(2, "top", 2 * SCALE), (3, "top", 3 * SCALE)],
    )
    res_thin_close = picture_qc.measure(thin_close)
    assert res_thin_close["passed"] is False, f"thin depth 2 -> 3 (diff 1 <= 2) must fail: {res_thin_close}"
    assert res_thin_close["violations"][0]["time_s"] == _sample_time(2)

    # Blur band depth 30 -> 31 inspection pixels (diff = 1 <= 2) must fail.
    blur_close = _make_blur_frames(
        tmp_path / "blur_depth_close.mp4",
        8,
        [(2, "top", 30 * SCALE), (3, "top", 31 * SCALE)],
    )
    res_blur_close = picture_qc.measure(blur_close)
    assert res_blur_close["passed"] is False, f"blur depth diff <= 2 must fail: {res_blur_close}"
    assert res_blur_close["violations"][0]["time_s"] == _sample_time(2)

    # Blur band depth jumping by 6 inspection pixels (30 -> 36 -> 30 -> 36, each step > 2) must pass.
    blur_jump = _make_blur_frames(
        tmp_path / "blur_depth_jump.mp4",
        8,
        [
            (1, "top", 30 * SCALE),
            (2, "top", 36 * SCALE),
            (3, "top", 30 * SCALE),
            (4, "top", 36 * SCALE),
        ],
    )
    res_blur_jump = picture_qc.measure(blur_jump)
    assert res_blur_jump["passed"] is True, f"blur depth change > 2 inspection px must pass: {res_blur_jump}"
    assert res_blur_jump["frames_checked"] == 8


@pytest.mark.allow_ffmpeg
@seed(SEED)
@_prop(8)
@given(
    kind=st.sampled_from(["thin_border", "blur_band"]),
    pattern=st.lists(st.booleans(), min_size=4, max_size=12),
)
def test_group1_on_off_pattern_matches_independent_model(tmp_path_factory, kind: str, pattern: list[bool]):
    """Hypothesis property over generated on/off patterns (each clip < 2s) matched against an independent PD2 model."""
    assert len(pattern) / SAMPLE_HZ < 2.0
    d = tmp_path_factory.mktemp("pd2_g1_model")
    tag = "".join("1" if bit else "0" for bit in pattern)
    out = d / f"{kind}_{tag}.mp4"

    if kind == "thin_border":
        specs = [(i, "top", 3 * SCALE) for i, on in enumerate(pattern) if on]
        _make_border_frames(out, len(pattern), specs)
        expected_kind = "border"
    else:
        specs = [(i, "top", 30 * SCALE) for i, on in enumerate(pattern) if on]
        _make_blur_frames(out, len(pattern), specs)
        expected_kind = "blur band"

    expected_passed, expected_first_time = _independent_on_off_model(pattern)
    res = picture_qc.measure(out)

    assert res["frames_checked"] == len(pattern), f"pattern={tag} kind={kind} res={res}"
    assert res["passed"] is expected_passed, (
        f"model mismatch for kind={kind} pattern={tag}: expected passed={expected_passed}, got {res}"
    )
    if not expected_passed:
        viols = res.get("violations") or []
        assert any(
            v["edge"] == "top" and v["kind"] == expected_kind and v["time_s"] == expected_first_time
            for v in viols
        ), f"first violation time mismatch for kind={kind} pattern={tag}: expected t={expected_first_time}, got {res}"
    else:
        assert not res.get("violations"), f"clean/isolated pattern {tag} must have no violations: {res}"


# ===========================================================================
# Group 2: "Through the end"
# ===========================================================================

def _expected_sample_count(n_frames: int, fps: int) -> int:
    """Number of 8 Hz samples through the end of a clip of length n_frames / fps."""
    return math.ceil((n_frames / fps) * SAMPLE_HZ - 1e-9)


def _make_tail_deep_border(
    out: Path,
    n_frames: int,
    fps: int,
    tail_samples: int,
    edge: str = "top",
    px: int = 12 * SCALE,  # 12 inspection px (>= 4, unambiguously deep)
) -> tuple[Path, int, int]:
    """Build a clip that is clean until the last `tail_samples` samples, then shows a deep solid border."""
    total_samples = _expected_sample_count(n_frames, fps)
    first_bad_sample = total_samples - tail_samples
    assert first_bad_sample >= 1, (n_frames, fps, tail_samples)
    start_frame = math.floor(first_bad_sample * fps / SAMPLE_HZ)

    src = _base_organic(fps, max(n_frames, fps * 3))
    if edge == "top":
        x, y, w, h = 0, 0, W, px
    elif edge == "bottom":
        x, y, w, h = 0, H - px, W, px
    elif edge == "left":
        x, y, w, h = 0, 0, px, H
    elif edge == "right":
        x, y, w, h = W - px, 0, px, H
    else:
        raise ValueError(f"unknown edge: {edge}")

    vf = f"drawbox=x={x}:y={y}:w={w}:h={h}:color=black@1.0:t=fill:enable='gte(n,{start_frame})',format=yuv420p"
    _run_ffmpeg([
        "-threads", "1", "-i", str(src),
        "-vf", vf,
        "-frames:v", str(n_frames),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-g", "1",
        str(out),
    ])
    return out, total_samples, first_bad_sample


_THROUGH_END_CASES = [
    # (n_frames, fps, edge) -- whole-sample lengths and non-whole-sample lengths
    (24, 24, "top"),     # 1.000s -> 8.00 samples (whole)
    (25, 24, "bottom"),  # 1.042s -> 8.33 samples -> 9 samples (non-whole)
    (32, 24, "left"),    # 1.333s -> 10.67 samples -> 11 samples (non-whole)
    (33, 30, "right"),   # 1.100s -> 8.80 samples -> 9 samples (non-whole)
    (47, 30, "top"),     # 1.567s -> 12.53 samples -> 13 samples (non-whole)
    (20, 8, "bottom"),   # 2.500s -> 20.00 samples (whole, longer)
]


@pytest.mark.allow_ffmpeg
def test_group2_frames_checked_matches_sample_count_across_lengths(tmp_path: Path):
    """frames_checked equals the exact number of 8 Hz samples for whole and non-whole-sample clip lengths."""
    for n_frames, fps, _edge in _THROUGH_END_CASES:
        expected = _expected_sample_count(n_frames, fps)
        src = _base_organic(fps, max(n_frames, fps * 3))
        clip_mp4 = tmp_path / f"clean_{fps}fps_{n_frames}f.mp4"
        _run_ffmpeg([
            "-threads", "1", "-i", str(src),
            "-vf", "format=yuv420p",
            "-frames:v", str(n_frames),
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-g", "1",
            str(clip_mp4),
        ])
        res = picture_qc.measure(clip_mp4)
        assert res["passed"] is True, f"clean clip {n_frames}/{fps}s failed: {res}"
        assert res["frames_checked"] == expected, (
            f"frames_checked mismatch for {n_frames}/{fps}s ({n_frames / fps:.4f}s): "
            f"expected {expected}, got {res}"
        )


@pytest.mark.allow_ffmpeg
@pytest.mark.parametrize("tail_samples", [1, 2, 3])
def test_group2_deep_border_only_in_last_samples_fails_through_the_end(tmp_path: Path, tail_samples: int):
    """A deep border appearing only in the last 1, 2, or 3 samples fails for whole and non-whole lengths."""
    for n_frames, fps, edge in _THROUGH_END_CASES:
        out, total_samples, first_bad_sample = _make_tail_deep_border(
            tmp_path / f"tail{tail_samples}_{fps}fps_{n_frames}f_{edge}.mp4",
            n_frames,
            fps,
            tail_samples,
            edge=edge,
        )
        res = picture_qc.measure(out)
        assert res["frames_checked"] == total_samples, (
            f"frames_checked mismatch for tail={tail_samples} {n_frames}/{fps}s: "
            f"expected {total_samples}, got {res}"
        )
        assert res["passed"] is False, (
            f"deep border in last {tail_samples} sample(s) of {n_frames}/{fps}s on {edge} slipped through: {res}"
        )
        expected_time = _sample_time(first_bad_sample)
        viols = res.get("violations") or []
        assert any(
            v["edge"] == edge and v["kind"] == "border" and v["time_s"] == expected_time
            for v in viols
        ), (
            f"expected violation on {edge} at t={expected_time} (sample {first_bad_sample}/{total_samples}) "
            f"for {n_frames}/{fps}s tail={tail_samples}, got {res}"
        )
        assert str(res.get("reason") or "").strip()


# ===========================================================================
# Group 3: "The post check measures the file again."
# ===========================================================================

_FULLSCREEN_BRIEF = "Full screen 9:16 required. No borders or blur fill."


@functools.lru_cache(maxsize=2)
def _g3_fixture_clips() -> tuple[Path, Path]:
    """One clean 1080x1920 MP4 and one banded 1080x1920 MP4 reused across Group 3 tests."""
    good = _BASE_DIR / "g3_good_fullscreen.mp4"
    banded = _BASE_DIR / "g3_banded_fullscreen.mp4"
    _make_border_frames(good, 8, [])
    _make_blur_frames(banded, 8, [(i, "top", 30 * SCALE) for i in range(8)] + [(i, "bottom", 30 * SCALE) for i in range(8)])
    assert picture_qc.measure(good)["passed"] is True
    assert picture_qc.measure(banded)["passed"] is False
    return good, banded


def _write_evidence_state(clip_path: Path, state: str) -> None:
    import json
    from unpaidkit import VISIBLE

    ev_path = clip_path.with_suffix(".evidence.json")
    if state == "missing":
        ev_path.unlink(missing_ok=True)
    elif state == "passed":
        ev_path.write_text(
            json.dumps({"layers": VISIBLE, "picture_check": {"passed": True, "frames_checked": 8}}),
            encoding="utf-8",
        )
    elif state == "no_picture_check":
        ev_path.write_text(json.dumps({"layers": VISIBLE}), encoding="utf-8")
    elif state == "damaged":
        ev_path.write_text("{corrupt json: [unclosed", encoding="utf-8")
    elif state == "failed":
        ev_path.write_text(
            json.dumps({
                "layers": VISIBLE,
                "picture_check": {
                    "passed": False,
                    "frames_checked": 8,
                    "edge": "top",
                    "kind": "blur band",
                    "time_s": 0.0,
                    "violations": [{"edge": "top", "kind": "blur band", "time_s": 0.0}],
                    "reason": "Full-screen rule failed: blur band at the top edge around 0 seconds.",
                },
                "exclude_reason": "Full-screen rule failed: blur band at the top edge around 0 seconds.",
            }),
            encoding="utf-8",
        )
    else:
        raise ValueError(f"unknown evidence state: {state}")


def _seed_fullscreen_clip(world, name: str, mp4_src: Path, *, evidence_state: str) -> tuple[str, Path]:
    import hashlib
    import json
    from loopkit import seed_ready_clip
    from unpaidkit import distinct_line, phash_of

    cid = world.campaign("fs-ig", "instagram", brief_text=_FULLSCREEN_BRIEF)
    clip_path = world.dir / f"{name}.mp4"
    shutil.copy2(mp4_src, clip_path)
    world._n += 1
    clip_id = str(
        seed_ready_clip(
            world.env,
            campaign_id=cid,
            path=clip_path,
            platform="instagram",
            hook=distinct_line(2000 + world._n),
        )
    )
    payload = json.loads(world.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])
    payload.update(id=clip_id, score=90.0, phash=phash_of(name))
    world.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(payload), 90.0, clip_id))
    world.conn.commit()
    _write_evidence_state(clip_path, evidence_state)
    world.names[hashlib.sha256(clip_path.read_bytes()).hexdigest()] = clip_id
    return clip_id, clip_path


def _assert_reason_names_picture(reason: str) -> None:
    low = str(reason or "").lower()
    assert any(tok in low for tok in ("full-screen", "picture", "blur band", "border")), (
        f"refusal reason must name the picture problem, got: {reason!r}"
    )


@pytest.mark.allow_ffmpeg
def test_group3_post_stage_control_posts_unchanged_good_file(make_env, monkeypatch, tmp_path: Path):
    """Required control: loop.post_stage actually posts the unchanged good file via the stand-in poster."""
    import hashlib
    from autoclip import loop
    from unpaidkit import World, account

    good_mp4, _banded_mp4 = _g3_fixture_clips()
    w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram")])
    try:
        clip_id, clip_path = _seed_fullscreen_clip(w, "control-stage", good_mp4, evidence_state="passed")
        actions = loop.post_stage(w.conn, w.cfg, w.now, account_id="ig1")
        assert len(actions) == 1 and actions[0].get("status") == "published", f"control failed to post: {actions}"
        assert len(w.site.live) == 1, f"stand-in poster did not record live upload: {w.site.live}"
        assert w.site.live[0]["sha"] == hashlib.sha256(clip_path.read_bytes()).hexdigest()
        assert w.rows("SELECT status FROM clips WHERE id=?", (clip_id,)) == [("posted",)]
    finally:
        w.conn.close()


@pytest.mark.allow_ffmpeg
@pytest.mark.parametrize("evidence_state", ["passed", "missing", "no_picture_check", "damaged"])
def test_group3_post_stage_blocks_replaced_banded_file_across_evidence_states(
    make_env, monkeypatch, tmp_path: Path, evidence_state: str
):
    """Replacing a clip on disk with a banded video is blocked by loop.post_stage regardless of stored evidence."""
    from autoclip import db, loop
    from unpaidkit import World, account

    good_mp4, banded_mp4 = _g3_fixture_clips()
    w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram")])
    try:
        clip_id, clip_path = _seed_fullscreen_clip(
            w, f"replaced-stage-{evidence_state}", good_mp4, evidence_state=evidence_state
        )
        # Replace the file on disk AFTER creation with a banded video.
        shutil.copy2(banded_mp4, clip_path)

        actions = loop.post_stage(w.conn, w.cfg, w.now, account_id="ig1")
        assert w.site.attempts == [], f"stand-in poster must never be called for banded file ({evidence_state}): {w.site.attempts}"
        assert w.site.live == []
        assert actions and actions[0]["action"] == "skip", f"expected skip action ({evidence_state}): {actions}"
        _assert_reason_names_picture(actions[0].get("reason", ""))
        assert w.rows("SELECT status FROM clips WHERE id=?", (clip_id,)) == [("excluded",)]
        excl_reason = db.kv_get(w.conn, f"exclude_reason:{clip_id}") or ""
        _assert_reason_names_picture(excl_reason)
    finally:
        w.conn.close()


@pytest.mark.allow_ffmpeg
def test_group3_post_stage_posts_good_file_even_when_stored_evidence_says_failed(
    make_env, monkeypatch, tmp_path: Path
):
    """Reverse case: stored evidence says picture check failed, but the file on disk is now good so post_stage posts it."""
    import hashlib
    from autoclip import loop
    from unpaidkit import World, account

    good_mp4, _banded_mp4 = _g3_fixture_clips()
    w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram")])
    try:
        clip_id, clip_path = _seed_fullscreen_clip(w, "reverse-stage", good_mp4, evidence_state="failed")
        actions = loop.post_stage(w.conn, w.cfg, w.now, account_id="ig1")
        assert len(actions) == 1 and actions[0].get("status") == "published", (
            f"good file with stale failed evidence must still post: {actions}"
        )
        assert len(w.site.live) == 1
        assert w.site.live[0]["sha"] == hashlib.sha256(clip_path.read_bytes()).hexdigest()
        assert w.rows("SELECT status FROM clips WHERE id=?", (clip_id,)) == [("posted",)]
    finally:
        w.conn.close()


@pytest.mark.allow_ffmpeg
def test_group3_post_now_control_and_recheck_across_all_evidence_states(
    make_env, monkeypatch, tmp_path: Path
):
    """The post-now path (verb_post_now) posts the control, blocks replaced banded files across all 4 evidence states,
    and posts the reverse case where stored evidence says failed but the file is now good.
    """
    import hashlib
    from autoclip import appbridge
    from unpaidkit import World, account

    good_mp4, banded_mp4 = _g3_fixture_clips()

    # 1. Control: unchanged good file gets posted by verb_post_now.
    w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram")], name="postnow-ctrl")
    try:
        clip_id, clip_path = _seed_fullscreen_clip(w, "pn-ctrl", good_mp4, evidence_state="passed")
        res = appbridge.verb_post_now(w.cfg, clip_id=clip_id, account_id="ig1")
        assert res["ok"] is True and res["outcome"] == "posted", f"post-now control failed: {res}"
        assert len(w.site.live) == 1
        assert w.site.live[0]["sha"] == hashlib.sha256(clip_path.read_bytes()).hexdigest()
    finally:
        w.conn.close()

    # 2. Replaced banded file across every stored evidence state is refused and names the picture.
    for state in ("passed", "missing", "no_picture_check", "damaged"):
        w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram")], name=f"postnow-{state}")
        try:
            clip_id, clip_path = _seed_fullscreen_clip(w, f"pn-{state}", good_mp4, evidence_state=state)
            shutil.copy2(banded_mp4, clip_path)
            res = appbridge.verb_post_now(w.cfg, clip_id=clip_id, account_id="ig1")
            assert res["ok"] is False, f"post-now must refuse banded file ({state}): {res}"
            assert res["code"] == "post_refused", f"expected post_refused ({state}): {res}"
            assert res["outcome"] == "not_posted"
            _assert_reason_names_picture(res.get("reason", ""))
            assert w.site.attempts == [], f"stand-in poster must not run for banded file ({state}): {w.site.attempts}"
        finally:
            w.conn.close()

    # 3. Reverse: stored evidence says failed, file on disk is now good -> verb_post_now posts it.
    w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram")], name="postnow-reverse")
    try:
        clip_id, clip_path = _seed_fullscreen_clip(w, "pn-reverse", good_mp4, evidence_state="failed")
        res = appbridge.verb_post_now(w.cfg, clip_id=clip_id, account_id="ig1")
        assert res["ok"] is True and res["outcome"] == "posted", f"post-now reverse case failed: {res}"
        assert len(w.site.live) == 1
        assert w.site.live[0]["sha"] == hashlib.sha256(clip_path.read_bytes()).hexdigest()
    finally:
        w.conn.close()
