"""Independent tests for like-reminder finishing effect (rules LF1 to LF7).

Written strictly from autoclip/docs/INVARIANTS.md (LF1..LF7) and the public
signatures and docstrings of autoclip.likefx, autoclip.post, and autoclip.config.
Media results are judged directly with ffprobe and decoded RGB frames from ffmpeg.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import math
import multiprocessing
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st
from PIL import Image

from autoclip import clipsterbrief, config, db, likefx
from autoclip.types import Campaign
from conftest import DEFAULT_ACCOUNTS, at, iso, make_campaign

SEED = 20261229
YT_CHANNEL = "UCclipsTwoClipsTwo0-_BB"
TEST_REPO_ROOT = Path(__file__).resolve().parents[2]

PROP_SETTINGS = dict(
    derandomize=True,
    deadline=None,
    database=None,
    suppress_health_check=[
        HealthCheck.function_scoped_fixture,
        HealthCheck.too_slow,
        HealthCheck.filter_too_much,
        HealthCheck.data_too_large,
    ],
)

_VOLUMEDETECT_MAX_RE = re.compile(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB")


# ---------------------------------------------------------------------------
# Independent media oracles (raw ffprobe / ffmpeg, never likefx helpers)
# ---------------------------------------------------------------------------
def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_rate(rate: str | None) -> float:
    if not rate or rate in ("0/0", "N/A"):
        return 0.0
    if "/" in rate:
        num, den = rate.split("/", 1)
        d = float(den)
        return float(num) / d if d else 0.0
    return float(rate)


def _ffprobe_info(path: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    streams = data.get("streams", [])
    vstreams = [s for s in streams if s.get("codec_type") == "video"]
    astreams = [s for s in streams if s.get("codec_type") == "audio"]
    assert vstreams, f"no video stream in {path}"
    vs = vstreams[0]
    fmt = data.get("format", {})
    fps = _parse_rate(vs.get("avg_frame_rate")) or _parse_rate(vs.get("r_frame_rate"))
    dur_raw = fmt.get("duration") or vs.get("duration")
    duration = float(dur_raw) if dur_raw is not None else 0.0
    tags = {k.lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}
    return {
        "width": int(vs["width"]),
        "height": int(vs["height"]),
        "fps": fps,
        "duration": duration,
        "has_audio": bool(astreams),
        "audio_count": len(astreams),
        "tags": tags,
    }


def _audio_stream_md5(path: Path) -> str:
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-c", "copy", "-f", "md5", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _ffmpeg_peak_db(path: Path, *, start_s: float | None = None, duration_s: float | None = None) -> float | None:
    cmd = ["ffmpeg", "-v", "info"]
    if start_s is not None:
        cmd += ["-ss", f"{start_s:.3f}"]
    if duration_s is not None:
        cmd += ["-t", f"{duration_s:.3f}"]
    cmd += ["-i", str(path), "-af", "volumedetect", "-f", "null", "-"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    m = _VOLUMEDETECT_MAX_RE.search(proc.stderr)
    return float(m.group(1)) if m else None


def _decode_frame_rgb(path: Path, timestamp_s: float, width: int, height: int) -> Image.Image:
    proc = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            f"{timestamp_s:.4f}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=True,
    )
    expected = width * height * 3
    assert len(proc.stdout) == expected, f"decoded {len(proc.stdout)} bytes, expected {expected}"
    return Image.frombytes("RGB", (width, height), proc.stdout)


def _region_mean_abs_diff(
    img_a: Image.Image,
    img_b: Image.Image,
    *,
    box: tuple[int, int, int, int] | None = None,
    exclude_box: tuple[int, int, int, int] | None = None,
) -> tuple[float, int]:
    """Return (mean per-channel abs diff, max per-pixel channel diff) over selected pixels."""
    w, h = img_a.size
    assert img_b.size == (w, h)
    pa = img_a.tobytes()
    pb = img_b.tobytes()
    x0, y0, x1, y1 = box if box is not None else (0, 0, w, h)
    ex0, ey0, ex1, ey1 = exclude_box if exclude_box is not None else (-1, -1, -1, -1)
    total = 0
    count = 0
    max_d = 0
    for y in range(max(0, y0), min(h, y1)):
        row_off = y * w * 3
        in_ey = ey0 <= y < ey1
        for x in range(max(0, x0), min(w, x1)):
            if in_ey and ex0 <= x < ex1:
                continue
            off = row_off + x * 3
            d0 = abs(pa[off] - pb[off])
            d1 = abs(pa[off + 1] - pb[off + 1])
            d2 = abs(pa[off + 2] - pb[off + 2])
            total += d0 + d1 + d2
            count += 3
            m = max(d0, d1, d2)
            if m > max_d:
                max_d = m
    return (total / count if count else 0.0), max_d


def _boxes_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


# ---------------------------------------------------------------------------
# Module-scoped real MP4 and MP3 fixtures (generated ONCE per module)
# ---------------------------------------------------------------------------
def _gen_mp4(
    dst: Path,
    *,
    width: int = 160,
    height: int = 284,
    fps: int = 30,
    duration_s: float = 5.0,
    with_audio: bool = True,
    audio_amp: float = 0.5,
    color: str = "0x183048",
) -> Path:
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c={color}:s={width}x{height}:r={fps}:d={duration_s}",
    ]
    if with_audio:
        cmd += [
            "-f",
            "lavfi",
            "-i",
            f"aevalsrc={audio_amp}*sin(2*PI*440*t):s=44100:d={duration_s}",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
        ]
    else:
        cmd += ["-an"]
    cmd += [
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "ultrafast",
        "-movflags",
        "+faststart",
        str(dst),
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return dst


def _gen_mp3(dst: Path, *, duration_s: float = 0.45, amp: float = 0.9, freq: int = 880) -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"aevalsrc={amp}*sin(2*PI*{freq}*t):s=44100:d={duration_s}",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            str(dst),
        ],
        check=True,
        capture_output=True,
    )
    return dst


@pytest.fixture(scope="module")
def media_fixtures(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("likefx_media")
    return {
        "30_audio": _gen_mp4(root / "clip_30_audio.mp4", fps=30, duration_s=5.0, with_audio=True, audio_amp=0.5),
        "30_loud": _gen_mp4(root / "clip_30_loud.mp4", fps=30, duration_s=5.0, with_audio=True, audio_amp=0.92),
        "24_audio": _gen_mp4(root / "clip_24_audio.mp4", fps=24, duration_s=5.0, with_audio=True, audio_amp=0.5),
        "60_silent": _gen_mp4(root / "clip_60_silent.mp4", fps=60, duration_s=5.0, with_audio=False),
        "30_silent": _gen_mp4(root / "clip_30_silent.mp4", fps=30, duration_s=4.5, with_audio=False),
        "short": _gen_mp4(root / "clip_short.mp4", fps=30, duration_s=2.5, with_audio=True),
        "sound_mp3": _gen_mp3(root / "like.mp3", duration_s=0.45, amp=0.9, freq=880),
        "sound_long_mp3": _gen_mp3(root / "like_long.mp3", duration_s=2.5, amp=0.9, freq=660),
    }


@pytest.fixture(scope="module")
def render_cache(tmp_path_factory, media_fixtures) -> dict[tuple[str, str, str, bool], dict[str, Any]]:
    """Cache rendered outputs within the module so ffmpeg renders stay few."""
    out_dir = tmp_path_factory.mktemp("likefx_renders")
    cache: dict[tuple[str, str, str, bool], dict[str, Any]] = {}

    def _get(clip_key: str, platform: str, timing: str, with_sound: bool) -> dict[str, Any]:
        k = (clip_key, platform, timing, with_sound)
        if k not in cache:
            src = media_fixtures[clip_key]
            src_sha_before = _sha256(src)
            src_info = _ffprobe_info(src)
            src_audio_md5 = _audio_stream_md5(src) if src_info["has_audio"] else None
            dst = out_dir / f"{clip_key}_{platform}_{timing}_{'sfx' if with_sound else 'nosfx'}.mp4"
            res = likefx.apply_like_fx(
                src,
                dst,
                platform,
                timing,
                sound_path=media_fixtures["sound_mp3"] if with_sound else None,
            )
            dst_info = _ffprobe_info(dst)
            dst_audio_md5 = _audio_stream_md5(dst) if dst_info["has_audio"] else None
            dst_peak = _ffmpeg_peak_db(dst) if dst_info["has_audio"] else None
            cache[k] = {
                "src": src,
                "dst": dst,
                "src_sha_before": src_sha_before,
                "src_sha_after": _sha256(src),
                "src_info": src_info,
                "dst_info": dst_info,
                "src_audio_md5": src_audio_md5,
                "dst_audio_md5": dst_audio_md5,
                "dst_peak": dst_peak,
                "result": res,
            }
        return cache[k]

    return {"get": _get, "items": cache}


# ---------------------------------------------------------------------------
# Multiprocessing worker for LF4 (module top-level so macOS spawn can pickle)
# ---------------------------------------------------------------------------
def _mp_reserve_worker(
    home_str: str,
    key: str,
    clip_id: str,
    timing: str,
    limit: int,
    barrier: Any,
    out_queue: Any,
) -> None:
    try:
        cfg = config.Config(home=Path(home_str))
        conn = db.connect(cfg, timeout_s=30.0)
        try:
            barrier.wait(timeout=20.0)
            granted = likefx.reserve_trial_slot(
                conn,
                idempotency_key=key,
                clip_id=clip_id,
                timing=timing,
                limit=limit,
            )
            out_queue.put((key, bool(granted), None))
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        out_queue.put((key, False, repr(exc)))


# ---------------------------------------------------------------------------
# Helpers for DB seeding in LF4 / LF6 / post() integration tests
# ---------------------------------------------------------------------------
def _insert_pending_post(
    conn: sqlite3.Connection,
    *,
    key: str,
    clip_id: str,
    account_id: str = "ig1",
    platform: str = "instagram",
    video_path: str = "/tmp/clip.mp4",
    campaign_id: str = "cr-1",
    status: str = "pending",
) -> None:
    sha = f"sha-{clip_id}"
    conn.execute(
        "INSERT OR IGNORE INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
        (sha, campaign_id, video_path + ".src", iso(at(1, 0))),
    )
    conn.execute(
        "INSERT OR IGNORE INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (clip_id, campaign_id, sha, video_path, "{}", 85.0, "ready", iso(at(1, 0))),
    )
    conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES (?,?,?,?,?)",
        (clip_id, account_id, platform, key, status),
    )
    conn.commit()


def _active_likefx_rows(conn: sqlite3.Connection) -> list[tuple[str, str | None, str | None, str | None]]:
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT idempotency_key, clip_id, status, like_fx_timing FROM posts "
            "WHERE like_fx_timing IN ('end', 'mid') AND COALESCE(status, '') != 'failed_safe'"
        ).fetchall()
    ]


# ===========================================================================
# LF1: Media preservation and audio headroom
# ===========================================================================
@pytest.mark.allow_ffmpeg
@seed(SEED)
@settings(max_examples=4, **PROP_SETTINGS)
@given(
    clip_key=st.sampled_from(["30_audio", "24_audio", "60_silent", "30_silent"]),
    platform=st.sampled_from(["instagram", "youtube"]),
    timing=st.sampled_from(["end", "mid"]),
    with_sound=st.booleans(),
)
def test_LF1_property_media_preservation_and_headroom(
    render_cache, clip_key: str, platform: str, timing: str, with_sound: bool
):
    rec = render_cache["get"](clip_key, platform, timing, with_sound)
    src_info = rec["src_info"]
    dst_info = rec["dst_info"]
    res = rec["result"]

    # Original file is byte-for-byte untouched
    assert rec["src_sha_before"] == rec["src_sha_after"]

    # Dimensions, fps (within 1%), and duration (within 1 / f_in)
    assert dst_info["width"] == src_info["width"]
    assert dst_info["height"] == src_info["height"]
    f_in = src_info["fps"]
    assert abs(dst_info["fps"] - f_in) / f_in <= 0.01
    assert abs(dst_info["duration"] - src_info["duration"]) <= (1.0 / f_in) + 1e-6

    # Frame outside effect window [t_0, t_1]: picture preserved
    t_out = 1.0
    assert t_out < res.window.start_s
    in_outside = _decode_frame_rgb(rec["src"], t_out, src_info["width"], src_info["height"])
    out_outside = _decode_frame_rgb(rec["dst"], t_out, dst_info["width"], dst_info["height"])
    mean_out_diff, _ = _region_mean_abs_diff(in_outside, out_outside)
    assert mean_out_diff < 4.0, f"frame outside window changed too much: mean_diff={mean_out_diff}"

    # Frame inside effect window: overlay visible inside box B and absent outside box B
    t_in = res.window.start_s + res.window.duration_s * 0.45
    in_inside = _decode_frame_rgb(rec["src"], t_in, src_info["width"], src_info["height"])
    out_inside = _decode_frame_rgb(rec["dst"], t_in, dst_info["width"], dst_info["height"])
    box_tuple = (res.box.x0, res.box.y0, res.box.x1, res.box.y1)
    mean_box_diff, max_box_diff = _region_mean_abs_diff(in_inside, out_inside, box=box_tuple)
    mean_bg_diff, _ = _region_mean_abs_diff(in_inside, out_inside, exclude_box=box_tuple)
    assert max_box_diff >= 25 and mean_box_diff >= 2.0, (
        f"overlay not visibly rendered inside box {box_tuple}: mean={mean_box_diff}, max={max_box_diff}"
    )
    assert mean_bg_diff < 4.0, f"overlay leaked outside box {box_tuple}: mean_bg_diff={mean_bg_diff}"

    # Audio handling
    if not src_info["has_audio"]:
        assert not dst_info["has_audio"]
        assert res.used_sound is False
    elif not with_sound:
        assert dst_info["has_audio"]
        assert res.used_sound is False
        assert rec["dst_audio_md5"] == rec["src_audio_md5"], "audio must be copied bit-for-bit when sound is absent"
    else:
        assert dst_info["has_audio"]
        assert res.used_sound is True
        assert rec["dst_peak"] is not None
        assert rec["dst_peak"] <= 0.0, f"audio clipped above 0 dBFS: {rec['dst_peak']}"
        assert rec["dst_peak"] > -30.0, f"original audio became silent: {rec['dst_peak']}"


@pytest.mark.allow_ffmpeg
def test_LF1_24_30_60_fps_preservation(render_cache):
    for clip_key, expected_fps in (("24_audio", 24.0), ("30_audio", 30.0), ("60_silent", 60.0)):
        rec = render_cache["get"](clip_key, "instagram", "end", False)
        dst_info = rec["dst_info"]
        src_info = rec["src_info"]
        assert (dst_info["width"], dst_info["height"]) == (160, 284)
        assert abs(dst_info["fps"] - expected_fps) / expected_fps <= 0.01
        assert abs(dst_info["duration"] - src_info["duration"]) <= (1.0 / src_info["fps"]) + 1e-6


@pytest.mark.allow_ffmpeg
def test_LF1_loud_audio_plus_long_sound_never_clips_and_keeps_original_audible(media_fixtures, tmp_path):
    src = media_fixtures["30_loud"]
    sfx = media_fixtures["sound_long_mp3"]
    dst = tmp_path / "loud_mixed.mp4"
    res = likefx.apply_like_fx(src, dst, "youtube", "end", sound_path=sfx)
    assert res.used_sound is True

    peak_total = _ffmpeg_peak_db(dst)
    assert peak_total is not None and peak_total <= 0.0, f"mixed audio exceeded 0 dBFS: {peak_total}"

    # Dry original audio before the effect window stays audible (not crushed to silence)
    peak_before = _ffmpeg_peak_db(dst, start_s=0.2, duration_s=1.5)
    assert peak_before is not None and peak_before > -12.0

    # Audio packets actually changed (sound was mixed, not copied verbatim)
    assert _audio_stream_md5(dst) != _audio_stream_md5(src)


# ===========================================================================
# LF2: Time window and safe placement
# ===========================================================================
@seed(SEED)
@settings(max_examples=150, **PROP_SETTINGS)
@given(
    duration_s=st.floats(min_value=0.0, max_value=120.0, allow_nan=False, allow_infinity=False),
    timing=st.sampled_from(["end", "mid"]),
    fps=st.sampled_from([23.976, 24.0, 25.0, 29.97, 30.0, 60.0]),
    effect_duration_s=st.floats(min_value=0.2, max_value=3.0, allow_nan=False, allow_infinity=False),
)
def test_LF2_property_compute_window_invariants(
    duration_s: float, timing: str, fps: float, effect_duration_s: float
):
    w = likefx.compute_window(duration_s, timing, fps=fps, effect_duration_s=effect_duration_s)
    if duration_s < 3.6 - 1e-9:
        assert w is None, f"clip shorter than 3.6s must not get a window: duration={duration_s}, got={w}"
        return
    if w is None:
        # Must only return None when requested effect_duration_s rounds below 0.60s or no frame-aligned
        # window >= 0.60s fits inside [3.0, duration_s]
        if effect_duration_s >= 0.65:
            min_end = (math.ceil(3.0 * fps) + math.ceil(0.60 * fps)) / fps
            assert duration_s < min_end + 1e-9, (
                f"expected a valid window for duration={duration_s}, fps={fps}, eff={effect_duration_s}"
            )
        return
    assert w.start_s >= 3.0 - 1e-9
    assert 0.60 - 1e-9 <= w.duration_s <= 1.6 + 1e-9
    assert math.isclose(w.end_s, w.start_s + w.duration_s, rel_tol=1e-6, abs_tol=1e-6)
    assert w.end_s <= duration_s + 1e-9
    assert w.n_frames >= 1


@seed(SEED)
@settings(max_examples=120, **PROP_SETTINGS)
@given(
    width=st.integers(min_value=120, max_value=1080),
    height=st.integers(min_value=220, max_value=1920),
    platform=st.sampled_from(["instagram", "youtube"]),
    extra_band_y0=st.one_of(st.none(), st.floats(min_value=0.16, max_value=0.50)),
    extra_box_x0=st.one_of(st.none(), st.floats(min_value=0.0, max_value=0.6)),
)
def test_LF2_property_overlay_box_inside_frame_and_disjoint_from_forbidden(
    width: int,
    height: int,
    platform: str,
    extra_band_y0: float | None,
    extra_box_x0: float | None,
):
    clip_meta: dict[str, Any] = {}
    if extra_band_y0 is not None:
        clip_meta["caption_band"] = (extra_band_y0, min(0.57, extra_band_y0 + 0.08))
    if extra_box_x0 is not None:
        clip_meta["ad_label_box"] = (extra_box_x0, 0.18, min(0.84, extra_box_x0 + 0.2), 0.26)

    box = likefx.compute_overlay_box(width, height, platform=platform, clip_meta=clip_meta or None)
    if box is None:
        return

    assert 0 <= box.x0 < box.x1 <= width
    assert 0 <= box.y0 < box.y1 <= height
    assert box.width == box.height, f"overlay box must be square: {box}"

    b_tuple = (box.x0, box.y0, box.x1, box.y1)
    # Check against LF2 forbidden bands independently derived from INVARIANTS.md ratios
    spec_forbidden = [
        (0, 0, width, int(math.floor(0.16 * height))),
        (0, int(math.ceil(0.58 * height)), width, int(math.floor(0.79 * height))),
        (0, int(math.ceil(0.78 * height)), width, height),
        (int(math.ceil(0.84 * width)), int(math.ceil(0.40 * height)), width, height),
    ]
    for fb in spec_forbidden:
        assert not _boxes_overlap(b_tuple, fb), f"box {box} overlaps LF2 forbidden band {fb} on {width}x{height}"

    # Also check against default_forbidden_boxes including clip_meta entries
    for fb_obj in likefx.default_forbidden_boxes(width, height, clip_meta=clip_meta or None):
        assert not box.intersects(fb_obj), f"box {box} intersects forbidden {fb_obj}"


@pytest.mark.allow_ffmpeg
def test_LF2_very_short_clip_is_rejected_and_left_untouched(media_fixtures, make_env, tmp_path):
    src = media_fixtures["short"]
    sha_before = _sha256(src)
    assert likefx.compute_window(2.5, "end") is None
    assert likefx.compute_window(2.5, "mid") is None

    with pytest.raises(Exception):
        likefx.apply_like_fx(src, tmp_path / "short_out.mp4", "instagram", "end")

    env = make_env()
    env.cfg.like_fx_enabled = True
    _insert_pending_post(env.conn, key="k-short", clip_id="c-short", video_path=str(src))
    returned = likefx.prepare_for_post(
        env.conn,
        env.cfg,
        video_path=src,
        platform="instagram",
        idempotency_key="k-short",
        clip_id="c-short",
        is_warmup=True,
    )
    assert returned == src
    assert _sha256(src) == sha_before
    assert likefx.trial_count(env.conn) == 0
    assert env.rows("SELECT like_fx_timing FROM posts WHERE idempotency_key='k-short'") == [(None,)]


def test_LF2_explicit_clip_meta_forbidden_boxes_avoided():
    w, h = 1080, 1920
    # Block the middle of the safe zone so default placement must relocate or return None
    center_block = (int(0.25 * w), int(0.25 * h), int(0.75 * w), int(0.55 * h))
    clip_meta = {
        "subtitle_box": (0, int(0.50 * h), w, int(0.60 * h)),
        "ad_label_band": (0.14, 0.22),
        "forbidden_boxes": [center_block],
    }
    box = likefx.compute_overlay_box(w, h, platform="instagram", clip_meta=clip_meta)
    if box is not None:
        b = (box.x0, box.y0, box.x1, box.y1)
        assert not _boxes_overlap(b, center_block)
        assert not _boxes_overlap(b, (0, int(0.50 * h), w, int(0.60 * h)))
        assert not _boxes_overlap(b, (0, int(0.14 * h), w, int(0.22 * h)))

    # Covering the entire safe strip [0.16H, 0.58H] forces None
    full_block = {"forbidden_boxes": [(0, int(0.15 * h), w, int(0.60 * h))]}
    assert likefx.compute_overlay_box(w, h, platform="youtube", clip_meta=full_block) is None


# ===========================================================================
# LF3: Off by default, no wording, no copied platform logos
# ===========================================================================
@seed(SEED)
@settings(max_examples=30, **PROP_SETTINGS)
@given(
    platform=st.sampled_from(["instagram", "youtube"]),
    size=st.integers(min_value=48, max_value=240),
    progress=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
)
def test_LF3_property_procedural_frames_valid_rgba_and_transparent_bg(
    platform: str, size: int, progress: float
):
    fn = likefx.render_instagram_frame if platform == "instagram" else likefx.render_youtube_frame
    img = fn(size, progress)
    assert isinstance(img, Image.Image)
    assert img.mode == "RGBA"
    assert img.size == (size, size)
    alpha_band = img.getchannel("A")
    lo, hi = alpha_band.getextrema()
    # Background must remain transparent (not a solid opaque box; allow soft shadow tail at tiny sizes)
    assert lo < 32, f"expected transparent background at size={size}, progress={progress}, min_alpha={lo}"
    if 0.35 <= progress <= 0.65:
        assert hi > 80, f"expected visible procedural animation near mid-progress={progress}, max_alpha={hi}"


def test_LF3_instagram_and_youtube_render_distinct_procedural_animations():
    ig = likefx.render_instagram_frame(160, 0.5)
    yt = likefx.render_youtube_frame(160, 0.5)
    assert ig.tobytes() != yt.tobytes()


def test_LF3_off_by_default_and_prepare_returns_original_without_ffmpeg(make_env, media_fixtures, guards):
    # Note: NO @pytest.mark.allow_ffmpeg, so any ffmpeg/ffprobe launch raises OSError via conftest guards
    bare_cfg = config.Config(home=make_env().home)
    assert bare_cfg.like_fx_enabled is False
    assert bare_cfg.like_fx_trial_limit == 5

    env = make_env(home_name="home_lf3")
    assert env.cfg.like_fx_enabled is False
    src = media_fixtures["30_audio"]
    sha_before = _sha256(src)
    _insert_pending_post(env.conn, key="k-off", clip_id="c-off", video_path=str(src))

    out = likefx.prepare_for_post(
        env.conn,
        env.cfg,
        video_path=src,
        platform="instagram",
        idempotency_key="k-off",
        clip_id="c-off",
        is_warmup=True,
    )
    assert out == src
    assert _sha256(src) == sha_before
    assert guards.proc == []
    assert env.rows("SELECT like_fx_timing FROM posts WHERE idempotency_key='k-off'") == [(None,)]


def test_LF3_no_bundled_logo_image_assets_under_src():
    src_root = TEST_REPO_ROOT / "autoclip" / "src"
    bad_assets = [
        p
        for p in src_root.rglob("*")
        if p.is_file()
        and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif", ".ico"}
        and any(tok in p.name.lower() for tok in ("instagram", "youtube", "like", "heart", "thumb", "logo"))
    ]
    assert bad_assets == [], f"unexpected bundled logo/graphic assets in src: {bad_assets}"


# ===========================================================================
# LF4: Durable trial counter, once per clip, per-post timing record
# ===========================================================================
@seed(SEED)
@settings(max_examples=80, **PROP_SETTINGS)
@given(
    limit=st.integers(min_value=0, max_value=7),
    ops=st.lists(
        st.one_of(
            st.tuples(
                st.just("reserve"),
                st.integers(min_value=1, max_value=10),
                st.sampled_from(["end", "mid"]),
            ),
            st.tuples(
                st.just("finish"),
                st.integers(min_value=0, max_value=15),
                st.sampled_from(["published", "failed_safe", "unknown"]),
            ),
            st.tuples(st.just("reopen"), st.just(0), st.just("")),
        ),
        min_size=1,
        max_size=25,
    ),
)
def test_LF4_property_trial_slot_state_machine(tmp_path_factory, limit: int, ops: list[tuple[str, int, str]]):
    home = tmp_path_factory.mktemp("lf4_sm")
    cfg = config.Config(home=home, like_fx_enabled=True, like_fx_trial_limit=limit)
    conn = db.connect(cfg)
    created_keys: list[str] = []
    seq = 0

    try:
        for op, arg, mode in ops:
            if op == "reopen":
                conn.close()
                conn = db.connect(cfg)
            elif op == "reserve":
                seq += 1
                key = f"k-{seq}"
                clip_id = f"clip-{arg}"
                _insert_pending_post(conn, key=key, clip_id=clip_id)
                created_keys.append(key)

                before_active = _active_likefx_rows(conn)
                before_clips = {r[1] for r in before_active}
                granted = likefx.reserve_trial_slot(
                    conn,
                    idempotency_key=key,
                    clip_id=clip_id,
                    timing=mode,
                    limit=limit,
                )
                expected_grant = len(before_active) < max(0, limit) and clip_id not in before_clips
                assert granted is expected_grant, (
                    f"limit={limit}, before={len(before_active)}, clip={clip_id}, "
                    f"before_clips={before_clips}, granted={granted}"
                )
                row_timing = conn.execute(
                    "SELECT like_fx_timing FROM posts WHERE idempotency_key=?", (key,)
                ).fetchone()[0]
                if granted:
                    assert row_timing == mode
                else:
                    assert row_timing is None
            elif op == "finish" and created_keys:
                key = created_keys[arg % len(created_keys)]
                conn.execute("UPDATE posts SET status=? WHERE idempotency_key=?", (mode, key))
                conn.commit()
                if mode == "failed_safe":
                    likefx.release_trial_slot(conn, key)

            # Invariants after every step
            active = _active_likefx_rows(conn)
            assert len(active) <= max(0, limit)
            assert likefx.trial_count(conn) == len(active)
            active_clips = [r[1] for r in active if r[1] is not None]
            assert len(active_clips) == len(set(active_clips)), f"duplicate clip in active set: {active_clips}"
            for _k, _c, _st, tm in active:
                assert tm in ("end", "mid")
    finally:
        conn.close()


def test_LF4_concurrent_connections_never_exceed_trial_limit(tmp_path):
    cfg = config.Config(home=tmp_path / "conc_threads", like_fx_enabled=True, like_fx_trial_limit=5)
    cfg.home.mkdir()
    setup_conn = db.connect(cfg)
    n_workers = 12
    for i in range(n_workers):
        _insert_pending_post(setup_conn, key=f"tk-{i}", clip_id=f"tc-{i}")
    setup_conn.close()

    barrier = threading.Barrier(n_workers)
    results: list[tuple[str, bool]] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        c = db.connect(cfg, timeout_s=30.0)
        try:
            barrier.wait(timeout=15.0)
            ok = likefx.reserve_trial_slot(
                c,
                idempotency_key=f"tk-{idx}",
                clip_id=f"tc-{idx}",
                timing="end" if idx % 2 == 0 else "mid",
                limit=5,
            )
            with lock:
                results.append((f"tk-{idx}", ok))
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
        finally:
            c.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)

    assert not errors, f"concurrent thread errors: {errors}"
    assert sum(1 for _, ok in results if ok) == 5

    verify_conn = db.connect(cfg)
    try:
        assert likefx.trial_count(verify_conn) == 5
        assert len(_active_likefx_rows(verify_conn)) == 5
    finally:
        verify_conn.close()


def test_LF4_concurrent_processes_never_exceed_limit_or_double_treat_clip(tmp_path):
    # 1) 10 separate OS processes racing for 5 trial slots
    home_a = tmp_path / "mp_limit"
    home_a.mkdir()
    cfg_a = config.Config(home=home_a)
    setup_a = db.connect(cfg_a)
    n_procs = 8
    for i in range(n_procs):
        _insert_pending_post(setup_a, key=f"pk-{i}", clip_id=f"pc-{i}")
    setup_a.close()

    ctx = multiprocessing.get_context("spawn")
    barrier_a = ctx.Barrier(n_procs)
    q_a = ctx.Queue()
    procs_a = [
        ctx.Process(
            target=_mp_reserve_worker,
            args=(str(home_a), f"pk-{i}", f"pc-{i}", "end" if i % 2 == 0 else "mid", 5, barrier_a, q_a),
        )
        for i in range(n_procs)
    ]
    for p in procs_a:
        p.start()
    for p in procs_a:
        p.join(timeout=30.0)
        assert p.exitcode == 0

    out_a = [q_a.get(timeout=5.0) for _ in range(n_procs)]
    errs_a = [err for _, _, err in out_a if err is not None]
    assert not errs_a, f"multiprocess worker errors: {errs_a}"
    assert sum(1 for _, ok, _ in out_a if ok) == 5

    check_a = db.connect(cfg_a)
    try:
        assert likefx.trial_count(check_a) == 5
        assert len(_active_likefx_rows(check_a)) == 5
    finally:
        check_a.close()

    # 2) 6 separate OS processes racing to reserve the SAME clip_id
    home_b = tmp_path / "mp_same_clip"
    home_b.mkdir()
    cfg_b = config.Config(home=home_b)
    setup_b = db.connect(cfg_b)
    n_same = 4
    for i in range(n_same):
        _insert_pending_post(setup_b, key=f"sk-{i}", clip_id="same-clip-42")
    setup_b.close()

    barrier_b = ctx.Barrier(n_same)
    q_b = ctx.Queue()
    procs_b = [
        ctx.Process(
            target=_mp_reserve_worker,
            args=(str(home_b), f"sk-{i}", "same-clip-42", "end", 5, barrier_b, q_b),
        )
        for i in range(n_same)
    ]
    for p in procs_b:
        p.start()
    for p in procs_b:
        p.join(timeout=30.0)
        assert p.exitcode == 0

    out_b = [q_b.get(timeout=5.0) for _ in range(n_same)]
    assert not [err for _, _, err in out_b if err is not None]
    assert sum(1 for _, ok, _ in out_b if ok) == 1

    check_b = db.connect(cfg_b)
    try:
        assert likefx.trial_count(check_b) == 1
        assert likefx.clip_has_like_fx(check_b, "same-clip-42") is True
    finally:
        check_b.close()


def test_LF4_persists_across_restarts_and_failed_safe_returns_while_unknown_keeps(tmp_path):
    home = tmp_path / "restart_db"
    home.mkdir()
    cfg = config.Config(home=home, like_fx_enabled=True, like_fx_trial_limit=5)

    conn = db.connect(cfg)
    for i in range(1, 6):
        _insert_pending_post(conn, key=f"rk-{i}", clip_id=f"rc-{i}")
        assert likefx.reserve_trial_slot(conn, idempotency_key=f"rk-{i}", clip_id=f"rc-{i}", timing="end", limit=5)

    # Mark 1..3 published, 4 unknown, 5 pending
    for i in (1, 2, 3):
        conn.execute("UPDATE posts SET status='published' WHERE idempotency_key=?", (f"rk-{i}",))
    conn.execute("UPDATE posts SET status='unknown' WHERE idempotency_key='rk-4'")
    conn.commit()
    conn.close()

    # Restart (new connection): all 5 still counted, 6th refused
    conn = db.connect(cfg)
    assert likefx.trial_count(conn) == 5
    _insert_pending_post(conn, key="rk-6", clip_id="rc-6")
    assert likefx.reserve_trial_slot(conn, idempotency_key="rk-6", clip_id="rc-6", timing="mid", limit=5) is False

    # Post 5 fails safely -> slot returned, post 6 can now reserve
    conn.execute("UPDATE posts SET status='failed_safe' WHERE idempotency_key='rk-5'")
    conn.commit()
    likefx.release_trial_slot(conn, "rk-5")
    assert likefx.trial_count(conn) == 4
    assert likefx.clip_has_like_fx(conn, "rc-5") is False
    assert likefx.reserve_trial_slot(conn, idempotency_key="rk-6", clip_id="rc-6", timing="mid", limit=5) is True
    assert likefx.trial_count(conn) == 5

    # Unknown post 4 still holds its slot: 7th post cannot reserve
    _insert_pending_post(conn, key="rk-7", clip_id="rc-7")
    assert likefx.reserve_trial_slot(conn, idempotency_key="rk-7", clip_id="rc-7", timing="end", limit=5) is False
    conn.close()


@pytest.mark.allow_ffmpeg
def test_LF4_media_layer_rejects_already_treated_mp4(render_cache, make_env, tmp_path):
    rec = render_cache["get"]("30_audio", "instagram", "end", False)
    treated = rec["dst"]
    # Independently confirm autoclip_likefx container tag exists via ffprobe
    tags = _ffprobe_info(treated)["tags"]
    assert "autoclip_likefx" in tags, f"expected autoclip_likefx metadata tag, got tags={tags}"

    # Second apply_like_fx on already-treated file must raise
    with pytest.raises(Exception):
        likefx.apply_like_fx(treated, tmp_path / "double.mp4", "instagram", "mid")

    # prepare_for_post on already-treated file must skip safely, release slot, and leave file untouched
    sha_before = _sha256(treated)
    env = make_env()
    env.cfg.like_fx_enabled = True
    _insert_pending_post(env.conn, key="k-double", clip_id="c-double", video_path=str(treated))
    out = likefx.prepare_for_post(
        env.conn,
        env.cfg,
        video_path=treated,
        platform="instagram",
        idempotency_key="k-double",
        clip_id="c-double",
        is_warmup=True,
    )
    assert out == treated
    assert _sha256(treated) == sha_before
    assert likefx.trial_count(env.conn) == 0


def test_LF4_choose_trial_timing_and_cross_platform_same_clip_guard(make_env, media_fixtures):
    env = make_env(home_name="lf4_timing")
    env.cfg.like_fx_timing = "end"
    assert likefx.choose_trial_timing(env.cfg, 0) == "end"
    assert likefx.choose_trial_timing(env.cfg, 1) == "end"
    env.cfg.like_fx_timing = "mid"
    assert likefx.choose_trial_timing(env.cfg, 0) == "mid"
    env.cfg.like_fx_timing = "alternate"
    timings = [likefx.choose_trial_timing(env.cfg, i) for i in range(4)]
    assert set(timings) == {"end", "mid"}
    assert timings[0] != timings[1] and timings[1] != timings[2]

    # Same clip_id reserved on instagram cannot reserve again on youtube
    _insert_pending_post(env.conn, key="xp-ig", clip_id="shared-clip-1", account_id="ig1", platform="instagram")
    _insert_pending_post(env.conn, key="xp-yt", clip_id="shared-clip-1", account_id="yt1", platform="youtube")
    assert likefx.reserve_trial_slot(
        env.conn, idempotency_key="xp-ig", clip_id="shared-clip-1", timing="end", limit=5
    ) is True
    assert likefx.reserve_trial_slot(
        env.conn, idempotency_key="xp-yt", clip_id="shared-clip-1", timing="mid", limit=5
    ) is False


# ===========================================================================
# LF5: Campaign rule gate and conservative default on unknown paid rules
# ===========================================================================
_FORBIDDING_PHRASES = [
    "No added graphics or overlays",
    "Do not alter the clip",
    "No overlays or graphics allowed on the video.",
    "Do not add any graphics to the footage.",
]
_BENIGN_PHRASES = [
    "No TikTok watermarks",
    "Add captions and a hook on screen",
    "Clip the best moments from the podcast episode.",
    "Keep clips under 45 seconds and tag @creator.",
]


@seed(SEED)
@settings(max_examples=120, **PROP_SETTINGS)
@given(
    is_warmup=st.booleans(),
    is_unpaid=st.booleans(),
    has_campaign=st.booleans(),
    paid_flag=st.sampled_from([True, False, None]),
    cpm=st.sampled_from([0.0, 2.5]),
    brief=st.sampled_from(["", "   ", *_BENIGN_PHRASES, *_FORBIDDING_PHRASES]),
    rules_text=st.sampled_from([None, "", "   ", *_BENIGN_PHRASES, *_FORBIDDING_PHRASES]),
)
def test_LF5_property_campaign_gate_invariants(
    is_warmup: bool,
    is_unpaid: bool,
    has_campaign: bool,
    paid_flag: bool | None,
    cpm: float,
    brief: str,
    rules_text: str | None,
):
    camp = (
        make_campaign(
            id="camp-prop",
            title="Daily Podcast",
            brief_text=brief,
            cpm_by_platform={"instagram": cpm} if cpm > 0 else {},
            platform_rates_usd={"instagram": cpm} if cpm > 0 else {},
        )
        if has_campaign
        else None
    )
    allowed, reason = likefx.campaign_allows_like_fx(
        camp, rules_text, paid=paid_flag, is_warmup=is_warmup, is_unpaid=is_unpaid
    )
    assert isinstance(allowed, bool)
    assert isinstance(reason, str) and len(reason) > 0

    if is_warmup or is_unpaid:
        assert allowed is True
        return
    if camp is None:
        assert allowed is False
        return

    is_paid_effective = paid_flag if paid_flag is not None else (cpm > 0)
    if is_paid_effective:
        if rules_text is None:
            assert allowed is False
            return
        if not brief.strip() and not rules_text.strip():
            assert allowed is False
            return

    if brief in _FORBIDDING_PHRASES or rules_text in _FORBIDDING_PHRASES:
        assert allowed is False


@pytest.mark.parametrize(
    "wording, expected_allowed",
    [
        ("No added graphics or overlays", False),
        ("Do not alter the clip", False),
        ("No TikTok watermarks", True),
        ("Add captions and a hook on screen", True),
    ],
)
def test_LF5_real_wording_examples_in_rules_and_brief(wording: str, expected_allowed: bool):
    # Wording in rules_text
    camp_a = make_campaign(id="lf5-a", title="Creator Show", brief_text="Post vertical clips.")
    allowed_a, reason_a = likefx.campaign_allows_like_fx(camp_a, wording, paid=True)
    assert allowed_a is expected_allowed, f"rules_text={wording!r}: got ({allowed_a}, {reason_a!r})"

    # Wording in campaign.brief_text with benign rules_text
    camp_b = make_campaign(id="lf5-b", title="Creator Show", brief_text=wording)
    allowed_b, reason_b = likefx.campaign_allows_like_fx(camp_b, "Follow brand tone.", paid=True)
    assert allowed_b is expected_allowed, f"brief_text={wording!r}: got ({allowed_b}, {reason_b!r})"


def test_LF5_paid_unknown_rules_and_incomplete_clipster_brief_are_refused():
    camp = make_campaign(id="lf5-unk", brief_text="Clip podcast highlights.")
    # Paid with rules_text=None -> unknown rules -> refused
    ok_none, _ = likefx.campaign_allows_like_fx(camp, None, paid=True)
    assert ok_none is False

    # Paid with both brief_text and rules_text blank -> unknown rules -> refused
    blank_camp = make_campaign(id="lf5-blank", brief_text="   ")
    ok_blank, _ = likefx.campaign_allows_like_fx(blank_camp, "  ", paid=True)
    assert ok_blank is False

    # Missing campaign object on paid post -> refused
    ok_no_camp, _ = likefx.campaign_allows_like_fx(None, "Add captions", paid=True)
    assert ok_no_camp is False

    # Incomplete Clipster brief -> refused
    incomplete_snap = clipsterbrief.snapshot(
        [clipsterbrief.row("do", "Add captions and a hook on screen")],
        complete=False,
    )
    clipster_camp = make_campaign(
        id="lf5-clipster-inc",
        source="clipster",
        brief_text="Add captions and a hook on screen",
        score_factors={"clipster_brief": incomplete_snap},
    )
    ok_inc, _ = likefx.campaign_allows_like_fx(clipster_camp, "Add captions and a hook on screen", paid=True)
    assert ok_inc is False


def test_LF5_prepare_for_post_skips_forbidding_and_unknown_paid_campaigns_without_slot(
    make_env, media_fixtures, guards
):
    # No allow_ffmpeg needed: skipped before ffmpeg runs
    env = make_env()
    env.cfg.like_fx_enabled = True
    src = media_fixtures["30_audio"]
    sha_before = _sha256(src)

    # 1) Forbidding campaign
    forbid_camp = make_campaign(id="c-forbid", brief_text="No added graphics or overlays")
    _insert_pending_post(env.conn, key="k-forbid", clip_id="clip-forbid", video_path=str(src))
    out1 = likefx.prepare_for_post(
        env.conn,
        env.cfg,
        video_path=src,
        platform="instagram",
        idempotency_key="k-forbid",
        clip_id="clip-forbid",
        campaign=forbid_camp,
        rules_text="No added graphics or overlays",
        paid=True,
    )
    assert out1 == src
    assert likefx.trial_count(env.conn) == 0

    # 2) Paid campaign with unknown rules (None)
    unk_camp = make_campaign(id="c-unk", brief_text="Clip the show")
    _insert_pending_post(env.conn, key="k-unk", clip_id="clip-unk", video_path=str(src))
    out2 = likefx.prepare_for_post(
        env.conn,
        env.cfg,
        video_path=src,
        platform="youtube",
        idempotency_key="k-unk",
        clip_id="clip-unk",
        campaign=unk_camp,
        rules_text=None,
        paid=True,
    )
    assert out2 == src
    assert likefx.trial_count(env.conn) == 0
    assert _sha256(src) == sha_before
    assert guards.proc == []


# ===========================================================================
# LF6: Fail-safe original preservation
# ===========================================================================
@seed(SEED)
@settings(max_examples=40, **PROP_SETTINGS)
@given(
    err_kind=st.sampled_from(["missing_ffmpeg", "enospc", "ffmpeg_exit", "permission", "timeout"]),
    platform=st.sampled_from(["instagram", "youtube", "tiktok"]),
    timing=st.sampled_from(["end", "mid"]),
    leave_partial=st.booleans(),
)
def test_LF6_property_prepare_for_post_never_raises_and_cleans_up_on_failure(
    tmp_path_factory,
    monkeypatch,
    media_fixtures,
    err_kind: str,
    platform: str,
    timing: str,
    leave_partial: bool,
):
    work = tmp_path_factory.mktemp("lf6_prop")
    home = work / "home"
    home.mkdir()
    cfg = config.Config(home=home, like_fx_enabled=True, like_fx_trial_limit=5, like_fx_timing=timing)
    conn = db.connect(cfg)
    src = work / "orig.mp4"
    shutil.copy2(media_fixtures["30_audio"], src)
    sha_before = _sha256(src)
    _insert_pending_post(conn, key="k-fail", clip_id="c-fail", platform=platform, video_path=str(src))

    def _boom(input_path, output_path, *_a, **_kw):
        if leave_partial:
            Path(output_path).write_bytes(b"partial-corrupt-mp4")
        if err_kind == "missing_ffmpeg":
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", "ffmpeg")
        if err_kind == "enospc":
            raise OSError(errno.ENOSPC, "No space left on device")
        if err_kind == "ffmpeg_exit":
            raise RuntimeError("ffmpeg exited with code 1")
        if err_kind == "permission":
            raise PermissionError("read-only filesystem")
        raise TimeoutError("ffmpeg timed out")

    monkeypatch.setattr(likefx, "apply_like_fx", _boom)

    try:
        returned = likefx.prepare_for_post(
            conn,
            cfg,
            video_path=src,
            platform=platform,
            idempotency_key="k-fail",
            clip_id="c-fail",
            is_warmup=True,
        )
        assert returned == src
        assert _sha256(src) == sha_before
        assert likefx.trial_count(conn) == 0
        assert conn.execute("SELECT like_fx_timing FROM posts WHERE idempotency_key='k-fail'").fetchone()[0] is None
        expected_derived = likefx.likefx_path_for(src, platform, timing)
        assert not expected_derived.exists(), f"partial output {expected_derived} was not cleaned up"
    finally:
        conn.close()


def test_LF6_apply_like_fx_rejects_same_input_and_output_path(media_fixtures, tmp_path):
    src = tmp_path / "same.mp4"
    shutil.copy2(media_fixtures["30_audio"], src)
    sha_before = _sha256(src)

    with pytest.raises(Exception):
        likefx.apply_like_fx(src, src, "instagram", "end")

    link = tmp_path / "alias.mp4"
    link.symlink_to(src)
    with pytest.raises(Exception):
        likefx.apply_like_fx(src, link, "instagram", "end")

    assert _sha256(src) == sha_before


def test_LF6_missing_ffmpeg_failing_ffmpeg_and_full_disk_in_real_pipeline(
    make_env, media_fixtures, monkeypatch, tmp_path
):
    env = make_env()
    env.cfg.like_fx_enabled = True
    src = tmp_path / "real_orig.mp4"
    shutil.copy2(media_fixtures["30_audio"], src)
    sha_before = _sha256(src)

    # 1) Missing ffmpeg (subprocess raises FileNotFoundError)
    _insert_pending_post(env.conn, key="k-miss", clip_id="c-miss", video_path=str(src))

    def _no_ffmpeg(*_a, **_kw):
        raise FileNotFoundError(errno.ENOENT, "No such file", "ffmpeg")

    monkeypatch.setattr(subprocess, "run", _no_ffmpeg)
    monkeypatch.setattr(subprocess, "Popen", _no_ffmpeg)
    out1 = likefx.prepare_for_post(
        env.conn, env.cfg, video_path=src, platform="instagram",
        idempotency_key="k-miss", clip_id="c-miss", is_warmup=True,
    )
    assert out1 == src
    assert _sha256(src) == sha_before
    assert likefx.trial_count(env.conn) == 0

    # 2) Failing ffmpeg (non-zero exit code)
    _insert_pending_post(env.conn, key="k-badexit", clip_id="c-badexit", video_path=str(src))

    def _bad_run(cmd, *_a, **_kw):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ffmpeg error")

    monkeypatch.setattr(subprocess, "run", _bad_run)
    out2 = likefx.prepare_for_post(
        env.conn, env.cfg, video_path=src, platform="youtube",
        idempotency_key="k-badexit", clip_id="c-badexit", is_warmup=True,
    )
    assert out2 == src
    assert _sha256(src) == sha_before
    assert likefx.trial_count(env.conn) == 0

    # 3) Full disk (ENOSPC during os.replace / file open / subprocess)
    _insert_pending_post(env.conn, key="k-disk", clip_id="c-disk", video_path=str(src))

    def _enospc(*_a, **_kw):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(subprocess, "run", _enospc)
    out3 = likefx.prepare_for_post(
        env.conn, env.cfg, video_path=src, platform="instagram",
        idempotency_key="k-disk", clip_id="c-disk", is_warmup=True,
    )
    assert out3 == src
    assert _sha256(src) == sha_before
    assert likefx.trial_count(env.conn) == 0


# ===========================================================================
# LF7: Out-of-git sound file and silent fallback
# ===========================================================================
@seed(SEED)
@settings(max_examples=40, **PROP_SETTINGS)
@given(
    state=st.sampled_from(["absent", "empty", "non_empty", "decoy_other_name", "decoy_root"]),
    payload=st.binary(min_size=1, max_size=64),
)
def test_LF7_property_sound_path_for_only_uses_home_sfx_like_mp3(
    tmp_path_factory, state: str, payload: bytes
):
    home = tmp_path_factory.mktemp("lf7_snd")
    cfg = config.Config(home=home)
    sfx_dir = home / "sfx"

    if state == "empty":
        sfx_dir.mkdir(parents=True, exist_ok=True)
        (sfx_dir / "like.mp3").write_bytes(b"")
    elif state == "non_empty":
        sfx_dir.mkdir(parents=True, exist_ok=True)
        (sfx_dir / "like.mp3").write_bytes(payload)
    elif state == "decoy_other_name":
        sfx_dir.mkdir(parents=True, exist_ok=True)
        (sfx_dir / "other.mp3").write_bytes(payload)
    elif state == "decoy_root":
        (home / "like.mp3").write_bytes(payload)

    found = likefx.sound_path_for(cfg)
    if state == "non_empty":
        assert found == home / "sfx" / "like.mp3"
    else:
        assert found is None


@pytest.mark.allow_ffmpeg
def test_LF7_absent_empty_sound_and_silent_clip_succeed_with_silent_fallback(
    make_env, media_fixtures, tmp_path
):
    # 1) Absent sfx/like.mp3 in AUTOCLIP_HOME: prepare_for_post succeeds, audio copied bit-for-bit
    env = make_env(home_name="lf7_absent")
    env.cfg.like_fx_enabled = True
    src = tmp_path / "clip_absent_sfx.mp4"
    shutil.copy2(media_fixtures["30_audio"], src)
    _insert_pending_post(env.conn, key="k-nosfx", clip_id="c-nosfx", video_path=str(src))

    assert not (env.home / "sfx" / "like.mp3").exists()
    out = likefx.prepare_for_post(
        env.conn, env.cfg, video_path=src, platform="instagram",
        idempotency_key="k-nosfx", clip_id="c-nosfx", is_warmup=True,
    )
    assert out != src and out.exists()
    assert _audio_stream_md5(out) == _audio_stream_md5(src)

    # 2) Empty (0-byte) sfx/like.mp3: sound_path_for returns None, apply_like_fx falls back silently
    sfx_dir = env.home / "sfx"
    sfx_dir.mkdir(parents=True, exist_ok=True)
    empty_mp3 = sfx_dir / "like.mp3"
    empty_mp3.write_bytes(b"")
    assert likefx.sound_path_for(env.cfg) is None
    dst_empty = tmp_path / "out_empty_sfx.mp4"
    res_empty = likefx.apply_like_fx(src, dst_empty, "youtube", "end", sound_path=empty_mp3)
    assert res_empty.used_sound is False
    assert _audio_stream_md5(dst_empty) == _audio_stream_md5(src)

    # 3) Present sfx/like.mp3 on video-only clip (no audio stream): succeeds with used_sound=False, still video-only
    silent_src = media_fixtures["30_silent"]
    dst_silent = tmp_path / "out_silent_clip.mp4"
    res_silent = likefx.apply_like_fx(
        silent_src, dst_silent, "instagram", "end", sound_path=media_fixtures["sound_mp3"]
    )
    assert res_silent.used_sound is False
    assert _ffprobe_info(dst_silent)["has_audio"] is False


def test_LF7_sound_file_is_not_committed_in_repo():
    matches = list((TEST_REPO_ROOT / "autoclip").rglob("like.mp3"))
    assert matches == [], f"like.mp3 must stay out of git, found: {matches}"


# ===========================================================================
# End-to-end autoclip.post.post() integration tests (IG, YT, TikTok)
# ===========================================================================
def _install_fake_uploaders(monkeypatch, *, script: dict[str, list[str]] | None = None):
    """Simulate browser upload the way existing tests in autoclip/tests (unpaidkit/test_post) do."""
    import autoclip.post as postmod
    from autoclip.post import browser as B
    from autoclip.post import instagram, tiktok, youtube

    recorded: list[dict[str, Any]] = []
    queues = {k: list(v) for k, v in (script or {}).items()}
    counter = [0]

    @contextlib.contextmanager
    def _open_profile(profile_dir, **_k):
        acc = Path(profile_dir).name
        page = SimpleNamespace(
            account=acc,
            url="",
            goto=lambda *a, **k: None,
            wait_for_timeout=lambda *_a: None,
        )
        yield SimpleNamespace(), page

    def _run_upload(platform: str, account: str, video_path: Path | str, mark_unknown):
        p = Path(video_path)
        rec = {
            "platform": platform,
            "account": account,
            "path": p,
            "sha256": _sha256(p),
        }
        recorded.append(rec)
        action = queues[account].pop(0) if queues.get(account) else "ok"
        if action == "fail_safe":
            raise B.StepError("simulated pre-share upload failure")
        if mark_unknown is not None:
            mark_unknown()
        if action == "unknown":
            raise B.ShareUnknown("simulated post-share unknown outcome")
        counter[0] += 1
        code = f"LFPOST{counter[0]:04d}"
        if platform == "instagram":
            url = f"https://www.instagram.com/reel/{code}/"
        elif platform == "youtube":
            url = f"https://www.youtube.com/shorts/{code}"
        else:
            url = f"https://www.tiktok.com/@tt1.clips/video/{counter[0]:010d}"
        return B.Outcome(post_url=url, post_id=code, notes=[])

    monkeypatch.setattr(B, "open_profile", _open_profile)
    monkeypatch.setattr(B, "browser_locks", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(B, "ensure_clear", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)
    monkeypatch.setattr(
        instagram,
        "upload_reel",
        lambda ctx, page, *, video, mark_unknown, **_k: _run_upload("instagram", page.account, video, mark_unknown),
    )
    monkeypatch.setattr(
        youtube,
        "upload_short",
        lambda ctx, page, *, video, mark_unknown, **_k: _run_upload("youtube", page.account, video, mark_unknown),
    )
    monkeypatch.setattr(youtube, "check_short", lambda *_a, **_k: True)
    monkeypatch.setattr(
        tiktok,
        "upload_video",
        lambda ctx, page, *, video_path, mark_unknown=None, **_k: _run_upload(
            "tiktok", page.account, video_path, mark_unknown
        ),
    )
    monkeypatch.setattr(postmod, "public_check", lambda *_a, **_k: True)
    monkeypatch.setattr(postmod, "public_check_detail", lambda *_a, **_k: (True, ""))
    return recorded


def _make_three_platform_env(make_env, home_name: str = "post_env"):
    accounts = [
        {**a, "handle": f"{a['id']}.clips", **({"channel_id": YT_CHANNEL} if a["platform"] == "youtube" else {})}
        for a in DEFAULT_ACCOUNTS
    ] + [
        {
            "id": "tt1",
            "platform": "tiktok",
            "niche": "podcasts",
            "handle": "tt1.clips",
            "created_at": iso(at(0, 0)),
        }
    ]
    return make_env(accounts, home_name=home_name)


@pytest.mark.allow_ffmpeg
def test_post_integration_ig_and_yt_get_likefx_copy_and_tiktok_gets_original(
    make_env, media_fixtures, monkeypatch, tmp_path
):
    import autoclip.post as postmod

    env = _make_three_platform_env(make_env, "post_e2e")
    env.cfg.like_fx_enabled = True
    env.cfg.like_fx_trial_limit = 5
    env.cfg.like_fx_timing = "alternate"

    sfx_dir = env.home / "sfx"
    sfx_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(media_fixtures["sound_mp3"], sfx_dir / "like.mp3")

    camp = make_campaign(
        id="cr-allow",
        title="Open Creator Show",
        platforms=["instagram", "youtube", "tiktok"],
        cpm_by_platform={"instagram": 2.0, "youtube": 2.0, "tiktok": 2.0},
        brief_text="Add captions and a hook on screen",
        required_tags=["#acme"],
        required_mentions=[],
        ends_at="2030-06-30T00:00:00+00:00",
    )
    db.save_campaign(env.conn, camp, status="joined")

    recorded = _install_fake_uploaders(monkeypatch)

    files: dict[str, tuple[Path, str]] = {}
    for plat, acct in (("instagram", "ig1"), ("youtube", "yt1"), ("tiktok", "tt1")):
        p = tmp_path / f"clip_{plat}.mp4"
        shutil.copy2(media_fixtures["30_audio"], p)
        files[plat] = (p, _sha256(p))
        _insert_pending_post(
            env.conn,
            key=f"e2e-{plat}",
            clip_id=f"cid-{plat}",
            account_id=acct,
            platform=plat,
            video_path=str(p),
            campaign_id=camp.id,
        )
        res = postmod.post(
            cfg=env.cfg,
            platform=plat,
            account_id=acct,
            video_path=p,
            caption="#ad Great moment from the episode #acme",
            hashtags=["#acme", "#podcast"],
            cover_path=None,
            idempotency_key=f"e2e-{plat}",
        )
        assert res.status == "published", f"{plat} post failed: {res}"

    by_plat = {r["platform"]: r for r in recorded}

    # Instagram received a treated copy, original untouched
    ig_orig, ig_sha = files["instagram"]
    assert by_plat["instagram"]["path"] != ig_orig
    assert by_plat["instagram"]["path"].exists()
    assert _sha256(ig_orig) == ig_sha
    assert "autoclip_likefx" in _ffprobe_info(by_plat["instagram"]["path"])["tags"]

    # YouTube received a treated copy, original untouched
    yt_orig, yt_sha = files["youtube"]
    assert by_plat["youtube"]["path"] != yt_orig
    assert by_plat["youtube"]["path"].exists()
    assert _sha256(yt_orig) == yt_sha
    assert "autoclip_likefx" in _ffprobe_info(by_plat["youtube"]["path"])["tags"]

    # TikTok received the exact original file untouched and did not take a trial slot
    tt_orig, tt_sha = files["tiktok"]
    assert by_plat["tiktok"]["path"] == tt_orig
    assert by_plat["tiktok"]["sha256"] == tt_sha
    assert _sha256(tt_orig) == tt_sha

    # DB timing records: IG and YT recorded ('end'/'mid'), TikTok NULL, trial count == 2
    rows = dict(env.rows("SELECT idempotency_key, like_fx_timing FROM posts"))
    assert rows["e2e-instagram"] in ("end", "mid")
    assert rows["e2e-youtube"] in ("end", "mid")
    assert rows["e2e-tiktok"] is None
    assert likefx.trial_count(env.conn) == 2


def test_post_integration_off_by_default_uploads_original_for_ig_and_yt(
    make_env, media_fixtures, monkeypatch, guards, tmp_path
):
    import autoclip.post as postmod

    env = _make_three_platform_env(make_env, "post_off")
    assert env.cfg.like_fx_enabled is False
    recorded = _install_fake_uploaders(monkeypatch)

    for plat, acct in (("instagram", "ig1"), ("youtube", "yt1")):
        p = tmp_path / f"off_{plat}.mp4"
        shutil.copy2(media_fixtures["30_audio"], p)
        sha = _sha256(p)
        _insert_pending_post(
            env.conn,
            key=f"off-{plat}",
            clip_id=f"cid-off-{plat}",
            account_id=acct,
            platform=plat,
            video_path=str(p),
        )
        res = postmod.post(
            cfg=env.cfg,
            platform=plat,
            account_id=acct,
            video_path=p,
            caption="Warmup clip moment",
            hashtags=["#podcast"],
            cover_path=None,
            idempotency_key=f"off-{plat}",
        )
        assert res.status == "published", res
        assert recorded[-1]["path"] == p
        assert recorded[-1]["sha256"] == sha

    assert guards.proc == []
    assert likefx.trial_count(env.conn) == 0


@pytest.mark.allow_ffmpeg
def test_post_integration_failed_safe_returns_slot_and_unknown_keeps_slot(
    make_env, media_fixtures, monkeypatch, tmp_path
):
    import autoclip.post as postmod

    env = _make_three_platform_env(make_env, "post_slots")
    env.cfg.like_fx_enabled = True
    env.cfg.like_fx_trial_limit = 1
    env.cfg.like_fx_timing = "end"

    camp = make_campaign(
        id="warmup-1",
        source="warmup",
        title="Warmup",
        platforms=["instagram", "youtube"],
        cpm_by_platform={},
        brief_text="",
        required_tags=[],
        required_mentions=[],
    )
    db.save_campaign(env.conn, camp, status="joined")

    recorded = _install_fake_uploaders(monkeypatch, script={"ig1": ["fail_safe", "unknown"], "yt1": ["ok"]})

    # 1) First IG attempt fails safely before Share -> slot must be returned
    p1 = tmp_path / "slot_1.mp4"
    shutil.copy2(media_fixtures["30_audio"], p1)
    _insert_pending_post(
        env.conn, key="slot-1", clip_id="cs-1", account_id="ig1",
        platform="instagram", video_path=str(p1), campaign_id=camp.id,
    )
    r1 = postmod.post(env.cfg, "instagram", "ig1", p1, "Warmup one", ["#podcast"], None, "slot-1")
    assert r1.status == "failed_safe"
    assert recorded[0]["path"] != p1
    assert likefx.trial_count(env.conn) == 0
    assert env.rows("SELECT like_fx_timing FROM posts WHERE idempotency_key='slot-1'") == [(None,)]

    # 2) Second IG attempt ends unknown after Share -> slot must be KEPT
    p2 = tmp_path / "slot_2.mp4"
    shutil.copy2(media_fixtures["30_audio"], p2)
    _insert_pending_post(
        env.conn, key="slot-2", clip_id="cs-2", account_id="ig1",
        platform="instagram", video_path=str(p2), campaign_id=camp.id,
    )
    r2 = postmod.post(env.cfg, "instagram", "ig1", p2, "Warmup two", ["#podcast"], None, "slot-2")
    assert r2.status == "unknown"
    assert recorded[1]["path"] != p2
    assert likefx.trial_count(env.conn) == 1
    assert env.rows("SELECT like_fx_timing FROM posts WHERE idempotency_key='slot-2'") == [("end",)]

    # 3) Third upload (YouTube) sees trial limit (1) full -> uploader receives ORIGINAL file
    p3 = tmp_path / "slot_3.mp4"
    shutil.copy2(media_fixtures["30_audio"], p3)
    sha3 = _sha256(p3)
    _insert_pending_post(
        env.conn, key="slot-3", clip_id="cs-3", account_id="yt1",
        platform="youtube", video_path=str(p3), campaign_id=camp.id,
    )
    r3 = postmod.post(env.cfg, "youtube", "yt1", p3, "Warmup three", ["#podcast"], None, "slot-3")
    assert r3.status == "published"
    assert recorded[2]["path"] == p3
    assert recorded[2]["sha256"] == sha3
    assert env.rows("SELECT like_fx_timing FROM posts WHERE idempotency_key='slot-3'") == [(None,)]


def test_post_integration_forbidding_campaign_and_missing_ffmpeg_still_upload_original(
    make_env, media_fixtures, monkeypatch, guards, tmp_path
):
    import autoclip.post as postmod

    env = _make_three_platform_env(make_env, "post_safe")
    env.cfg.like_fx_enabled = True
    env.cfg.like_fx_trial_limit = 5
    recorded = _install_fake_uploaders(monkeypatch)

    # 1) Campaign forbidding graphics -> uploads original without running ffmpeg
    forbid_camp = make_campaign(
        id="cr-nogfx",
        title="Strict Brand",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 3.0},
        brief_text="No added graphics or overlays",
        required_tags=["#strict"],
        required_mentions=[],
        ends_at="2030-06-30T00:00:00+00:00",
    )
    db.save_campaign(env.conn, forbid_camp, status="joined")
    p_forbid = tmp_path / "forbid.mp4"
    shutil.copy2(media_fixtures["30_audio"], p_forbid)
    sha_forbid = _sha256(p_forbid)
    _insert_pending_post(
        env.conn, key="post-forbid", clip_id="cf-1", account_id="ig1",
        platform="instagram", video_path=str(p_forbid), campaign_id=forbid_camp.id,
    )
    r_forbid = postmod.post(
        env.cfg, "instagram", "ig1", p_forbid, "#ad Clean clip #strict", ["#strict"], None, "post-forbid"
    )
    assert r_forbid.status == "published", r_forbid
    assert recorded[0]["path"] == p_forbid
    assert recorded[0]["sha256"] == sha_forbid
    assert likefx.trial_count(env.conn) == 0
    assert guards.proc == []

    # 2) Paid campaign with blank/unknown rules -> uploads original without running ffmpeg
    unk_paid_camp = make_campaign(
        id="cr-unk-paid",
        title="Mystery Brand",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 4.0},
        brief_text="   ",
        required_tags=[],
        required_mentions=[],
        ends_at="2030-06-30T00:00:00+00:00",
    )
    db.save_campaign(env.conn, unk_paid_camp, status="joined")
    p_unk = tmp_path / "unk_paid.mp4"
    shutil.copy2(media_fixtures["30_audio"], p_unk)
    sha_unk = _sha256(p_unk)
    _insert_pending_post(
        env.conn, key="post-unk-paid", clip_id="cf-3", account_id="ig1",
        platform="instagram", video_path=str(p_unk), campaign_id=unk_paid_camp.id,
    )
    r_unk = postmod.post(
        env.cfg, "instagram", "ig1", p_unk, "#ad Mystery clip", ["#podcast"], None, "post-unk-paid"
    )
    assert r_unk.status == "published", r_unk
    assert recorded[1]["path"] == p_unk
    assert recorded[1]["sha256"] == sha_unk
    assert likefx.trial_count(env.conn) == 0
    assert guards.proc == []

    # 3) Missing ffmpeg on allowed warmup post -> post STILL publishes original untouched
    warm_camp = make_campaign(
        id="warmup-missing-ff",
        source="warmup",
        title="Warmup",
        platforms=["youtube"],
        cpm_by_platform={},
        brief_text="",
        required_tags=[],
        required_mentions=[],
    )
    db.save_campaign(env.conn, warm_camp, status="joined")
    p_miss = tmp_path / "miss_ff.mp4"
    shutil.copy2(media_fixtures["30_audio"], p_miss)
    sha_miss = _sha256(p_miss)
    _insert_pending_post(
        env.conn, key="post-miss-ff", clip_id="cf-2", account_id="yt1",
        platform="youtube", video_path=str(p_miss), campaign_id=warm_camp.id,
    )

    def _no_ff(*_a, **_kw):
        raise FileNotFoundError(errno.ENOENT, "No such file", "ffmpeg")

    monkeypatch.setattr(subprocess, "run", _no_ff)
    monkeypatch.setattr(subprocess, "Popen", _no_ff)
    r_miss = postmod.post(
        env.cfg, "youtube", "yt1", p_miss, "Warmup title", ["#podcast"], None, "post-miss-ff"
    )
    assert r_miss.status == "published", r_miss
    assert recorded[2]["path"] == p_miss
    assert recorded[2]["sha256"] == sha_miss
    assert _sha256(p_miss) == sha_miss
    assert likefx.trial_count(env.conn) == 0
