"""HS9 E2 where the room is tight: with the wish, neither headline nor captions cover the picture where there is room.

Room for a caption (HS15 (d)): its own height fits between the lower edge of the whole picture and the lower end of the
strip, 0.78 of 1920. Room for the headline: its own height fits between the top of the safe area and the upper edge of
the picture. Sources here are 1080 high, so the width alone moves the picture's edges.
"""
from __future__ import annotations

import tempfile

import pytest
from hypothesis import example, given, seed, strategies as st

from test_hs9_layout_wish import (ONE_LINE, THREE_LINES, TWO_LINES, WISH, _prop, boxes_by_kind, make_clip,
                                  picture_rows, talkers)

SEED = 20261230
SH = 1080
OUT_W, OUT_H = 1080, 1920
STRIP_TOP, STRIP_END = 0.70 * OUT_H, 0.78 * OUT_H       # 1344 and 1497.6
SAFE_TOP = 0.13 * OUT_H                                 # 249.6
HOOKS = {"one-line": ONE_LINE, "two-lines": TWO_LINES, "three-lines": THREE_LINES}


def _boxes(sw, hook):
    """Headline boxes and caption boxes as the clip record lists them. Both faces end far above the caption strip."""
    with tempfile.TemporaryDirectory() as tmp:
        _, record, _ = make_clip(tmp, sw, SH, talkers(sw, SH, 4.0, fh=0.15, cy=0.25), {"layout_wish": WISH},
                                 hook=hook)
    assert record.get("whole_share") == 1.0, f"the wish is not in force at {sw}x{SH}: {record.get('whole_share')}"
    return boxes_by_kind(record)


def _height(boxes):
    """Height of a text: from the top of its first label to the foot of its last."""
    return max(b[3] for b in boxes) - min(b[1] for b in boxes)


@pytest.fixture(scope="module")
def usual():
    """The heights of the texts on a 16:9 source, where there is all the room in the world."""
    out = {}
    for name, hook in HOOKS.items():
        head, captions = _boxes(1920, hook)
        out[name] = (_height(head), max(b[3] - b[1] for b in captions))
    assert out["one-line"][0] < out["two-lines"][0] < out["three-lines"][0], f"not 1, 2 and 3 lines: {out}"
    return out


def _check_captions(sw, captions, usual_height):
    bottom = picture_rows(sw, SH)[1]
    for b in captions:
        x1, y1, x2, y2 = b
        assert y1 >= STRIP_TOP - 1 and y2 <= STRIP_END + 1, f"{sw}x{SH}: caption outside 1344 to 1497.6: {b}"
        own = min(y2 - y1, usual_height)        # a taller box than usual does not take the room away
        room = STRIP_END - bottom
        if own <= room:
            assert y1 >= bottom - 1, (f"{sw}x{SH}: caption covers the picture by {bottom - y1:.1f} px although there "
                                      f"is room ({own} into {room:.1f}): {b}")


def _check_headline(sw, head, usual_height):
    top = picture_rows(sw, SH)[0]
    y1, y2 = min(b[1] for b in head), max(b[3] for b in head)
    assert y1 >= SAFE_TOP - 1, f"{sw}x{SH}: headline above the safe area: {head}"
    own = min(y2 - y1, usual_height)
    if own <= top - SAFE_TOP:
        assert y2 <= top + 1, f"{sw}x{SH}: headline covers the picture (top {top:.1f}) although there is room: {head}"


def _width_with_room(room):
    """The source width at which the room under the picture, to the end of the strip, is `room` px."""
    return round((OUT_W * SH / 2) / (STRIP_END - room - OUT_H / 2))


# How much more room there is than the caption needs. Negative: too small.
MARGINS = [-40, -10, -3, -1, 0, 1, 2, 3, 5, 8, 12, 25, 60]


@pytest.mark.parametrize("name", HOOKS)
@pytest.mark.parametrize("margin", MARGINS)
def test_hs9_e2_captions_at_the_tight_end(usual, margin, name):
    height = usual[name][1]
    sw = _width_with_room(height + margin)
    got = STRIP_END - picture_rows(sw, SH)[1] - height
    assert abs(got - margin) <= 0.3, f"the source {sw}x{SH} leaves {got:.2f} px, not {margin}"
    head, captions = _boxes(sw, HOOKS[name])
    _check_captions(sw, captions, height)
    _check_headline(sw, head, usual[name][0])


@seed(SEED)
@_prop(24)
@given(margin=st.one_of(st.floats(-6.0, 12.0), st.floats(-60.0, 200.0)), name=st.sampled_from(list(HOOKS)))
@example(margin=0.5, name="one-line")
@example(margin=-0.5, name="three-lines")
def test_hs9_e2_property_captions_from_too_little_room_to_plenty(usual, margin, name):
    sw = _width_with_room(usual[name][1] + margin)
    head, captions = _boxes(sw, HOOKS[name])
    _check_captions(sw, captions, usual[name][1])
    _check_headline(sw, head, usual[name][0])


# The narrowest wide sources: the picture reaches up to 420, over the usual place of a three line headline (ends 446).
@pytest.mark.parametrize("sw", [1081, 1090, 1110, 1140, 1170])
@pytest.mark.parametrize("name", HOOKS)
def test_hs9_e2_headline_on_the_narrowest_wide_sources(usual, sw, name):
    head, captions = _boxes(sw, HOOKS[name])
    height = usual[name][0]
    assert _height(head) <= picture_rows(sw, SH)[0] - SAFE_TOP, "no room for the headline: the case is not what it says"
    _check_headline(sw, head, height)
    _check_captions(sw, captions, usual[name][1])
