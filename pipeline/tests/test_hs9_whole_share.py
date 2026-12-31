"""HS9: the recorded `whole_share` of a clip (docs/INVARIANTS.md, "A layout wish" and the whole width of a call).

Contract: `whole_share` = the share of ALL trajectory frames of the WHOLE clip that show the whole width of the source
over the blurred copy, to 3 places; absent when it is 0 and with the option `music_video`. A learning system reads it (above 0.5
means "blurred background"), so a clip that mixes whole width and crops must give the true share.

The camera stage runs as usual; then the frames of each saved trajectory are set to a mix we choose, and the render
stage reads them. The expected share is counted from that choice alone.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, seed, strategies as st

from publikclip_pipeline.autoclip_profile import render as render_mod
from publikclip_pipeline.camera import stage as camera_mod
from test_hs9_layout_wish import WISH, _prop, make_clip, talkers

SEED = 20261230
SW, SH = 1920, 1080
FPS = 25
GAP = 0.6                                       # seconds of source left out between two segments
WHOLE_H = SW * 1920 / 1080
WHOLE = [0.0, round((SH - WHOLE_H) / 2, 2), float(SW), round(WHOLE_H, 2)]
CROPS = [                                       # none of these shows the whole width
    [656.25, 0.0, 607.5, 1080.0],               # the crop of the layout full, in the middle
    [0.0, 0.0, 607.5, 1080.0],                  # the same at the left edge
    [1312.5, 0.0, 607.5, 1080.0],               # and at the right edge
    [595.5, 0.0, 729.0, 1080.0],                # the crop of tall
    [489.7, 0.0, 940.65, 1080.0],               # the crop of bands
]


def W(n):
    return [True] * n


def C(n):
    return [False] * n


def _with_frames(traj, whole, crop):
    """The saved trajectory with these frames; everything that is listed per frame gets the same length."""
    n = len(whole)
    frames = [list(WHOLE) if w else list(crop) for w in whole]
    meta = dict(traj["meta"])
    for key in ("followed", "faces"):
        per_frame = meta[key]
        meta[key] = {str(i): per_frame[str(min(i, len(per_frame) - 1))] for i in range(n)}
    cuts = [i for i in range(1, n) if whole[i] != whole[i - 1]]
    meta.update(length_s=n / FPS, picture_cuts=[c / FPS for c in cuts])
    return {**traj, "frames": frames, "cuts": cuts, "punches": [], "meta": meta}


def share_of(segments, *, wish=False, options=None, mode="speech", crop=0):
    """Renders one clip whose segment k has one trajectory frame per entry of segments[k] (True = whole width).
    Returns the clip record."""
    spans, at = [], 0.0
    for seg in segments:
        spans.append({"start": round(at, 3), "end": round(at + len(seg) / FPS, 3)})
        at += len(seg) / FPS + GAP
    end = spans[-1]["end"]
    options = dict(options or {})
    if wish:
        options["layout_wish"] = WISH
    real_run = camera_mod.CameraStage.run
    real_render = render_mod.run_render
    written = {}

    def run(self, ctx):
        unit = ctx.prior["autoclip"]["units"]["0"]
        if mode == "music":                     # the shape the planner gives a music source: the plan says it too
            ctx.prior["autoclip"]["mode"] = "music"
            unit.pop("text_from_frames")
        unit.update(segments=[dict(s) for s in spans], duration=round(sum(len(s) for s in segments) / FPS, 3))
        out = real_run(self, ctx)
        keys = ["0"] + [f"0.{k}" for k in range(1, len(segments))]
        assert sorted(out["trajectories"]) == sorted(keys), out["trajectories"]
        for k, (key, seg) in enumerate(zip(keys, segments)):
            path = Path(out["trajectories"][key])
            traj = _with_frames(json.loads(path.read_text()), seg, CROPS[(crop + k) % len(CROPS)])
            path.write_text(json.dumps(traj))
            written[path] = traj["frames"]
        return out

    def render(ctx):
        result = real_render(ctx)
        for path, frames in written.items():
            assert json.loads(path.read_text())["frames"] == frames, "the render stage changed the trajectory"
        return result

    with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as mp:
        mp.setattr(camera_mod.CameraStage, "run", run)
        mp.setattr(render_mod, "run_render", render)
        _, record, _ = make_clip(tmp, SW, SH, talkers(SW, SH, end), options, dur=end, mode=mode)
    assert len(written) == len(segments)
    return record


def assert_share(record, segments):
    """The record says the share of whole width frames over all segments, counted here from the chosen mix."""
    total = sum(len(s) for s in segments)
    whole = sum(sum(s) for s in segments)
    got = record.get("whole_share")
    if whole == 0:
        assert "whole_share" not in record, f"no frame shows the whole width, yet whole_share={got}"
        return
    assert got is not None, f"whole_share is missing: {whole} of {total} frames show the whole width"
    assert got == round(got, 3), f"not rounded to 3 places: {got}"
    assert abs(got - whole / total) <= 0.0005 + 1e-9, f"whole_share={got}, true share {whole}/{total}={whole / total:.5f}"


MIXES = {
    "half-whole-first": [W(50), C(50)],
    "half-crop-first": [C(50), W(50)],
    "short-whole-long-crop": [W(25), C(100)],
    "short-crop-long-whole": [C(25), W(100)],
    "long-crop-short-whole": [C(120), W(30)],
    "whole-in-the-middle": [C(30), W(70), C(50)],
    "crop-in-the-middle": [W(30), C(70), W(50)],
    "four-segments": [W(11), C(47), W(83), C(29)],
    "just-above-half": [W(51), C(50)],
    "just-below-half": [C(50), W(49)],
    "mixed-inside-one-segment": [C(20) + W(37) + C(43)],
    "mixed-inside-each-segment": [W(10) + C(40), C(80) + W(5), W(21) + C(2) + W(8)],
    "all-whole-segments-and-one-mixed": [W(60), W(40), C(12) + W(13)],
    "one-frame-cropped": [W(100), W(99) + C(1)],
    "one-frame-whole": [C(100), C(99) + W(1)],
}


@pytest.mark.parametrize("name", MIXES)
def test_hs9_whole_share_of_a_mixed_clip(name):
    segments = MIXES[name]
    assert_share(share_of(segments), segments)


@pytest.mark.parametrize("crop", range(len(CROPS)), ids=["middle", "left-edge", "right-edge", "tall", "bands"])
def test_hs9_whole_share_counts_no_kind_of_crop_as_whole_width(crop):
    segments = [W(40), C(60)]
    assert_share(share_of(segments, crop=crop), segments)


@pytest.mark.parametrize("segments", [[W(100)], [W(40), W(90)], [W(15), W(60), W(33)]], ids=["one", "two", "three"])
def test_hs9_whole_share_is_one_when_every_frame_is_whole(segments):
    record = share_of(segments)
    assert record.get("whole_share") == 1.0, record.get("whole_share")


@pytest.mark.parametrize("segments", [[C(100)], [C(40), C(90)], [C(15), C(60), C(33)]], ids=["one", "two", "three"])
def test_hs9_whole_share_is_absent_when_no_frame_is_whole(segments):
    record = share_of(segments)
    assert "whole_share" not in record, record.get("whole_share")


def test_hs9_whole_share_of_a_mixed_clip_with_the_wish_in_the_options():
    """The value follows the frames, not the option that was asked for."""
    segments = [W(30), C(90)]
    assert_share(share_of(segments, wish=True), segments)


@pytest.mark.parametrize("segments", [[W(100)], [W(60), C(40)], [C(20), W(80), W(30)]], ids=["whole", "mixed", "three"])
def test_hs9_whole_share_is_absent_with_the_music_video_option(segments):
    record = share_of(segments, options={"music_video": True})
    assert "whole_share" not in record, record.get("whole_share")


@pytest.mark.parametrize("segments", [[W(100)], [W(60), C(40)], [C(20), W(80), W(30)], [C(75), W(25)], [C(40), C(60)]],
                         ids=["whole", "mixed", "three", "mostly-crop", "none"])
def test_hs9_whole_share_of_a_music_source_without_the_option_is_the_true_share(segments):
    """Only the option leaves the value out: it describes what the frames show, whatever the words came from."""
    assert_share(share_of(segments, mode="music"), segments)


_runs = st.lists(st.tuples(st.booleans(), st.integers(1, 90)), min_size=1, max_size=3)
_segment = _runs.map(lambda runs: [w for w, n in runs for _ in range(n)]).map(
    lambda seg: seg + seg[-1:] * max(0, 10 - len(seg)))       # no segment shorter than 0.4 s


@seed(SEED)
@_prop(60)
@given(segments=st.lists(_segment, min_size=1, max_size=5), crop=st.integers(0, len(CROPS) - 1), wish=st.booleans())
def test_hs9_whole_share_property_is_the_true_share_of_all_frames(segments, crop, wish):
    assert_share(share_of(segments, crop=crop, wish=wish), segments)
