"""HS9 E1, E2 and E3 for clips made of two and three segments of the source, with the wish on.

Every segment must show the whole picture at the same rows, the rows the clip reports must be the true ones (to the even
rounding, 2 px), and headline and captions keep clear of the picture where there is room, joins included. The true rows
follow from the source size alone (`picture_rows`). Record checks fake the encoder; pixel checks render for real.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import pytest
from hypothesis import example, given, seed, strategies as st

from publikclip_pipeline.camera import asd as asd_mod, stage as camera_mod
from publikclip_pipeline.render import ffmpeg_bin
from test_hs9_layout_wish import (MOUTH_OVER_THE_STRIP, NEAR, OUT_H, OUT_W, OVER_THE_LOWER_HALF, OVER_THE_TOP,
                                  THREE_LINES, WISH, _comparable, _detail, _marked_source, _prop, assert_safe_area,
                                  assert_whole_width, boxes_by_kind, fixed_faces, make_clip, picture_rows, talkers)

SEED = 20261230
FPS = 25
GAP = 0.6                                                   # seconds of source left out at a join
STRIP_END = 0.78 * OUT_H
SAFE_TOP = 0.13 * OUT_H


# --------------------------------------------------------------------------- a clip of several segments

def segmented(root, sw, sh, lengths, *, hook=THREE_LINES, faces=None, cuts=None, wish=True, **kw):
    """One clip made of source segments of these lengths (s). Returns (trajectories, record).

    `faces(k, dur)` gives the faces of segment k (two talkers when not given). `cuts[k]` are the source's cuts inside
    segment k, in s from its start; with `cuts` the source also has one in each part that is left out at a join."""
    spans, at = [], 0.0
    for n in lengths:
        spans.append({"start": round(at, 2), "end": round(at + n, 2)})
        at += n + GAP
    end = spans[-1]["end"]
    total = round(sum(lengths), 3)
    faces = faces or (lambda k, dur: talkers(sw, sh, dur, fh=0.15, cy=0.25))
    source_cuts = []
    if cuts is not None:
        source_cuts = [round(span["start"] + c, 3) for span, seg in zip(spans, cuts) for c in seg]
        source_cuts = sorted(source_cuts + [round(span["end"] + GAP / 2, 3) for span in spans[:-1]])
    real_run = camera_mod.CameraStage.run
    trajectories = []

    def run(self, ctx):
        ctx.prior["autoclip"]["units"]["0"].update(segments=[dict(s) for s in spans], duration=total)

        def analyse(_media, start, stop, *a, **k):
            k = min(range(len(spans)), key=lambda i: abs(spans[i]["start"] - start))
            tracks, boxes, n = faces(k, stop - start)()
            inside = [int(round((c - start) * FPS)) for c in source_cuts if start < c < stop]
            return asd_mod.AsdAnalysis(tracks=tracks, frame_count=n, fps=FPS, scene_cuts=inside, faces=boxes)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(asd_mod, "analyze_clip", analyse)
            out = real_run(self, ctx)
        keys = ["0"] + [f"0.{k}" for k in range(1, len(spans))]
        assert sorted(out["trajectories"]) == sorted(keys), out["trajectories"]
        trajectories.extend(json.loads(Path(out["trajectories"][k]).read_text()) for k in keys)
        return out

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(camera_mod.CameraStage, "run", run)
        _, record, _ = make_clip(root, sw, sh, talkers(sw, sh, end), {"layout_wish": WISH} if wish else {}, dur=end,
                                 hook=hook, cuts=source_cuts, **kw)
    assert len(trajectories) == len(lengths)
    return trajectories, record


def _recorded(sw, sh, lengths, hook=THREE_LINES, **kw):
    with tempfile.TemporaryDirectory() as tmp:
        return segmented(tmp, sw, sh, lengths, hook=hook, **kw)


@pytest.fixture(scope="module")
def caption_height():
    """How high a caption is where there is all the room in the world."""
    _, record = _recorded(1920, 1080, [2.0])
    return max(b[3] - b[1] for b in boxes_by_kind(record)[1])


def check_rows(trajectories, sw, sh, lengths):
    """Every segment: whole width, centred, and the rows it reports are the true ones."""
    top, bottom = picture_rows(sw, sh)
    for k, (traj, length) in enumerate(zip(trajectories, lengths)):
        assert abs(len(traj["frames"]) - length * FPS) <= 1, f"segment {k}: {len(traj['frames'])} frames for {length} s"
        assert_whole_width(traj, sw, sh)
        rows = traj["meta"].get("whole_picture")
        assert rows, f"segment {k} of {sw}x{sh} reports no rows for the picture"
        assert abs(rows[0] - top) <= 2 and abs(rows[1] - bottom) <= 2, (
            f"segment {k} of {sw}x{sh} reports rows {rows}, the picture is at {top:.1f} to {bottom:.1f}")


def check_texts(record, sw, sh, caption_h):
    head, captions = boxes_by_kind(record)
    assert_safe_area(head + captions)
    top, bottom = picture_rows(sw, sh)
    high = max(b[3] for b in head) - min(b[1] for b in head)
    if high <= top - SAFE_TOP:
        assert max(b[3] for b in head) <= top + 1, f"{sw}x{sh}: headline over the picture (top {top:.1f}): {head}"
    for b in captions:
        if min(b[3] - b[1], caption_h) <= STRIP_END - bottom:
            assert b[1] >= bottom - 1, f"{sw}x{sh}: caption over the picture (bottom {bottom:.1f}): {b}"


# 16:9, 1.5, 4:3, three widths with 0 to 2 px to spare under the picture, just wider than high (no room), 21:9
WIDTHS = [1920, 1620, 1440, 1348, 1345, 1342, 1134, 2520]


@pytest.mark.parametrize("lengths", [[2.0, 1.4], [1.2, 2.0, 1.0]], ids=["two", "three"])
@pytest.mark.parametrize("sw", WIDTHS)
def test_hs9_every_segment_reports_the_true_rows_and_texts_keep_clear(caption_height, sw, lengths):
    trajectories, record = _recorded(sw, 1080, lengths)
    assert record.get("whole_share") == 1.0, record.get("whole_share")
    check_rows(trajectories, sw, 1080, lengths)
    check_texts(record, sw, 1080, caption_height)


@seed(SEED)
@_prop(25)
@given(lengths=st.lists(st.integers(20, 60).map(lambda n: n / FPS), min_size=2, max_size=3),
       sw=st.one_of(st.integers(1338, 1360), st.integers(1100, 2600)), words=st.integers(1, 14))
@example(lengths=[0.8, 0.8, 0.8], sw=1343, words=14)
def test_hs9_property_segments_show_the_whole_picture_and_texts_keep_clear(caption_height, lengths, sw, words):
    trajectories, record = _recorded(sw, 1080, lengths, hook=" ".join(THREE_LINES.split()[:words]))
    assert record.get("whole_share") == 1.0, record.get("whole_share")
    check_rows(trajectories, sw, 1080, lengths)
    check_texts(record, sw, 1080, caption_height)


# --------------------------------------------------------------------------- E3: no clear place in one segment

# NEAR (1134x1080): the whole picture leaves no room for a caption below it, so the caption strip over the picture is the
# only place. A mouth and chin that fill the strip take it away; a head over the top and one over the lower half take
# every place of a three line headline away. FREE leaves both alone.
FREE = [[467, 150, 667, 400]]
BLOCKS = {"captions": [MOUTH_OVER_THE_STRIP], "headline": [OVER_THE_TOP, OVER_THE_LOWER_HALF]}


def _near_faces(blocked, what):
    sw, sh = NEAR
    return lambda k, dur: fixed_faces(sw, sh, dur, BLOCKS[what] if k == blocked else FREE)


def check_as_without_the_wish(lengths, blocked, what, cuts=None):
    kw = {"faces": _near_faces(blocked, what), "cuts": cuts}
    plain = _recorded(*NEAR, lengths, wish=False, **kw)
    wished = _recorded(*NEAR, lengths, **kw)
    where = f"no clear place for the {what} in segment {blocked} of {len(lengths)}"
    for k, (a, b) in enumerate(zip(plain[0], wished[0])):
        assert a == b, f"{where}: the trajectory of segment {k} differs from the one without the wish"
    assert plain[1].get("layout") == wished[1].get("layout"), f"{where}: another layout with the wish"
    assert _comparable(plain[1]) == _comparable(wished[1]), f"{where}: the record differs from the one without the wish"


def check_wish_holds(trajectories, record, sw, sh):
    for traj in trajectories:
        assert_whole_width(traj, sw, sh, range(len(traj["frames"])))        # the cuts have their own check
    assert record.get("whole_share") == 1.0, f"there is room, but whole_share={record.get('whole_share')}"


# Captions blocked in every position; the headline (slower to place) once in each position of three.
@pytest.mark.parametrize("lengths,blocked,what", [
    ([1.6, 1.4], 0, "captions"), ([1.6, 1.4], 1, "captions"), ([1.4, 1.6, 1.2], 1, "captions"),
    ([1.4, 1.6, 1.2], 0, "headline"), ([1.4, 1.6, 1.2], 1, "headline"), ([1.4, 1.6, 1.2], 2, "headline")],
    ids=["captions-first-of-two", "captions-last-of-two", "captions-middle-of-three", "headline-first-of-three",
         "headline-middle-of-three", "headline-last-of-three"])
def test_hs9_e3_no_clear_place_in_one_segment_gives_the_clip_without_the_wish(lengths, blocked, what):
    check_as_without_the_wish(lengths, blocked, what)


@pytest.mark.parametrize("lengths", [[1.6, 1.4], [1.4, 1.6, 1.2]], ids=["two", "three"])
@pytest.mark.parametrize("boxes", [FREE, [OVER_THE_LOWER_HALF]], ids=["free", "only-the-top-free"])
def test_hs9_e3_control_with_room_in_every_segment_the_wish_holds(lengths, boxes):
    sw, sh = NEAR
    trajectories, record = _recorded(sw, sh, lengths, faces=lambda k, dur: fixed_faces(sw, sh, dur, boxes))
    check_wish_holds(trajectories, record, sw, sh)


# --------------------------------------------------------------------------- E1: the cuts of each segment

def check_cuts(trajectories, cuts):
    """The cuts of segment k are the source's cuts inside segment k: none missing, none extra."""
    for k, (traj, inside) in enumerate(zip(trajectories, cuts)):
        want = [c * FPS for c in inside]
        got = sorted(traj["cuts"])
        assert len(got) == len(want) and all(abs(g - w) <= 1 for g, w in zip(got, want)), (
            f"segment {k}: cuts at frames {got}, the source cuts this segment at {want}")


