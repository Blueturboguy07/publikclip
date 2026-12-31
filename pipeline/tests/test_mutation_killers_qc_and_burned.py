"""Fast synthetic-frame & ASS mutant-killer tests for render/qc.py and captions/burned_detect.py.

Zero FFmpeg invocations: uses synthetic NumPy BGR frames, tiny temp files, and
direct unit calls so mutmut executes quickly while permanently killing every
high-risk surviving mutant in both modules.
"""

from __future__ import annotations

from pathlib import Path
import subprocess

import cv2
import numpy as np
import pytest

from publikclip_pipeline.captions import ass as ass_mod
from publikclip_pipeline.captions import burned_detect
from publikclip_pipeline.render import ffmpeg_bin, qc, renderer


# ---------------------------------------------------------------------------
# Synthetic frame & ASS helpers (fast, deterministic, zero FFmpeg)
# ---------------------------------------------------------------------------


def _make_clean_frame(h: int = 1920, w: int = 1080, bg: tuple[int, int, int] = (40, 46, 54)) -> np.ndarray:
    return np.full((h, w, 3), bg, dtype=np.uint8)


def _draw_outlined_text(
    frame: np.ndarray,
    text: str,
    x: int,
    y: int,
    *,
    scale: float = 1.9,
    fill_bgr: tuple[int, int, int] = (255, 255, 255),
    outline_thickness: int = 12,
    fill_thickness: int = 5,
    font: int = cv2.FONT_HERSHEY_DUPLEX,
) -> np.ndarray:
    cv2.putText(frame, text, (x, y), font, scale, (0, 0, 0), outline_thickness, cv2.LINE_AA)
    cv2.putText(frame, text, (x, y), font, scale, fill_bgr, fill_thickness, cv2.LINE_AA)
    return frame


def _make_subtitle_frame(
    text: str,
    *,
    y_frac: float = 0.72,
    x: int = 120,
    fill_bgr: tuple[int, int, int] = (255, 255, 255),
    h: int = 1920,
    w: int = 1080,
) -> np.ndarray:
    fr = _make_clean_frame(h, w)
    return _draw_outlined_text(fr, text, x, int(round(y_frac * h)), fill_bgr=fill_bgr)


def _make_highlighted_ass(num_lines: int = 6) -> str:
    """Valid ASS document with `num_lines` multi-word Cap dialogues having active-word color switch."""
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1080",
        "PlayResY: 1920",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Text",
    ]
    for i in range(num_lines):
        s = i * 1.0 + 0.1
        e = s + 0.8
        lines.append(
            f"Dialogue: 0,0:00:{s:05.2f},0:00:{e:05.2f},Cap,,0,0,0,,"
            f"{{\\c&H0000E5FF&}}WORD{i} {{\\c&H00FFFFFF&}}NEXT{i}"
        )
    return "\n".join(lines) + "\n"


def _make_single_color_ass(num_lines: int = 4) -> str:
    """Multi-word Cap dialogues with ONLY a single color (zero color switches)."""
    lines = [
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Text",
    ]
    for i in range(num_lines):
        s = i * 1.0 + 0.1
        e = s + 0.8
        lines.append(
            f"Dialogue: 0,0:00:{s:05.2f},0:00:{e:05.2f},Cap,,0,0,0,,"
            f"{{\\c&H00FFFFFF&}}WORD{i} {{\\c&H00FFFFFF&}}NEXT{i}"
        )
    return "\n".join(lines) + "\n"


def _make_uniform_glyph_crop(
    bh: int,
    bw: int,
    *,
    num_glyphs: int = 6,
    cw: int = 16,
    ch: int = 30,
    x_start: int = 10,
    x_step: int = 30,
    bottom_y: int | None = None,
) -> np.ndarray:
    """Binary uint8 (0/1) mask containing `num_glyphs` crisp rectangular glyph-like blocks."""
    mask = np.zeros((bh, bw), dtype=np.uint8)
    bot = (bh - 2) if bottom_y is None else bottom_y
    top = max(0, bot - ch)
    for i in range(num_glyphs):
        x0 = x_start + i * x_step
        x1 = min(bw, x0 + cw)
        if x0 < x1:
            mask[top:bot, x0:x1] = 1
    return mask


# ===========================================================================
# TARGET 1: publikclip_pipeline/render/qc.py
# ===========================================================================


def test_subtitle_qc_result_to_json_exact_schema_and_rounding():
    res = qc.SubtitleQCResult(
        ok=True,
        reason="ok_note",
        cap_dialogue_count=7,
        has_active_highlight=True,
        sampled_frames=6,
        visible_frames=5,
        temporal_change=0.123456,
        non_black_start=True,
    )
    payload = res.to_json()
    assert payload == {
        "ok": True,
        "reason": "ok_note",
        "cap_dialogue_count": 7,
        "has_active_highlight": True,
        "sampled_frames": 6,
        "visible_frames": 5,
        "temporal_change": 0.1235,
        "non_black_start": True,
    }
    assert type(payload["ok"]) is bool
    assert type(payload["has_active_highlight"]) is bool
    assert type(payload["non_black_start"]) is bool
    assert type(payload["cap_dialogue_count"]) is int
    assert type(payload["sampled_frames"]) is int
    assert type(payload["visible_frames"]) is int

    default_payload = qc.SubtitleQCResult(ok=False).to_json()
    assert default_payload == {
        "ok": False,
        "reason": None,
        "cap_dialogue_count": 0,
        "has_active_highlight": False,
        "sampled_frames": 0,
        "visible_frames": 0,
        "temporal_change": 0.0,
        "non_black_start": False,
    }


def test_is_non_black_exact_thresholds():
    # mean_luma boundary: 8.0 -> False, 9.0 -> True
    assert qc._is_non_black(np.full((20, 20, 3), 8, dtype=np.uint8)) is False
    assert qc._is_non_black(np.full((20, 20, 3), 9, dtype=np.uint8)) is True

    # std_luma boundary: half 4, half 11 -> mean=7.5, p95=11, std=3.5 -> False
    f_std_eq = np.full((20, 20, 3), 4, dtype=np.uint8)
    f_std_eq[:10, :, :] = 11
    assert qc._is_non_black(f_std_eq) is False

    # half 3, half 11 -> mean=7.0, p95=11, std=4.0 > 3.5 -> True
    f_std_hi = np.full((20, 20, 3), 3, dtype=np.uint8)
    f_std_hi[:10, :, :] = 11
    assert qc._is_non_black(f_std_hi) is True

    # p95_luma boundary (1000 pixels = 20x50):
    # 949 of 7, 51 of 22 -> mean=7.765 <= 8, p95=22.0 <= 22, std=3.30 <= 3.5 -> False
    arr_p95_eq = np.full(1000, 7, dtype=np.uint8)
    arr_p95_eq[949:] = 22
    f_p95_eq = np.repeat(arr_p95_eq.reshape(20, 50, 1), 3, axis=2)
    assert qc._is_non_black(f_p95_eq) is False

    # 949 of 7, 1 of 22, 50 of 23 -> mean=7.815 <= 8, p95=22.05 > 22, std=3.489 <= 3.5 -> True
    arr_p95_hi = np.full(1000, 7, dtype=np.uint8)
    arr_p95_hi[949] = 22
    arr_p95_hi[950:] = 23
    f_p95_hi = np.repeat(arr_p95_hi.reshape(20, 50, 1), 3, axis=2)
    assert qc._is_non_black(f_p95_hi) is True

    # 950 of 7, 50 of 23 -> p95=7.8 <= 22, p96=23.0 > 22, mean=7.8 <= 8, std=3.487 <= 3.5 -> False
    # Kills percentile(gray, 96) mutant!
    arr_p96 = np.full(1000, 7, dtype=np.uint8)
    arr_p96[950:] = 23
    f_p96 = np.repeat(arr_p96.reshape(20, 50, 1), 3, axis=2)
    assert qc._is_non_black(f_p96) is False


