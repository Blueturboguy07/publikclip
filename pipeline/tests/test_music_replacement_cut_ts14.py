"""Rule-based examples and Hypothesis property test for music-video rule TS14.

Verbatim rule (pipeline/docs/INVARIANTS.md):
  TS14 A replacement shot is a visible cut. For a dark stretch that is replaced
  (not the opening), let p be the shot of the span before it and v(w) the score
  of a candidate window w. The chosen w maximises v(w) * (0.35 if shot(w) = p
  else 1), so another bright shot is taken whenever its score is more than 0.35
  times the best one from the shot already on screen, and small decoding
  differences between systems cannot leave one shot on screen for several cuts.
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from publikclip_pipeline.music import beat_edit

SEED = 20261228
STEP = 0.25

PROP = settings(
    max_examples=30,
    derandomize=True,
    deadline=None,
    database=None,
    suppress_health_check=list(HealthCheck),
)


def _sample(
    t: float,
    *,
    luma: float = 110.0,
    dark_frac: float = 0.02,
    sharpness: float = 200.0,
    cut_diff: float = 2.0,
    faces: list[tuple[float, float, float, float, float]] | None = None,
    saliency_cx: float = 0.5,
) -> beat_edit.FrameSample:
    return beat_edit.FrameSample(
        t=round(t, 4),
        luma=luma,
        dark_frac=dark_frac,
        sharpness=sharpness,
        cut_diff=cut_diff,
        faces=list(faces or []),
        saliency_cx=saliency_cx,
    )


def _bright_segment(
    t0: float,
    t1: float,
    *,
    luma: float,
    sharpness: float,
    face_score: float,
    face_cx: float = 0.5,
    new_shot: bool = True,
    step: float = STEP,
) -> list[beat_edit.FrameSample]:
    """Generate bright synthetic frames with a persistent high-confidence face."""
    fw, fh = 0.16, 0.30
    x1 = max(0.05, min(0.95 - fw, face_cx - fw / 2.0))
    y1 = 0.20
    face = (x1, y1, x1 + fw, y1 + fh, face_score)
    out: list[beat_edit.FrameSample] = []
    n = int(round((t1 - t0) / step))
    for i in range(n):
        out.append(
            _sample(
                t0 + i * step,
                luma=luma,
                dark_frac=0.02,
                sharpness=sharpness,
                cut_diff=30.0 if (i == 0 and new_shot and t0 > 0.0) else 2.0,
                faces=[face],
                saliency_cx=face_cx,
            )
        )
    return out


def _dark_segment(
    t0: float,
    t1: float,
    *,
    new_shot: bool = True,
    step: float = STEP,
) -> list[beat_edit.FrameSample]:
    """Generate near-black synthetic frames that TS10 must replace."""
    out: list[beat_edit.FrameSample] = []
    n = int(round((t1 - t0) / step))
    for i in range(n):
        out.append(
            _sample(
                t0 + i * step,
                luma=5.0,
                dark_frac=0.98,
                sharpness=10.0,
                cut_diff=30.0 if (i == 0 and new_shot and t0 > 0.0) else 2.0,
                faces=[],
                saliency_cx=0.5,
            )
        )
    return out


def _shots_from_samples(samples: list[beat_edit.FrameSample], step: float = STEP) -> list[beat_edit.ShotInfo]:
    """Group FrameSample list into ShotInfo objects separated by SCENE_CUT_MAD."""
    shots: list[beat_edit.ShotInfo] = []
    if not samples:
        return shots
    start_idx = 0
    for idx in range(1, len(samples) + 1):
        is_end = idx == len(samples) or samples[idx].cut_diff >= beat_edit.SCENE_CUT_MAD
        if is_end:
            grp = samples[start_idx:idx]
            has_face = any(bool(s.faces) for s in grp)
            best_f = max(
                grp,
                key=lambda s: max((f[4] * (f[2] - f[0]) * (f[3] - f[1]) for f in s.faces), default=0.0),
            )
            best_score = max((f[4] for f in best_f.faces), default=0.0)
            best_area = max(((f[2] - f[0]) * (f[3] - f[1]) for f in best_f.faces), default=0.0)
            mean_l = float(np.mean([s.luma for s in grp]))
            mean_sh = float(np.mean([s.sharpness for s in grp]))
            shots.append(
                beat_edit.ShotInfo(
                    start=grp[0].t,
                    end=round(grp[-1].t + step, 4),
                    samples=list(grp),
                    mean_luma=mean_l,
                    min_luma=float(np.min([s.luma for s in grp])),
                    dark_frac=float(np.mean([s.dark_frac for s in grp])),
                    sharpness=mean_sh,
                    has_face=has_face,
                    best_face_score=best_score,
                    best_face_area=best_area,
                    best_face_t=best_f.t,
                    opening_score=(1.0 if has_face else 0.0) * best_score + mean_l / 255.0 + mean_sh / 400.0,
                    visual_score=(1.0 if has_face else 0.0) * best_score + mean_l / 255.0 + mean_sh / 400.0,
                )
            )
            start_idx = idx
    return shots


def _shot_index_of(shots: list[beat_edit.ShotInfo], src_start: float, src_end: float) -> int:
    mid = 0.5 * (src_start + src_end)
    for i, sh in enumerate(shots):
        if sh.start - 1e-6 <= mid < sh.end + 1e-6:
            return i
    raise AssertionError(f"Span [{src_start}, {src_end}] (mid={mid}) did not fall inside any shot")


def _span_covering(spans: list[dict], out_mid: float) -> tuple[int, dict]:
    for idx, sp in enumerate(spans):
        if sp["out_start"] - 1e-6 <= out_mid < sp["out_end"] + 1e-6:
            return idx, sp
    raise AssertionError(f"No planned span covers output t={out_mid}")


def test_ts14_dark_replacement_cuts_to_other_bright_shot_over_stronger_previous_shot(monkeypatch):
    """TS14: when the previous shot has an unused higher-scoring window and another bright shot
    has score > 0.35x of it, replacing a dark stretch cuts visibly to the other shot."""
    # Shot 0 [0..6]: strong bright face shot; clip uses [4..6] for span 0, leaving [0..4] unused.
    # Shot 1 [6..8]: dark stretch inside clip [6..8].
    # Shot 2 [8..12]: distinct bright shot, weaker than Shot 0 but well above 0.35x of Shot 0.
    samples = (
        _bright_segment(0.0, 6.0, luma=140.0, sharpness=260.0, face_score=0.95, face_cx=0.45, new_shot=False)
        + _dark_segment(6.0, 8.0, new_shot=True)
        + _bright_segment(8.0, 12.0, luma=108.0, sharpness=185.0, face_score=0.85, face_cx=0.55, new_shot=True)
    )
    shots = _shots_from_samples(samples)
    assert len(shots) == 3

    monkeypatch.setattr(beat_edit, "analyze_source_video", lambda *a, **k: (samples, shots, 12.0))
    plan = beat_edit.plan_beat_visual_edit("source.mp4", 4.0, 8.0, [4.0, 6.0, 8.0], src_w=1920, src_h=1080)
    assert plan["enabled"] is True
    spans = plan["spans"]

    _, opening = _span_covering(spans, 1.0)
    idx_rep, replaced = _span_covering(spans, 3.0)
    assert idx_rep >= 1

    prev_shot = _shot_index_of(shots, opening["src_start"], opening["src_end"])
    rep_shot = _shot_index_of(shots, replaced["src_start"], replaced["src_end"])

    assert prev_shot == 0
    assert rep_shot == 2
    assert rep_shot != prev_shot
    assert replaced["mean_luma"] >= beat_edit.DARK_LUMA_REJECT


def test_ts14_single_bright_shot_may_repeat_for_dark_replacement(monkeypatch):
    """TS14: when only one bright shot exists in the source, a replaced dark stretch may
    repeat that bright shot rather than staying dark or failing."""
    samples = (
        _bright_segment(0.0, 6.0, luma=125.0, sharpness=220.0, face_score=0.92, new_shot=False)
        + _dark_segment(6.0, 8.0, new_shot=True)
    )
    shots = _shots_from_samples(samples)
    assert len(shots) == 2

    monkeypatch.setattr(beat_edit, "analyze_source_video", lambda *a, **k: (samples, shots, 8.0))
    plan = beat_edit.plan_beat_visual_edit("source.mp4", 4.0, 8.0, [4.0, 6.0, 8.0], src_w=1920, src_h=1080)
    assert plan["enabled"] is True
    spans = plan["spans"]
    assert spans[0]["out_start"] == pytest.approx(0.0, abs=1e-3)
    assert spans[-1]["out_end"] == pytest.approx(4.0, abs=1e-3)

    _, opening = _span_covering(spans, 1.0)
    _, replaced = _span_covering(spans, 3.0)
    assert _shot_index_of(shots, opening["src_start"], opening["src_end"]) == 0
    assert _shot_index_of(shots, replaced["src_start"], replaced["src_end"]) == 0
    assert replaced["mean_luma"] >= beat_edit.DARK_LUMA_REJECT


@pytest.mark.parametrize("delta_luma,delta_sharp,delta_face", [
    (0.0, 0.0, 0.0),
    (1.2, 3.0, 0.008),
    (-1.2, -3.0, -0.008),
])
def test_ts14_near_tie_between_shots_always_cuts_visibly_across_dark_stretches(
    monkeypatch, delta_luma, delta_sharp, delta_face
):
    """TS14: near-tied bright shots with small decoding jitter never leave one shot on screen
    across replaced dark stretches."""
    # Shot 0 [0..8]: bright face shot (clip starts at 6..8, leaving [0..6] unused).
    # Shot 1 [8..12]: two consecutive 2s dark stretches inside clip [8..12].
    # Shot 2 [12..20]: near-tied bright face shot (8s long, plenty of unused subwindows).
    samples = (
        _bright_segment(
            0.0, 8.0,
            luma=120.0 + delta_luma,
            sharpness=210.0 + delta_sharp,
            face_score=0.90 + delta_face,
            face_cx=0.42,
            new_shot=False,
        )
        + _dark_segment(8.0, 12.0, new_shot=True)
        + _bright_segment(
            12.0, 20.0,
            luma=120.0,
            sharpness=210.0,
            face_score=0.90,
            face_cx=0.58,
            new_shot=True,
        )
    )
    shots = _shots_from_samples(samples)
    assert len(shots) == 3

    monkeypatch.setattr(beat_edit, "analyze_source_video", lambda *a, **k: (samples, shots, 20.0))
    plan = beat_edit.plan_beat_visual_edit("source.mp4", 6.0, 12.0, [6.0, 8.0, 10.0, 12.0], src_w=1920, src_h=1080)
    assert plan["enabled"] is True
    spans = plan["spans"]

    _, sp0 = _span_covering(spans, 1.0)
    _, sp1 = _span_covering(spans, 3.0)
    _, sp2 = _span_covering(spans, 5.0)
    sh0 = _shot_index_of(shots, sp0["src_start"], sp0["src_end"])
    sh1 = _shot_index_of(shots, sp1["src_start"], sp1["src_end"])
    sh2 = _shot_index_of(shots, sp2["src_start"], sp2["src_end"])

    assert sh0 in (0, 2)
    assert sh1 != sh0, f"First dark replacement stayed on shot {sh0}"
    assert sh2 != sh1, f"Second dark replacement stayed on shot {sh1}"
    assert sp1["mean_luma"] >= beat_edit.DARK_LUMA_REJECT
    assert sp2["mean_luma"] >= beat_edit.DARK_LUMA_REJECT


def test_ts14_dark_stretch_between_two_pieces_of_same_shot(monkeypatch):
    """TS14: when a dark stretch sits between two bright pieces of the same shot (no scene cut),
    the replacement cuts to another bright shot rather than jumping to the other piece of the same shot."""
    # Shot 0 [0..8] (one continuous ShotInfo):
    #   piece 1 [0..2]: bright strong face
    #   dark dip [2..4]: near-black (no scene cut)
    #   piece 2 [4..8]: bright strong face (unused [6..8] and native [4..6])
    # Shot 1 [8..12]: another bright face shot, slightly weaker than Shot 0 but > 0.35x of it.
    samples = (
        _bright_segment(0.0, 2.0, luma=138.0, sharpness=250.0, face_score=0.95, face_cx=0.45, new_shot=False)
        + _dark_segment(2.0, 4.0, new_shot=False)
        + _bright_segment(4.0, 8.0, luma=138.0, sharpness=250.0, face_score=0.95, face_cx=0.45, new_shot=False)
        + _bright_segment(8.0, 12.0, luma=108.0, sharpness=185.0, face_score=0.85, face_cx=0.58, new_shot=True)
    )
    shots = _shots_from_samples(samples)
    assert len(shots) == 2

    monkeypatch.setattr(beat_edit, "analyze_source_video", lambda *a, **k: (samples, shots, 12.0))
    plan = beat_edit.plan_beat_visual_edit("source.mp4", 0.0, 6.0, [0.0, 2.0, 4.0, 6.0], src_w=1920, src_h=1080)
    assert plan["enabled"] is True
    spans = plan["spans"]

    _, piece1 = _span_covering(spans, 1.0)
    _, replaced = _span_covering(spans, 3.0)
    _, piece2 = _span_covering(spans, 5.0)

    sh_piece1 = _shot_index_of(shots, piece1["src_start"], piece1["src_end"])
    sh_replaced = _shot_index_of(shots, replaced["src_start"], replaced["src_end"])
    sh_piece2 = _shot_index_of(shots, piece2["src_start"], piece2["src_end"])

    assert sh_piece1 == 0
    assert sh_replaced == 1
    assert sh_replaced != sh_piece1
    assert sh_piece2 == 0
    assert replaced["mean_luma"] >= beat_edit.DARK_LUMA_REJECT


@PROP
@seed(SEED)
@given(
    n_other_bright=st.integers(min_value=0, max_value=3),
    n_dark_spans=st.integers(min_value=1, max_value=3),
    span_dur=st.sampled_from([1.5, 2.0]),
    prev_luma=st.floats(min_value=125.0, max_value=150.0, allow_nan=False, allow_infinity=False),
    prev_sharp=st.floats(min_value=220.0, max_value=270.0, allow_nan=False, allow_infinity=False),
    prev_face=st.floats(min_value=0.90, max_value=0.96, allow_nan=False, allow_infinity=False),
    other_luma=st.floats(min_value=95.0, max_value=135.0, allow_nan=False, allow_infinity=False),
    other_sharp=st.floats(min_value=170.0, max_value=230.0, allow_nan=False, allow_infinity=False),
    other_face=st.floats(min_value=0.83, max_value=0.93, allow_nan=False, allow_infinity=False),
)
def test_property_ts14_replaced_dark_stretch_is_visible_cut(
    n_other_bright,
    n_dark_spans,
    span_dur,
    prev_luma,
    prev_sharp,
    prev_face,
    other_luma,
    other_sharp,
    other_face,
):
    """TS14 property: every replaced dark stretch (not the opening) cuts to a different shot
    whenever another bright shot with score > 0.35x of the previous shot exists, and stays
    bright even when only one bright shot exists."""
    # Shot 0 has 3*span_dur seconds so it always has ample unused bright footage alongside the clip's opening span.
    shot0_len = round(3.0 * span_dur, 4)
    clip_start = round(2.0 * span_dur, 4)
    dark_len = round(n_dark_spans * span_dur, 4)
    clip_end = round(shot0_len + dark_len, 4)

    samples = _bright_segment(
        0.0, shot0_len, luma=prev_luma, sharpness=prev_sharp, face_score=prev_face, face_cx=0.45, new_shot=False
    )
    samples += _dark_segment(shot0_len, clip_end, new_shot=True)

    cursor = clip_end
    other_len = round(3.0 * span_dur, 4)
    for k in range(n_other_bright):
        samples += _bright_segment(
            cursor,
            round(cursor + other_len, 4),
            luma=other_luma,
            sharpness=other_sharp,
            face_score=other_face,
            face_cx=0.40 + 0.08 * (k % 3),
            new_shot=True,
        )
        cursor = round(cursor + other_len, 4)

    media_dur = cursor
    shots = _shots_from_samples(samples)
    beats_abs = [round(clip_start + i * span_dur, 4) for i in range(n_dark_spans + 2)]

    orig = beat_edit.analyze_source_video
    beat_edit.analyze_source_video = lambda *a, **k: (samples, shots, media_dur)
    try:
        plan = beat_edit.plan_beat_visual_edit("source.mp4", clip_start, clip_end, beats_abs, src_w=1920, src_h=1080)
    finally:
        beat_edit.analyze_source_video = orig

    assert plan["enabled"] is True
    spans = plan["spans"]
    assert spans
    assert spans[0]["out_start"] == pytest.approx(0.0, abs=1e-3)
    assert spans[-1]["out_end"] == pytest.approx(clip_end - clip_start, abs=1e-3)

    for sp in spans:
        assert sp["mean_luma"] >= beat_edit.DARK_LUMA_REJECT
        assert 0.0 <= sp["src_start"] < sp["src_end"] <= media_dur + 1e-3

    # Check every non-opening span covering a dark stretch.
    for k in range(1, n_dark_spans + 1):
        out_mid = round((k + 0.5) * span_dur, 4)
        idx, sp = _span_covering(spans, out_mid)
        assert idx >= 1
        prev_sp = spans[idx - 1]
        prev_shot = _shot_index_of(shots, prev_sp["src_start"], prev_sp["src_end"])
        cur_shot = _shot_index_of(shots, sp["src_start"], sp["src_end"])
        if n_other_bright >= 1:
            assert cur_shot != prev_shot, (
                f"TS14 violated at dark span {k}: stayed on shot {cur_shot} "
                f"(n_other_bright={n_other_bright}, prev_luma={prev_luma:.1f}, other_luma={other_luma:.1f})"
            )
        else:
            assert cur_shot == 0