@pytest.mark.parametrize("sw", [1920, 1134])
@pytest.mark.parametrize("cuts", [[[], [0.8, 2.0]], [[0.8, 2.0], []], [[1.4], [], [0.6, 2.2]], [[], [1.0, 1.8], [2.4]]],
                         ids=["none-two", "two-none", "one-none-two", "none-two-one"])
def test_hs9_e1_each_segment_has_exactly_its_own_source_cuts(sw, cuts):
    lengths = [3.0, 3.2, 3.4][:len(cuts)]
    faces = None if sw == 1920 else _near_faces(None, "captions")
    trajectories, record = _recorded(sw, 1080, lengths, faces=faces, cuts=cuts)
    check_wish_holds(trajectories, record, sw, 1080)
    check_cuts(trajectories, cuts)


# Cuts of one segment, on a grid: 0.4 s or more from its ends and 0.8 s or more from each other.
_cuts = st.sampled_from([[], [0.4], [1.2], [2.0], [0.4, 1.2], [0.6, 2.0], [1.0, 1.8]])


@seed(SEED)
@_prop(6)
@given(segments=st.lists(st.tuples(st.sampled_from([2.4, 2.8, 3.2]), _cuts), min_size=2, max_size=3),
       blocked=st.one_of(st.none(), st.integers(0, 2)), what=st.sampled_from(list(BLOCKS)), talk=st.booleans())