def test_check_active_word_highlight_all_branches():
    # Empty / no Cap lines -> False
    assert qc._check_active_word_highlight("") is False
    assert qc._check_active_word_highlight("Dialogue: 0,0:00:00.00,0:00:01.00,Card,,0,0,0,{\\c&H00FFFFFF&}HI") is False

    # Multi-word Cap line with ONLY one color -> False (kills >= 0 & single-color bug!)
    assert qc._check_active_word_highlight(_make_single_color_ass(1)) is False
    assert qc._check_active_word_highlight(_make_single_color_ass(3)) is False

    # Same color differing only in hex case / trailing '&' -> still only 1 unique color -> False
    same_case_variant = (
        "Dialogue: 0,0:00:00.00,0:00:01.00,Cap,,0,0,0,,"
        "{\\c&H00ffffff}ONE {\\c&H00FFFFFF&}TWO\n"
    )
    assert qc._check_active_word_highlight(same_case_variant) is False

    # Multi-word Cap line with 2 distinct colors on a single line -> True
    one_switch = (
        "Dialogue: 0,0:00:00.00,0:00:01.00,Cap,,0,0,0,,"
        "{\\c&H00FFFFFF&}ONE {\\c&H0000E5FF&}TWO\n"
    )
    assert qc._check_active_word_highlight(one_switch) is True

    # Mixed: one static multi-word line + one switched multi-word line -> True
    mixed = same_case_variant + one_switch
    assert qc._check_active_word_highlight(mixed) is True

    # Single-word Cap line with 1 color tag -> True (kills multi_word_lines >= 0 and len(all_colors) > 1)
    single_word = "Dialogue: 0,0:00:00.00,0:00:01.00,Cap,,0,0,0,,{\\c&H0000E5FF&}BOOM\n"
    assert qc._check_active_word_highlight(single_word) is True

    # Single-word Cap line with ZERO color tags -> False
    no_color = "Dialogue: 0,0:00:00.00,0:00:01.00,Cap,,0,0,0,,PLAIN\n"
    assert qc._check_active_word_highlight(no_color) is False


def test_subtitle_band_bounds_exact_and_clamped(monkeypatch):
    # Default fallback (None or unknown preset)
    y0, y1, x0, x1 = qc._subtitle_band_bounds(1920, 1080, None)
    assert (y0, y1, x0, x1) == (int(round(0.52 * 1920)), int(round(0.88 * 1920)), int(round(0.05 * 1080)), int(round(0.95 * 1080)))
    assert y0 > 0.45 * 1920 and y0 > 0
    assert qc._subtitle_band_bounds(1920, 1080, "unknown_preset_xyz") == (y0, y1, x0, x1)

    # Known preset "viral_gold" (margin_v = 500 -> baseline_frac = (1920 - 500) / 1920)
    vg = ass_mod.PRESETS["viral_gold"]
    base = (ass_mod.PLAY_RES_Y - vg.margin_v) / float(ass_mod.PLAY_RES_Y)
    expected_vg = (
        int(round(max(0.48, base - 0.16) * 1920)),
        int(round(min(0.92, base + 0.08) * 1920)),
        54,
        1026,
    )
    vg_bounds = qc._subtitle_band_bounds(1920, 1080, "viral_gold")
    assert vg_bounds == expected_vg
    assert vg_bounds[0] > 0.45 * 1920

    # Non-default dimensions to kill * vs / mutants
    assert qc._subtitle_band_bounds(1000, 500, None) == (520, 880, 25, 475)

    # Clamping checks: very small margin_v clamps y_max to 0.92; very large margin_v clamps y_min to 0.48
    low_preset = ass_mod.Preset(
        name="_low_test", font="Inter", font_file="Inter-Bold.ttf", size=64,
        primary="&H00FFFFFF", active="&H0000E5FF", emphasis="&H0000E5FF",
        outline_color="&H00000000", outline=4, shadow=2, bold=True,
        uppercase=False, margin_v=50, pop=True, event_tag_color="&H0000E5FF",
    )
    high_preset = ass_mod.Preset(
        name="_high_test", font="Inter", font_file="Inter-Bold.ttf", size=64,
        primary="&H00FFFFFF", active="&H0000E5FF", emphasis="&H0000E5FF",
        outline_color="&H00000000", outline=4, shadow=2, bold=True,
        uppercase=False, margin_v=1200, pop=True, event_tag_color="&H0000E5FF",
    )
    monkeypatch.setitem(ass_mod.PRESETS, "_low_test", low_preset)
    monkeypatch.setitem(ass_mod.PRESETS, "_high_test", high_preset)
    ly0, ly1, lx0, lx1 = qc._subtitle_band_bounds(1000, 500, "_low_test")
    assert ly1 == 920 and lx0 == 25 and lx1 == 475
    hy0, hy1, _, _ = qc._subtitle_band_bounds(1000, 500, "_high_test")
    assert hy0 == 480


def test_has_visible_subtitle_glyphs_exact_boundaries():
    assert qc._has_visible_subtitle_glyphs(np.zeros((0, 0), dtype=np.uint8)) is False
    assert qc._has_visible_subtitle_glyphs(np.ones((1, 1), dtype=np.uint8)) is False

    def _row_with_pattern(w: int, runs: list[tuple[int, int]]) -> np.ndarray:
        row = np.zeros(w, dtype=np.uint8)
        for s, length in runs:
            row[s : s + length] = 1
        return row

    # Helper rows (interior runs so each run adds exactly 2 transitions):
    # trans=8, px=16: 4 runs of length 4
    r_t8_p16 = _row_with_pattern(80, [(2, 4), (10, 4), (18, 4), (26, 4)])
    # trans=8, px=15: 3 runs of length 4 + 1 run of length 3
    r_t8_p15 = _row_with_pattern(80, [(2, 4), (10, 4), (18, 4), (26, 3)])
    # trans=6, px=12: 3 runs of length 4
    r_t6_p12 = _row_with_pattern(80, [(2, 4), (10, 4), (18, 4)])
    # trans=8, px=18: 4 runs (5, 5, 4, 4)
    r_t8_p18 = _row_with_pattern(80, [(2, 5), (10, 5), (18, 4), (26, 4)])
    # trans=6, px=30: 3 runs of length 10
    r_t6_p30 = _row_with_pattern(80, [(2, 10), (16, 10), (30, 10)])
    # trans=8, px=10: 4 runs (3, 3, 2, 2) -> px < 12 (not active!)
    r_t8_p10 = _row_with_pattern(80, [(2, 3), (8, 3), (14, 2), (20, 2)])
    # trans=4, px=30: 2 runs of length 15 -> trans < 6 (not active!)
    r_t4_p30 = _row_with_pattern(80, [(2, 15), (24, 15)])

    # Exact boundary: 14 active rows, p75_trans == 8.0, total_px == 10*16 + 4*15 = 220 -> True
    m_exact = np.vstack([r_t8_p16] * 10 + [r_t8_p15] * 4)
    assert int(m_exact.sum()) == 220
    assert qc._has_visible_subtitle_glyphs(m_exact) is True

    # 1 pixel short (total_px == 219) -> False (kills total_px >= 220 or ...)
    m_219 = m_exact.copy()
    m_219[0, 2] = 0  # still 15 px, still 8 trans
    assert int(m_219.sum()) == 219
    assert qc._has_visible_subtitle_glyphs(m_219) is False

    # 13 active rows with high px -> False
    assert qc._has_visible_subtitle_glyphs(np.vstack([r_t8_p18] * 13)) is False

    # 14 active rows where 3 rows sit right on (trans=6, px=12) and 11 rows are (trans=8, px=18) -> True
    # Kills row_trans > 6, >= 7, row_pixels > 12, >= 13!
    m_edge_rows = np.vstack([r_t6_p12] * 3 + [r_t8_p18] * 11)
    assert qc._has_visible_subtitle_glyphs(m_edge_rows) is True

    # 14 active rows with p75_trans == 6.0 and total_px == 420 -> False (kills `or` in return)
    assert qc._has_visible_subtitle_glyphs(np.vstack([r_t6_p30] * 14)) is False

    # Low pixels (px=10) or low trans (trans=4) must NOT count as active rows (kills `& -> |`)
    assert qc._has_visible_subtitle_glyphs(np.vstack([r_t8_p10] * 25)) is False
    assert qc._has_visible_subtitle_glyphs(np.vstack([r_t4_p30] * 20)) is False

    # p75 vs p76 boundary: 100 active rows, 75 with trans=6 (px=16), 25 with trans=10 (px=16)
    # 75th percentile = 7.0 < 8.0 -> False; 76th percentile = 10.0 >= 8.0 (kills percentile 76!)
    r_t6_p16 = _row_with_pattern(80, [(2, 6), (12, 5), (22, 5)])
    r_t10_p16 = _row_with_pattern(80, [(2, 4), (10, 3), (18, 3), (26, 3), (34, 3)])
    m_p75 = np.vstack([r_t6_p16] * 75 + [r_t10_p16] * 25)
    assert qc._has_visible_subtitle_glyphs(m_p75) is False


def test_band_visual_change_exact_boundaries():
    # Exact union_cnt == 40, identical masks, BGR diff == 55 on channel 0 -> color_shift == 1.0
    m = np.zeros((20, 20), dtype=np.uint8)
    m[2:6, 2:12] = 1  # 4 * 10 = 40 pixels
    bgr_a = np.full((20, 20, 3), 100, dtype=np.uint8)
    bgr_b = bgr_a.copy()
    bgr_b[2:6, 2:12, 0] = 155  # diff == 55
    assert qc._band_visual_change(m, m, bgr_a, bgr_b) == pytest.approx(1.0)

    # Diff == 54 -> color_shift == 0.0
    bgr_54 = bgr_a.copy()
    bgr_54[2:6, 2:12, 0] = 154
    assert qc._band_visual_change(m, m, bgr_a, bgr_54) == pytest.approx(0.0)

    # union_cnt == 39 (< 40) -> color_shift == 0.0 even with large color diff
    m39 = m.copy()
    m39[2, 2] = 0
    assert qc._band_visual_change(m39, m39, bgr_a, bgr_b) == pytest.approx(0.0)

    # Union vs intersection: m_a has 40 px, m_b has 39 px (subset of m_a), diff == 60
    # Under `|`: union_cnt=40 >= 40 -> color_shift=1.0; under `&`: inter_cnt=39 < 40 -> color_shift=0.0
    bgr_60 = bgr_a.copy()
    bgr_60[2:6, 2:12, 2] = 160  # red channel diff == 60
    assert qc._band_visual_change(m, m39, bgr_a, bgr_60) == pytest.approx(1.0)

    # Background diff outside mask must NOT affect color_shift (kills mask >= 0 / `|` on union)
    bgr_bg_diff = bgr_a.copy()
    bgr_bg_diff[10:18, 2:18, :] = 250
    assert qc._band_visual_change(m, m, bgr_a, bgr_bg_diff) == pytest.approx(0.0)


def test_extract_bgr_frame_cmd_args_and_error_paths(monkeypatch, tmp_path):
    mp4 = tmp_path / "dummy.mp4"
    mp4.write_bytes(b"x")
    seen: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        seen.append((list(cmd), dict(kwargs)))
        if cmd[cmd.index("-ss") + 1] == "0.000":
            return subprocess.CompletedProcess(cmd, 0, stdout=bytes(4 * 4 * 3), stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout="mock_str", stderr="")

    monkeypatch.setattr(ffmpeg_bin, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", fake_run)

    # Negative timestamp clamped to 0.000; exact byte decode returns (h, w, 3) ndarray
    fr = qc._extract_bgr_frame(mp4, -2.5, width=4, height=4)
    assert isinstance(fr, np.ndarray) and fr.shape == (4, 4, 3)
    cmd0, kw0 = seen[0]
    assert cmd0[cmd0.index("-ss") + 1] == "0.000"
    assert cmd0[cmd0.index("-f") + 1] == "rawvideo"
    assert kw0["capture_output"] is True
    assert kw0["timeout"] == 15.0
    assert kw0["check"] is False

    # Positive 0.500 timestamp (kills max(1.0, ...)) + str stdout -> _MOCKED_SUBPROCESS
    res_mock = qc._extract_bgr_frame(mp4, 0.5, width=4, height=4)
    assert res_mock is qc._MOCKED_SUBPROCESS
    assert seen[1][0][seen[1][0].index("-ss") + 1] == "0.500"

    # Non-zero returncode with str stdout -> None (kills returncode != 0 / == 1)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="mock", stderr=""))
    assert qc._extract_bgr_frame(mp4, 0.5, width=4, height=4) is None

    # Short stdout -> None
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=b"\x00" * 10, stderr=b""))
    assert qc._extract_bgr_frame(mp4, 0.5, width=4, height=4) is None

    # Non-zero returncode with full stdout -> None
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=bytes(4 * 4 * 3), stderr=b""))
    assert qc._extract_bgr_frame(mp4, 0.5, width=4, height=4) is None

    # OSError -> None
    def _raise_os(*_a, **_kw):
        raise OSError("boom")

    monkeypatch.setattr(subprocess, "run", _raise_os)
    assert qc._extract_bgr_frame(mp4, 0.5, width=4, height=4) is None


def test_verify_burned_subtitles_missing_and_empty_mp4(tmp_path, monkeypatch):
    # Target 1.1: Missing .mp4 AND 0-byte .mp4 -> ok=False, reason="missing_mp4"
    res_missing = qc.verify_burned_subtitles(tmp_path / "nope.mp4", None, require_spoken_captions=True)
    assert res_missing.ok is False
    assert res_missing.reason == "missing_mp4"

    empty_mp4 = tmp_path / "empty.mp4"
    empty_mp4.write_bytes(b"")
    res_empty = qc.verify_burned_subtitles(empty_mp4, None, require_spoken_captions=True)
    assert res_empty.ok is False
    assert res_empty.reason == "missing_mp4"

    # 1-byte .mp4 is NOT treated as empty (kills st_size == 1 mutant!)
    one_byte = tmp_path / "one.mp4"
    one_byte.write_bytes(b"x")
    monkeypatch.setattr(qc, "_extract_bgr_frame", lambda *_a, **_kw: _make_clean_frame(64, 64))
    res_one = qc.verify_burned_subtitles(one_byte, None, require_spoken_captions=False)
    assert res_one.ok is True
    assert res_one.reason is None
    assert res_one.non_black_start is True


def test_verify_burned_subtitles_start_frame_fallback_and_black_rejection(tmp_path, monkeypatch):
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"data")
    called_ts: list[float] = []

    # 0.5 returns None, 0.1 returns non-black -> passes when captions not required
    def fake_fallback(_mp4, ts, **_kw):
        called_ts.append(ts)
        return None if ts == 0.5 else _make_clean_frame(64, 64)

    monkeypatch.setattr(qc, "_extract_bgr_frame", fake_fallback)
    res_fb = qc.verify_burned_subtitles(mp4, None, require_spoken_captions=False)
    assert res_fb.ok is True
    assert res_fb.non_black_start is True
    assert called_ts == [0.5, 0.1]

    # Black start frame -> fails with black_start_frame
    monkeypatch.setattr(qc, "_extract_bgr_frame", lambda *_a, **_kw: np.zeros((64, 64, 3), dtype=np.uint8))
    res_blk = qc.verify_burned_subtitles(mp4, None, require_spoken_captions=False)
    assert res_blk.ok is False
    assert res_blk.reason == "black_start_frame"
    assert res_blk.non_black_start is False