@example(segments=[(2.4, []), (3.2, [0.6, 2.0])], blocked=None, what="captions", talk=True)
@example(segments=[(2.4, [1.2]), (2.4, []), (2.8, [1.0, 1.8])], blocked=1, what="headline", talk=False)
def test_hs9_property_segments_keep_their_cuts_and_give_up_the_wish_only_without_room(segments, blocked, what, talk):
    lengths, cuts = [n for n, _ in segments], [c for _, c in segments]
    if blocked is not None:
        check_as_without_the_wish(lengths, blocked % len(lengths), what, cuts)
        return
    sw, faces = (1920, None) if talk else (NEAR[0], _near_faces(None, what))
    trajectories, record = _recorded(sw, 1080, lengths, faces=faces, cuts=cuts)
    check_wish_holds(trajectories, record, sw, 1080)
    check_cuts(trajectories, cuts)


# --------------------------------------------------------------------------- on rendered pixels

def _stream(video):
    """Every frame of a rendered clip."""
    size = OUT_W * OUT_H * 3
    with subprocess.Popen([ffmpeg_bin.ffmpeg(), "-v", "error", "-i", str(video), "-vf", f"fps={FPS}", "-f", "rawvideo",
                           "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE) as proc:
        while len(raw := proc.stdout.read(size)) == size:
            yield np.frombuffer(raw, np.uint8).reshape(OUT_H, OUT_W, 3)


def _text_pixels(area):
    """Pixels as white as a label or a caption. The marked source has nothing above 200 in all three colours."""
    return int((area.min(axis=2) > 248).sum())


def _picture_rows_seen(f, sw):
    """The rows in which the red left edge of the source stands sharp at the left of the screen."""
    left = f[:, 4:int(48 * OUT_W / sw) - 6].astype(int).mean(axis=1)
    rows = np.flatnonzero((left[:, 0] > 180) & (left[:, 1] < 90) & (left[:, 2] < 90))
    assert len(rows), "the left edge of the source is nowhere to be seen"
    assert rows[-1] - rows[0] + 1 - len(rows) <= 0, "the picture is broken into pieces"
    return int(rows[0]), int(rows[-1]) + 1


@pytest.mark.parametrize("sw,lengths", [(1280, [1.2, 1.0]), (896, [1.0, 1.2, 0.8]), (960, [0.8, 1.0, 1.0]),
                                        (1680, [1.0, 1.2])],
                         ids=["16:9-two", "just-enough-room-three", "4:3-three", "21:9-two"])
def test_hs9_rendered_segments_keep_the_picture_whole_still_and_free_of_text(tmp_path, sw, lengths):
    sh = 720
    span = sum(lengths) + GAP * (len(lengths) - 1)
    src = _marked_source(tmp_path / "src.mp4", w=sw, h=sh, dur=round(span + 0.5, 2), cut_at=lengths[0] + GAP / 2)
    _, record = segmented(tmp_path / "job", sw, sh, lengths, media=src, stub_looks=False, fake_render=False)
    top, bottom = picture_rows(sw, sh)
    joins = [round(sum(lengths[:k]) * FPS) for k in range(1, len(lengths))]
    captioned = set()
    count = 0
    for n, f in enumerate(_stream(record["path"])):
        count += 1
        at = f"{sw}x{sh}, frame {n} (joins at {joins})"
        seen = _picture_rows_seen(f, sw)
        assert abs(seen[0] - top) <= 2 and abs(seen[1] - bottom) <= 2, f"{at}: picture at {seen}, not {top}, {bottom}"
        right = f[seen[0] + 8:seen[1] - 8, OUT_W - int(48 * OUT_W / sw) + 6:OUT_W - 4].mean(axis=(0, 1))
        assert right[1] > 180 and right[0] < 90, f"{at}: the right edge of the source is not visible: {right}"
        inside = f[int(np.ceil(top)) + 2:int(bottom) - 2, 70:OUT_W - 70]
        assert _text_pixels(inside) < 40, f"{at}: text over the picture ({_text_pixels(inside)} white pixels)"
        assert _text_pixels(f[:int(top) - 2]) > 500, f"{at}: no headline above the picture"
        if _text_pixels(f[int(bottom) + 2:]) > 300:
            captioned.update(j for j in joins if 0 <= n - j < 12)
        if n % 5 == 0 or any(0 <= n - j < 3 for j in joins):
            picture = _detail(f[int(top) + 8:int(bottom) - 8, 100:980].astype(float))
            assert _detail(f[20:240].astype(float)) < 0.5 * picture, f"{at}: no blur above the picture"
            assert _detail(f[1600:1900].astype(float)) < 0.5 * picture, f"{at}: no blur below the picture"
    assert abs(count - sum(lengths) * FPS) <= 3, f"{count} frames for {sum(lengths)} s"
    assert captioned == set(joins), f"no caption below the picture right after the joins {set(joins) - captioned}"