def test_verify_burned_subtitles_missing_ass_no_caps_no_highlight_no_timestamps(tmp_path, monkeypatch):
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"data")
    monkeypatch.setattr(qc, "_extract_bgr_frame", lambda *_a, **_kw: _make_clean_frame(64, 64))

    # Target 1.2: Missing .ass (both None and nonexistent path) -> missing_ass
    res_none = qc.verify_burned_subtitles(mp4, None, require_spoken_captions=True)
    assert res_none.ok is False
    assert res_none.reason == "missing_ass"
    assert res_none.non_black_start is True

    res_missing = qc.verify_burned_subtitles(mp4, tmp_path / "absent.ass", require_spoken_captions=True)
    assert res_missing.ok is False
    assert res_missing.reason == "missing_ass"
    assert res_missing.non_black_start is True

    # Zero Cap dialogues -> no_cap_dialogues
    ass_empty = tmp_path / "empty.ass"
    ass_empty.write_text("[Events]\nDialogue: 0,0:00:00.00,0:00:02.00,Card,,0,0,0,TOP\n", encoding="utf-8")
    res_nocap = qc.verify_burned_subtitles(mp4, ass_empty, require_spoken_captions=True)
    assert res_nocap.ok is False
    assert res_nocap.reason == "no_cap_dialogues"
    assert res_nocap.cap_dialogue_count == 0
    assert res_nocap.has_active_highlight is False
    assert res_nocap.non_black_start is True

    # Target 1.5: Single-color multi-word ASS -> ok=False, reason="no_active_word_highlight" (kills #181!)
    ass_no_hl = tmp_path / "single_color.ass"
    ass_no_hl.write_text(_make_single_color_ass(4), encoding="utf-8")
    res_no_hl = qc.verify_burned_subtitles(mp4, ass_no_hl, require_spoken_captions=True)
    assert res_no_hl.ok is False
    assert res_no_hl.reason == "no_active_word_highlight"
    assert res_no_hl.cap_dialogue_count == 4
    assert res_no_hl.has_active_highlight is False
    assert res_no_hl.non_black_start is True

    # Zero-duration Cap lines -> cap_count > 0 & has_highlight=True, but no_sample_timestamps
    ass_zero_dur = tmp_path / "zero_dur.ass"
    ass_zero_dur.write_text(
        "[Events]\n"
        "Dialogue: 0,0:00:01.00,0:00:01.00,Cap,,0,0,0,,{\\c&H0000E5FF&}A {\\c&H00FFFFFF&}B\n",
        encoding="utf-8",
    )
    res_no_ts = qc.verify_burned_subtitles(mp4, ass_zero_dur, require_spoken_captions=True)
    assert res_no_ts.ok is False
    assert res_no_ts.reason == "no_sample_timestamps"
    assert res_no_ts.cap_dialogue_count == 1
    assert res_no_ts.has_active_highlight is True
    assert res_no_ts.non_black_start is True


def test_verify_burned_subtitles_frame_decode_failed(tmp_path, monkeypatch):
    # Target 1.3: start frame succeeds, all sampled caption frames return None -> frame_decode_failed
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"data")
    ass_p = tmp_path / "ok.ass"
    ass_p.write_text(_make_highlighted_ass(6), encoding="utf-8")

    call_idx = {"n": 0}

    def fake_extract(_mp4, _ts, **_kw):
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return _make_clean_frame(64, 64)
        return None

    monkeypatch.setattr(qc, "_extract_bgr_frame", fake_extract)
    res = qc.verify_burned_subtitles(mp4, ass_p, require_spoken_captions=True)
    assert res.ok is False
    assert res.reason == "frame_decode_failed"
    assert res.cap_dialogue_count == 6
    assert res.has_active_highlight is True
    assert res.sampled_frames == 0
    assert res.non_black_start is True


def test_verify_burned_subtitles_static_vs_animated_and_visibility_gate_and_top_hook(tmp_path, monkeypatch):
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"data")
    ass_6 = tmp_path / "six.ass"
    ass_6.write_text(_make_highlighted_ass(6), encoding="utf-8")

    clean_fr = _make_clean_frame()
    sub_a = _make_subtitle_frame("FOUNDERS SHIP DAILY", y_frac=0.72)
    sub_b = _make_subtitle_frame("ATTENTION COMPOUNDS", y_frac=0.72)
    sub_c = _make_subtitle_frame("DISTRIBUTION WINS NOW", y_frac=0.72)
    sub_d = _make_subtitle_frame("BUILD REAL PRODUCTS", y_frac=0.72)

    def _run_with_frames(sample_frames: list[np.ndarray], ass_file: Path = ass_6, preset: str | None = "viral_gold"):
        seq = [clean_fr, *sample_frames]
        idx = {"i": 0}

        def fake_extract(_mp4, _ts, **_kw):
            fr = seq[min(idx["i"], len(seq) - 1)]
            idx["i"] += 1
            return fr

        monkeypatch.setattr(qc, "_extract_bgr_frame", fake_extract)
        return qc.verify_burned_subtitles(mp4, ass_file, require_spoken_captions=True, caption_preset=preset)

    # Target 1.4: Static non-animating captions (same rendered pixels across all 6 frames, cap_count >= 2)
    # MUST return ok=False, reason="subtitles_static" (kills survivor #336 ok=True!)
    res_static = _run_with_frames([sub_a] * 6)
    assert res_static.ok is False
    assert res_static.reason == "subtitles_static"
    assert res_static.cap_dialogue_count == 6
    assert res_static.has_active_highlight is True
    assert res_static.sampled_frames == 6
    assert res_static.visible_frames == 6
    assert res_static.temporal_change == pytest.approx(0.0)
    assert res_static.non_black_start is True

    # Target 1.6: Visible subtitle frame count gate — exactly 2/6 visible (4 blank) MUST FAIL!
    # Kills `sum(2 for ...)` double-count mutant #246 (2*2=4 >= 4)!
    res_2_of_6 = _run_with_frames([sub_a, sub_b, clean_fr, clean_fr, clean_fr, clean_fr])
    assert res_2_of_6.ok is False
    assert res_2_of_6.reason == "subtitles_not_visible_2_of_6"
    assert res_2_of_6.sampled_frames == 6
    assert res_2_of_6.visible_frames == 2
    assert res_2_of_6.temporal_change == 0.0
    assert res_2_of_6.non_black_start is True

    # Exactly 3/6 visible MUST FAIL (req_visible == 4 for >= 6 frames)
    res_3_of_6 = _run_with_frames([sub_a, sub_b, sub_c, clean_fr, clean_fr, clean_fr])
    assert res_3_of_6.ok is False
    assert res_3_of_6.reason == "subtitles_not_visible_3_of_6"
    assert res_3_of_6.visible_frames == 3

    # Exactly 4/6 visible with animation MUST PASS (boundary: visible == req_visible == 4)
    res_4_of_6 = _run_with_frames([sub_a, sub_b, sub_c, sub_d, clean_fr, clean_fr])
    assert res_4_of_6.ok is True
    assert res_4_of_6.reason is None
    assert res_4_of_6.sampled_frames == 6
    assert res_4_of_6.visible_frames == 4
    assert res_4_of_6.temporal_change > 0.08
    assert res_4_of_6.non_black_start is True

    # Fewer than 6 frames (5 frames -> req_visible = ceil(0.5*5) = 3): 2/5 fails, 3/5 passes
    ass_5 = tmp_path / "five.ass"
    ass_5.write_text(_make_highlighted_ass(5), encoding="utf-8")
    res_2_of_5 = _run_with_frames([sub_a, sub_b, clean_fr, clean_fr, clean_fr], ass_file=ass_5)
    assert res_2_of_5.ok is False
    assert res_2_of_5.reason == "subtitles_not_visible_2_of_5"
    res_3_of_5 = _run_with_frames([sub_a, sub_b, sub_c, clean_fr, clean_fr], ass_file=ass_5)
    assert res_3_of_5.ok is True
    assert res_3_of_5.visible_frames == 3

    # Target 1.7: Top-of-frame hook text at y=100 MUST NOT pass as subtitle glyphs!
    top_hook_frames = [
        _draw_outlined_text(_make_clean_frame(), f"HOOK LINE {i} TOP", 120, 100)
        for i in range(6)
    ]
    res_top_hook = _run_with_frames(top_hook_frames, preset="viral_gold")
    assert res_top_hook.ok is False
    assert res_top_hook.reason == "subtitles_not_visible_0_of_6"
    assert res_top_hook.visible_frames == 0

    # Also test preset=None fallback band with top-of-frame hook text
    res_top_hook_none = _run_with_frames(top_hook_frames, preset=None)
    assert res_top_hook_none.ok is False
    assert res_top_hook_none.reason == "subtitles_not_visible_0_of_6"


def test_verify_burned_subtitles_mocked_subprocess_branch(tmp_path, monkeypatch):
    """Exercise every decision inside the `_MOCKED_SUBPROCESS` fast path of verify_burned_subtitles."""
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"data")
    monkeypatch.setattr(ffmpeg_bin, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout="mock", stderr=""))

    # require_spoken_captions=False
    r0 = qc.verify_burned_subtitles(mp4, None, require_spoken_captions=False)
    assert r0.ok is True and r0.non_black_start is True

    # Missing ASS (None and nonexistent)
    r1 = qc.verify_burned_subtitles(mp4, None, require_spoken_captions=True)
    assert r1.ok is False and r1.reason == "missing_ass" and r1.non_black_start is True

    r2 = qc.verify_burned_subtitles(mp4, tmp_path / "nope.ass", require_spoken_captions=True)
    assert r2.ok is False and r2.reason == "missing_ass" and r2.non_black_start is True

    # No Cap dialogues
    ass_nocap = tmp_path / "nocap.ass"
    ass_nocap.write_text("[Events]\n", encoding="utf-8")
    r3 = qc.verify_burned_subtitles(mp4, ass_nocap, require_spoken_captions=True)
    assert r3.ok is False and r3.reason == "no_cap_dialogues" and r3.cap_dialogue_count == 0 and r3.non_black_start is True

    # Single-color multi-word Cap -> no_active_word_highlight
    ass_nohl = tmp_path / "nohl.ass"
    ass_nohl.write_text(_make_single_color_ass(3), encoding="utf-8")
    r4 = qc.verify_burned_subtitles(mp4, ass_nohl, require_spoken_captions=True)
    assert r4.ok is False and r4.reason == "no_active_word_highlight" and r4.cap_dialogue_count == 3 and r4.non_black_start is True

    # Valid highlighted ASS -> ok=True
    ass_ok = tmp_path / "ok.ass"
    ass_ok.write_text(_make_highlighted_ass(4), encoding="utf-8")
    r5 = qc.verify_burned_subtitles(mp4, ass_ok, require_spoken_captions=True)
    assert r5.ok is True and r5.cap_dialogue_count == 4 and r5.has_active_highlight is True and r5.non_black_start is True


# ===========================================================================
# TARGET 2: publikclip_pipeline/captions/burned_detect.py
# ===========================================================================


def test_burned_caption_result_to_json_exact_schema_and_rounding():
    # Target 2.6: exact serialized JSON keys & values (both populated and None band_y)
    res = burned_detect.BurnedCaptionResult(
        has_burned_captions=True,
        reason="dynamic_burned_subtitles",
        band_y=(0.612345, 0.823456),
        sliced_edge=True,
        matched_frames=9,
        sampled_frames=12,
        temporal_change=0.456789,
        confidence=0.912345,
    )
    payload = res.to_json()
    assert payload == {
        "has_burned_captions": True,
        "reason": "dynamic_burned_subtitles",
        "band_y": [0.6123, 0.8235],
        "sliced_edge": True,
        "matched_frames": 9,
        "sampled_frames": 12,
        "temporal_change": 0.4568,
        "confidence": 0.9123,
    }
    assert type(payload["has_burned_captions"]) is bool
    assert type(payload["sliced_edge"]) is bool
    assert type(payload["matched_frames"]) is int
    assert type(payload["sampled_frames"]) is int

    empty = burned_detect.BurnedCaptionResult(has_burned_captions=False).to_json()
    assert empty == {
        "has_burned_captions": False,
        "reason": None,
        "band_y": None,
        "sliced_edge": False,
        "matched_frames": 0,
        "sampled_frames": 0,
        "temporal_change": 0.0,
        "confidence": 0.0,
    }


def test_detect_burned_captions_fewer_than_4_frames_returns_false():
    # Target 2.1: 0, 1, 3 frames MUST return has_burned_captions=False, confidence=0.0 (kills #10!)
    phrases = ["DISTRIBUTION WINS", "ATTENTION GROWS", "FOUNDERS SHIP NOW"]
    sample_frames = [_make_subtitle_frame(p, y_frac=0.76) for p in phrases]

    for count in (0, 1, 3):
        res = burned_detect.detect_burned_captions_from_frames(sample_frames[:count])
        assert res.has_burned_captions is False
        assert res.confidence == 0.0
        assert res.sampled_frames == count
        assert res.reason is None


def test_detect_burned_captions_edge_sliced_left_only_and_right_only():
    # Target 2.2: left-only (touches_left=True, touches_right=False) AND
    # right-only (touches_left=False, touches_right=True) MUST BOTH be detected (kills #44!)
    y = int(round(0.86 * 1920))
    phrases = [
        "SHIPPING FAST",
        "MARKETS GROW",
        "FOUNDERS WIN",
        "SCALE DAILY",
        "BUILD TRUTH",
    ]

    # Left-only edge-sliced frames: x=0, compact width (~460px << 1048px)
    left_frames = []
    for i in range(10):
        fr = _make_clean_frame()
        _draw_outlined_text(fr, phrases[i % len(phrases)], 0, y, scale=1.7)
        left_frames.append(fr)

    # Confirm the extracted bands actually satisfy touches_left=True and touches_right=False!
    left_bands = burned_detect._extract_bands_in_zone(
        burned_detect._glyph_stroke_mask(left_frames[0]),
        y_min_frac=0.78, y_max_frac=0.96, x_min_frac=0.0, x_max_frac=1.0,
        min_h_frac=0.016, max_h_frac=0.085, min_w_frac=0.08, min_transitions=14.0,
    )
    assert left_bands and all(b.touches_left and not b.touches_right for b in left_bands)

    res_left = burned_detect.detect_burned_captions_from_frames(left_frames)
    assert res_left.has_burned_captions is True, res_left
    assert res_left.sliced_edge is True
    assert res_left.reason == "sliced_horizontal_source_subtitles"
    assert res_left.confidence >= burned_detect.BURNED_CONFIDENCE_THRESHOLD
    assert res_left.band_y is not None
    assert res_left.matched_frames >= 4
    assert res_left.sampled_frames == 10
    assert res_left.temporal_change >= 0.25

    # Right-only edge-sliced frames: x=620 extending into x=1080 (far from x=32)
    right_frames = []
    for i in range(10):
        fr = _make_clean_frame()
        _draw_outlined_text(fr, phrases[i % len(phrases)], 710, y, scale=1.7)
        right_frames.append(fr)

    right_bands = burned_detect._extract_bands_in_zone(
        burned_detect._glyph_stroke_mask(right_frames[0]),
        y_min_frac=0.78, y_max_frac=0.96, x_min_frac=0.0, x_max_frac=1.0,
        min_h_frac=0.016, max_h_frac=0.085, min_w_frac=0.08, min_transitions=14.0,
    )
    assert right_bands and all(b.touches_right and not b.touches_left for b in right_bands)

    res_right = burned_detect.detect_burned_captions_from_frames(right_frames)
    assert res_right.has_burned_captions is True, res_right
    assert res_right.sliced_edge is True
    assert res_right.reason == "sliced_horizontal_source_subtitles"
    assert res_right.confidence >= burned_detect.BURNED_CONFIDENCE_THRESHOLD

    # Boundary n == 4 frames with changing left-sliced captions MUST still be evaluated and detected (kills n <= 4, n < 5!)
    res_four = burned_detect.detect_burned_captions_from_frames(left_frames[:4])
    assert res_four.has_burned_captions is True, res_four
    assert res_four.sliced_edge is True

    # Static edge-sliced text (zero temporal change) MUST NOT trigger
    res_static_edge = burned_detect.detect_burned_captions_from_frames([left_frames[0]] * 10)
    assert res_static_edge.has_burned_captions is False

    # Too few sliced frames (only 3 of 10 < ceil(0.40 * 10) = 4) MUST NOT trigger
    clean = _make_clean_frame()
    res_few_edge = burned_detect.detect_burned_captions_from_frames(left_frames[:3] + [clean] * 7)
    assert res_few_edge.has_burned_captions is False


def test_extract_bands_in_zone_filters_tiny_speck_and_giant_block():
    # Target 2.3: bh < min_bh (tiny noise speck) AND bh > max_bh (giant block) MUST BOTH be filtered
    # out (kills survivor #118 `bh < min_bh and bh > max_bh`!).
    h, w = 500, 500
    # With min_h_frac=0.06 -> min_bh=30; max_h_frac=0.14 -> max_bh=70

    # 1. Tiny band: bh = 20 (< min_bh=30), still >= 16 so _validate_glyph_uniformity WOULD accept it!
    tiny_mask = np.zeros((h, w), dtype=np.uint8)
    tiny_crop = _make_uniform_glyph_crop(20, 300, num_glyphs=8, cw=10, ch=18, x_start=10, x_step=24, bottom_y=19)
    ok_tiny, cnt_tiny, _ = burned_detect._validate_glyph_uniformity(tiny_crop)
    assert ok_tiny is True and cnt_tiny == 8
    tiny_mask[200:220, 100:400] = tiny_crop
    assert burned_detect._extract_bands_in_zone(
        tiny_mask, y_min_frac=0.0, y_max_frac=1.0, x_min_frac=0.0, x_max_frac=1.0,
        min_h_frac=0.06, max_h_frac=0.14, min_w_frac=0.08, min_transitions=12.0,
    ) == []

    # 2. Giant band: bh = 100 (> max_bh=70), uniform tall glyphs so _validate_glyph_uniformity WOULD accept it!
    giant_mask = np.zeros((h, w), dtype=np.uint8)
    giant_crop = _make_uniform_glyph_crop(100, 400, num_glyphs=8, cw=24, ch=90, x_start=10, x_step=44, bottom_y=95)
    ok_giant, cnt_giant, _ = burned_detect._validate_glyph_uniformity(giant_crop)
    assert ok_giant is True and cnt_giant == 8
    giant_mask[150:250, 50:450] = giant_crop
    assert burned_detect._extract_bands_in_zone(
        giant_mask, y_min_frac=0.0, y_max_frac=1.0, x_min_frac=0.0, x_max_frac=1.0,
        min_h_frac=0.06, max_h_frac=0.14, min_w_frac=0.08, min_transitions=12.0,
    ) == []

    # 3. Valid band: bh = 44 (30 <= 44 <= 70) -> MUST be accepted with accurate bounds
    valid_mask = np.zeros((h, w), dtype=np.uint8)
    valid_crop = _make_uniform_glyph_crop(44, 300, num_glyphs=8, cw=16, ch=36, x_start=10, x_step=30, bottom_y=40)
    valid_mask[200:244, 100:400] = valid_crop
    bands = burned_detect._extract_bands_in_zone(
        valid_mask, y_min_frac=0.0, y_max_frac=1.0, x_min_frac=0.0, x_max_frac=1.0,
        min_h_frac=0.06, max_h_frac=0.14, min_w_frac=0.08, min_transitions=12.0,
    )
    assert len(bands) == 1
    b = bands[0]
    assert b.height >= 30 and b.height <= 70
    assert b.glyph_count == 8
    assert b.uniformity > 0.7
    assert b.touches_left is False and b.touches_right is False

    # 4. Default kwargs path (kills default arg mutants #1-#4)
    default_mask = np.zeros((1000, 1000), dtype=np.uint8)
    default_crop = _make_uniform_glyph_crop(44, 400, num_glyphs=8, cw=16, ch=36, x_start=10, x_step=36, bottom_y=40)
    default_mask[600:644, 300:700] = default_crop
    def_bands = burned_detect._extract_bands_in_zone(
        default_mask, y_min_frac=0.5, y_max_frac=0.9, x_min_frac=0.1, x_max_frac=0.9
    )
    assert len(def_bands) == 1

    # 5. Degenerate zone bounds -> []
    assert burned_detect._extract_bands_in_zone(
        valid_mask, y_min_frac=0.5, y_max_frac=0.5, x_min_frac=0.0, x_max_frac=1.0
    ) == []
    assert burned_detect._extract_bands_in_zone(
        valid_mask, y_min_frac=0.0, y_max_frac=1.0, x_min_frac=0.6, x_max_frac=0.5
    ) == []

    # 6. Narrow band (bw < min_bw) -> []
    assert burned_detect._extract_bands_in_zone(
        valid_mask, y_min_frac=0.0, y_max_frac=1.0, x_min_frac=0.0, x_max_frac=1.0,
        min_h_frac=0.06, max_h_frac=0.14, min_w_frac=0.70, min_transitions=12.0,
    ) == []

    # 7. High min_transitions threshold rejects -> []
    assert burned_detect._extract_bands_in_zone(
        valid_mask, y_min_frac=0.0, y_max_frac=1.0, x_min_frac=0.0, x_max_frac=1.0,
        min_h_frac=0.06, max_h_frac=0.14, min_w_frac=0.08, min_transitions=30.0,
    ) == []


def test_validate_glyph_uniformity_aspect_ratio_and_structural_gates():
    # Target 2.4: Extreme aspect ratios (< 0.18 thin vertical bar & > 1.35 wide horizontal bar)
    # MUST BOTH be rejected (kills survivor #79 `aspect < 0.18 and aspect > 1.35`!).

    # 1. Thin vertical bars: ch=36, cw=5 -> aspect = 5/36 = 0.1389 < 0.18 -> rejected!
    thin = _make_uniform_glyph_crop(40, 300, num_glyphs=6, cw=5, ch=36, x_start=10, x_step=30, bottom_y=38)
    ok_thin, cnt_thin, unif_thin = burned_detect._validate_glyph_uniformity(thin)
    assert (ok_thin, cnt_thin, unif_thin) == (False, 0, 0.0)

    # 2. Wide horizontal bars: bh=40 (min_ch=18), ch=24, cw=40 -> aspect = 40/24 = 1.667 > 1.35 -> rejected!
    wide = _make_uniform_glyph_crop(40, 420, num_glyphs=6, cw=40, ch=24, x_start=10, x_step=60, bottom_y=38)
    ok_wide, cnt_wide, unif_wide = burned_detect._validate_glyph_uniformity(wide)
    assert (ok_wide, cnt_wide, unif_wide) == (False, 0, 0.0)

    # 3. Valid aspect ratios including near-lower (6/33=0.1818) and exact-upper (27/20=1.35) -> accepted!
    ok_low, cnt_low, unif_low = burned_detect._validate_glyph_uniformity(
        _make_uniform_glyph_crop(40, 300, num_glyphs=6, cw=6, ch=33, x_start=10, x_step=30, bottom_y=38)
    )
    assert ok_low is True and cnt_low == 6 and unif_low > 0.7

    ok_hi, cnt_hi, unif_hi = burned_detect._validate_glyph_uniformity(
        _make_uniform_glyph_crop(36, 360, num_glyphs=6, cw=27, ch=20, x_start=10, x_step=50, bottom_y=34)
    )
    assert ok_hi is True and cnt_hi == 6 and unif_hi > 0.7

    # 4. Crop size gates: bh < 16 or bw < 24 -> (False, 0, 0.0); exact (16, 24) does not fail size check
    assert burned_detect._validate_glyph_uniformity(np.ones((15, 100), dtype=np.uint8)) == (False, 0, 0.0)
    assert burned_detect._validate_glyph_uniformity(np.ones((30, 23), dtype=np.uint8)) == (False, 0, 0.0)

    # 5. Only 3 valid glyphs (< 4) -> rejected
    three = _make_uniform_glyph_crop(40, 200, num_glyphs=3, cw=14, ch=30, x_start=10, x_step=30, bottom_y=38)
    assert burned_detect._validate_glyph_uniformity(three) == (False, 0, 0.0)

    # 6. Misaligned baselines (wildly varying bottoms) -> rejected
    bad_base = np.zeros((60, 300), dtype=np.uint8)
    for i, bot in enumerate([28, 58, 30, 56, 32, 58]):
        x0 = 10 + i * 40
        bad_base[bot - 26 : bot, x0 : x0 + 14] = 1
    ok_bb, _, unif_bb = burned_detect._validate_glyph_uniformity(bad_base)
    assert ok_bb is False and unif_bb == 0.0

    # 7. Wildly inconsistent glyph heights on the same baseline -> rejected
    bad_h = np.zeros((60, 320), dtype=np.uint8)
    for i, ch in enumerate([27, 56, 27, 56, 27, 56]):
        x0 = 10 + i * 45
        bad_h[58 - ch : 58, x0 : x0 + 16] = 1
    ok_bh, _, unif_bh = burned_detect._validate_glyph_uniformity(bad_h)
    assert ok_bh is False and unif_bh == 0.0


def test_detect_burned_captions_dynamic_temporal_gate_kills_and_to_or():
    # Target 2.5: Kill `mean_change >= 0.30 and distinct_word_changes >= 2` -> `or` mutant #353!
    y = int(round(0.76 * 1920))

    # Case A: distinct_word_changes >= 2 (3 big word transitions) BUT mean_change < 0.30
    # Sequence of 10 frames: [A, A, A, B, B, B, C, C, D, D] -> 3 big transitions (~0.75 each), 6 static (0.0)
    # mean_change ~ 2.25 / 9 = 0.25 < 0.30, distinct_word_changes == 3 >= 2.
    # Under mutant #353 (`or`), confidence reaches ~0.91 >= 0.85 -> falsely returns True!
    fr_a = _make_subtitle_frame("DISTRIBUTION BEATS ALL", y_frac=0.76)
    fr_b = _make_subtitle_frame("ATTENTION COMPOUNDS", y_frac=0.76)
    fr_c = _make_subtitle_frame("MODERN MARKETS SHIFT", y_frac=0.76)
    fr_d = _make_subtitle_frame("FOUNDERS SHIP DAILY", y_frac=0.76)
    seq_low_mean = [fr_a, fr_a, fr_a, fr_b, fr_b, fr_b, fr_c, fr_c, fr_d, fr_d]

    # Verify our sequence actually satisfies the exact precondition: distinct >= 2 and mean < 0.30
    masks_a = [burned_detect._glyph_stroke_mask(f)[y - 90 : y + 40, 108:972] for f in seq_low_mean]
    pcs_a = [burned_detect._mask_change_ratio(masks_a[i], masks_a[i + 1]) for i in range(len(masks_a) - 1)]
    assert sum(1 for c in pcs_a if c >= 0.34) >= 2
    assert float(np.mean(pcs_a)) < 0.30

    res_low_mean = burned_detect.detect_burned_captions_from_frames(seq_low_mean)
    assert res_low_mean.has_burned_captions is False, res_low_mean
    assert res_low_mean.confidence == 0.0

    # Case B: mean_change >= 0.30 BUT distinct_word_changes == 1 (< 2)!
    # 5 frames (4 pairs): pair 0->1 is a big phrase change (~0.80 >= 0.34, count=1),
    # pairs 1->2, 2->3, 3->4 change only the trailing short token (~0.20..0.30 < 0.34, count=0),
    # so mean_change >= 0.30 while distinct_word_changes == 1!
    # Under mutant #353 (`or`), confidence reaches >= 0.85 -> falsely returns True!
    f0 = _make_subtitle_frame("SHIFTED FAR", y_frac=0.76, x=520)
    f1 = _make_subtitle_frame("FOUNDERS SHIP NOW A1", y_frac=0.76, x=110)
    f2 = _make_subtitle_frame("FOUNDERS SHIP NOW B9", y_frac=0.76, x=112)
    f3 = _make_subtitle_frame("FOUNDERS SHIP NOW C4", y_frac=0.76, x=110)
    f4 = _make_subtitle_frame("FOUNDERS SHIP NOW D7", y_frac=0.76, x=112)
    seq_one_shift = [f0, f1, f2, f3, f4]

    masks_b = [burned_detect._glyph_stroke_mask(f)[y - 90 : y + 40, 108:972] for f in seq_one_shift]
    pcs_b = [burned_detect._mask_change_ratio(masks_b[i], masks_b[i + 1]) for i in range(len(masks_b) - 1)]
    assert sum(1 for c in pcs_b if c >= 0.34) == 1, f"Expected exactly 1 shift >= 0.34, got pcs={pcs_b}"
    assert float(np.mean(pcs_b)) >= 0.30, f"Expected mean >= 0.30, got pcs={pcs_b}"

    res_one_shift = burned_detect.detect_burned_captions_from_frames(seq_one_shift)
    assert res_one_shift.has_burned_captions is False, res_one_shift
    assert res_one_shift.confidence == 0.0


# ---------------------------------------------------------------------------
# Bonus fast unit tests for burned_detect helpers (_pick_sample_clip_times,
# _mask_change_ratio, _glyph_stroke_mask, _decode_cropped_frame, sample_cropped_frames)
# ---------------------------------------------------------------------------


def test_pick_sample_clip_times_flat_nested_and_topup():
    assert burned_detect._pick_sample_clip_times(0.0, [], []) == []
    assert burned_detect._pick_sample_clip_times(0.05, [], []) == []

    # Flat word list with invalid entries, out-of-bounds words, exact boundary words, unsorted order
    flat_words = [
        {"word": "bad_missing"},
        {"start": "nan_str", "end": 1.0},
        {"start": 0.0, "end": 0.01},   # mid = 0.005 < 0.02 (ignored)
        {"start": 9.99, "end": 10.0},  # mid = 9.995 > 9.98 (ignored)
        {"start": 0.02, "end": 0.02},  # exact lower bound 0.02
        {"start": 9.98, "end": 9.98},  # exact upper bound 9.98
        *[{"start": 0.5 + i * 0.4, "end": 0.7 + i * 0.4} for i in range(20)],
    ]
    times_flat = burned_detect._pick_sample_clip_times(10.0, list(reversed(flat_words)), [10.0])
    assert len(times_flat) == 14
    assert times_flat == sorted(times_flat)
    assert times_flat[0] == pytest.approx(0.02)
    assert times_flat[-1] == pytest.approx(9.98)

    # Nested multi-segment words with offset accumulation
    seg_words = [
        [{"start": 0.5 + i * 0.5, "end": 0.8 + i * 0.5} for i in range(8)],
        [{"start": 0.5 + i * 0.5, "end": 0.8 + i * 0.5} for i in range(8)],
    ]
    times_nested = burned_detect._pick_sample_clip_times(10.0, seg_words, [5.0, 5.0], target_samples=12)
    assert len(times_nested) == 12
    assert any(t < 5.0 for t in times_nested)
    assert any(t > 5.0 for t in times_nested)

    # target_samples clamping to [MIN_SAMPLES, MAX_SAMPLES]
    times_clamped_lo = burned_detect._pick_sample_clip_times(10.0, seg_words, [5.0, 5.0], target_samples=2)
    assert len(times_clamped_lo) == burned_detect.MIN_SAMPLES
    times_clamped_hi = burned_detect._pick_sample_clip_times(10.0, seg_words, [5.0, 5.0], target_samples=99)
    assert len(times_clamped_hi) == burned_detect.MAX_SAMPLES

    # Sparse words trigger uniform top-up
    times_topup = burned_detect._pick_sample_clip_times(8.0, [[{"start": 1.0, "end": 1.2}]], [8.0])
    assert burned_detect.MIN_SAMPLES <= len(times_topup) <= burned_detect.MAX_SAMPLES


def test_mask_change_ratio_exact_boundaries():
    # Identical masks with union >= 20 -> 0.0
    a = np.zeros((30, 30), dtype=np.uint8)
    a[10:15, 10:15] = 1
    assert burned_detect._mask_change_ratio(a, a) == pytest.approx(0.0)

    # Disjoint masks with union >= 20 -> 1.0
    b = np.zeros((30, 30), dtype=np.uint8)
    b[20:25, 20:25] = 1
    assert burned_detect._mask_change_ratio(a, b) == pytest.approx(1.0)

    # Small masks with dilated union < 20 -> 0.0 (kills return 1.0, union <= 20, union < 21!)
    s1 = np.zeros((30, 30), dtype=np.uint8)
    s2 = np.zeros((30, 30), dtype=np.uint8)
    s1[5, 5] = 1    # 3x3 dilation = 9 px
    s2[15, 15] = 1  # 3x3 dilation = 9 px -> union = 18 < 20
    assert burned_detect._mask_change_ratio(s1, s2) == pytest.approx(0.0)

    # Exact dilated union == 20: 1x4 bar dilates to 3x6 = 18, plus 1 pixel adjacent to another row -> 20
    u20_a = np.zeros((30, 30), dtype=np.uint8)
    u20_b = np.zeros((30, 30), dtype=np.uint8)
    u20_a[5, 5:8] = 1    # 3x5 = 15 px
    u20_b[5, 7:9] = 1    # overlaps at cols 6..8, extends col 9 (3 px) -> 18 px; add 1 more pixel at (8, 5)
    u20_b[6, 5] = 1      # adds 2 new px at row 7 (wait: check exact union)
    # Build exact 20-px dilated union cleanly: two disjoint 1x1 pixels (9 + 9 = 18) + one pixel 1 col right of s1 (+3 = 21) -> wait:
    # 1x2 bar dilates to 3x4 = 12; two pixels with 1-col overlap: (5,5)+(5,6) -> 12, and (15,15)+(16,15) -> 12? No 12+12=24.
    # 2x2 square dilates to 4x4 = 16; add 1 pixel at (7, 5) -> adds 1 row of 3 + 1? Let's verify 16 + 4 = 20:
    # (5,5)..(6,6) dilates to [4..7, 4..7] = 16 px. Add pixel at (5, 7) -> dilates [4..6, 6..8] -> adds column 8 rows 4..6 = 3 px (19).
    # Add pixel at (6, 7) -> adds (7, 8) = 1 px -> exact union == 20!
    m19_a = np.zeros((30, 30), dtype=np.uint8)
    m19_b = np.zeros((30, 30), dtype=np.uint8)
    m19_a[5:7, 5:7] = 1  # 16 px
    m19_b[5, 7] = 1      # +3 px -> total union == 19 (< 20) -> 0.0
    assert burned_detect._mask_change_ratio(m19_a, m19_b) == pytest.approx(0.0)

    m20_b = m19_b.copy()
    m20_b[6, 7] = 1      # +1 px -> exact total union == 20 -> > 0.0!
    assert burned_detect._mask_change_ratio(m19_a, m20_b) > 0.0


def test_glyph_stroke_mask_vivid_and_dark_on_white_pill_vs_bright_wall():
    # Vivid yellow text on dark outline -> detected
    fr_vivid = _make_subtitle_frame("VIVID GOLD", y_frac=0.72, fill_bgr=(0, 230, 255))
    mask_vivid = burned_detect._glyph_stroke_mask(fr_vivid)
    assert int(mask_vivid[int(0.65 * 1920) : int(0.80 * 1920), :].sum()) > 500

    # Dark text on compact white pill (row_white_frac ~ 0.40 in [0.08, 0.72]) -> dark_glyph fires on dark pixels
    fr_pill = _make_clean_frame(200, 400, bg=(40, 40, 40))
    cv2.rectangle(fr_pill, (120, 60), (280, 140), (245, 245, 245), -1)  # 160/400 = 0.40 white frac
    cv2.putText(fr_pill, "DARK", (130, 120), cv2.FONT_HERSHEY_DUPLEX, 1.4, (15, 15, 15), 4, cv2.LINE_AA)
    mask_pill = burned_detect._glyph_stroke_mask(fr_pill)
    dark_px_pill = cv2.cvtColor(fr_pill, cv2.COLOR_BGR2GRAY) <= 55
    assert int(mask_pill[dark_px_pill].sum()) > 100

    # Dark text on full white wall (row_white_frac > 0.72) -> dark_glyph rejected on dark pixels
    fr_wall = np.full((200, 400, 3), 245, dtype=np.uint8)
    cv2.putText(fr_wall, "WALL", (130, 120), cv2.FONT_HERSHEY_DUPLEX, 1.4, (15, 15, 15), 4, cv2.LINE_AA)
    mask_wall = burned_detect._glyph_stroke_mask(fr_wall)
    dark_px_wall = cv2.cvtColor(fr_wall, cv2.COLOR_BGR2GRAY) <= 55
    assert int(mask_wall[dark_px_wall].sum()) == 0


def test_decode_cropped_frame_and_sample_cropped_frames(monkeypatch):
    seen_cmds: list[tuple[list[str], dict]] = []
    expected_bytes = burned_detect.OUT_W * burned_detect.OUT_H * 3

    def fake_run(cmd, **kw):
        seen_cmds.append((list(cmd), dict(kw)))
        return subprocess.CompletedProcess(cmd, 0, stdout=bytes(expected_bytes), stderr=b"")

    monkeypatch.setattr(ffmpeg_bin, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", fake_run)

    fr = burned_detect._decode_cropped_frame("clip.mp4", 0.5, (405, 720, 438, 0))
    assert isinstance(fr, np.ndarray) and fr.shape == (burned_detect.OUT_H, burned_detect.OUT_W, 3)
    cmd0, kw0 = seen_cmds[0]
    assert cmd0[cmd0.index("-ss") + 1] == "0.500"
    assert cmd0[cmd0.index("-f") + 1] == "rawvideo"
    assert kw0["capture_output"] is True and kw0["timeout"] == 15.0 and kw0["check"] is False

    # Returncode != 0 with full bytes -> None (kills `or -> and` mutant!)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=bytes(expected_bytes), stderr=b""))
    assert burned_detect._decode_cropped_frame("clip.mp4", 0.5, (405, 720, 438, 0)) is None

    # Short bytes -> None
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=b"short", stderr=b""))
    assert burned_detect._decode_cropped_frame("clip.mp4", 0.5, (405, 720, 438, 0)) is None

    # sample_cropped_frames guards
    assert burned_detect.sample_cropped_frames("x.mp4", [], [], [], 1280, 720) == []
    assert burned_detect.sample_cropped_frames("x.mp4", [{"start": 0.0, "end": 5.0}], [], [], 0, 720) == []
    assert burned_detect.sample_cropped_frames("x.mp4", [{"start": 0.0, "end": 5.0}], [], [], 1280, 0) == []

    # Multi-segment sampling with fallback default crop box and filtering out None decodes
    decoded_calls: list[tuple[float, tuple[int, int, int, int]]] = []

    def fake_decode(_media, source_t, box):
        decoded_calls.append((source_t, box))
        if len(decoded_calls) == 1:
            return None
        return _make_clean_frame(16, 16)

    monkeypatch.setattr(burned_detect, "_decode_cropped_frame", fake_decode)
    segs = [{"start": 10.0, "end": 15.0}, {"start": 30.0, "end": 35.0}]
    trajs = [{"fps": 25.0, "frames": [[438.0, 0.0, 405.0, 720.0]] * 125}]  # second segment has no traj -> fallback!
    words = [
        [{"start": 0.5 + i * 0.6, "end": 0.8 + i * 0.6} for i in range(7)],
        [{"start": 0.5 + i * 0.6, "end": 0.8 + i * 0.6} for i in range(7)],
    ]
    sampled = burned_detect.sample_cropped_frames("x.mp4", segs, trajs, words, 1280, 720, target_samples=10)
    assert len(sampled) == len(decoded_calls) - 1 == 9
    assert any(10.0 <= t <= 15.0 for t, _ in decoded_calls)
    assert any(30.0 <= t <= 35.0 for t, _ in decoded_calls)
    assert any(box == renderer.default_crop_box(1280, 720) for _, box in decoded_calls)


def test_qc_handles_both_9col_ass_py_and_10col_standard_ass() -> None:
    """Regression: ass.py emits 9-column [Events] without Effect; qc must parse both 9-col (even without commas in text) and 10-col ASS without newline bleeding."""
    from publikclip_pipeline.captions import ass as ass_mod
    from publikclip_pipeline.render import qc

    words = [ass_mod.Word("HELLO", 0.0, 0.5), ass_mod.Word("WORLD", 0.5, 1.0)]
    doc = ass_mod.build_ass(words, [], preset_name="classic")
    assert qc._check_active_word_highlight(doc) is True

    doc_9col_nocomma = (
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Text\n"
        "Dialogue: 0,0:00:00.00,0:00:00.50,Cap,,0,0,0,{\\c&H0000FFFF&}ONE {\\c&H00FFFFFF&}TWO\n"
    )
    assert qc._check_active_word_highlight(doc_9col_nocomma) is True

    doc_9col_mono = (
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Text\n"
        "Dialogue: 0,0:00:00.00,0:00:00.50,Cap,,0,0,0,{\\c&H00FFFFFF&}ONE {\\c&H00FFFFFF&}TWO\n"
    )
    assert qc._check_active_word_highlight(doc_9col_mono) is False

    doc_10col = (
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:00.00,0:00:00.50,Cap,,0,0,0,,{\\c&H0000FFFF&}ONE {\\c&H00FFFFFF&}TWO\n"
    )
    assert qc._check_active_word_highlight(doc_10col) is True
