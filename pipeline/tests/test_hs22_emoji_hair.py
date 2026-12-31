"""HS22: readable headline emoji on white labels, and headroom above hair (docs/INVARIANTS.md).

Derived directly from HS22 (a), HS22 (b), HS8, HS9, and HS15 in docs/INVARIANTS.md.
No network, no AI call, no real video; only synthetic RGBA emoji images, faces, and trajectories.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st
from PIL import Image

from publikclip_pipeline.autoclip_profile import (
    accents,
    cards,
    headline,
    hook_place,
    places,
    render as render_mod,
    screen_plan,
)
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.camera import layouts
from publikclip_pipeline.config import Settings
from publikclip_pipeline.jobs.queue import StageContext

SEED = 20261228
TITLE_LO, TITLE_HI = places.TITLE   # (346, 384) = 0.18..0.20 of 1920
USUAL_Y = cards.HOOK_CENTER_Y       # 365 = 0.19 of 1920


def _prop(n: int = 35):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


# ---------------------------------------------------------------------------
# Independent WCAG 2.1 contrast calculator (never calling headline.py helpers)
# ---------------------------------------------------------------------------

def _indep_wcag_on_white(img: Image.Image) -> tuple[float, float]:
    """Return (mean_contrast, share_ge_3) over opaque pixels (alpha >= 0.25) composited on #FFFFFF."""
    arr = np.asarray(img.convert("RGBA"), dtype=np.float64) / 255.0
    a = arr[:, :, 3]
    mask = a >= 0.25
    if not mask.any():
        return 1.0, 0.0
    rgb = arr[:, :, :3] * a[:, :, None] + (1.0 - a[:, :, None])
    lin = np.where(rgb <= 0.03928, rgb / 12.92, ((rgb + 0.055) / 1.055) ** 2.4)
    lum = 0.2126 * lin[:, :, 0] + 0.7152 * lin[:, :, 1] + 0.0722 * lin[:, :, 2]
    contrast = 1.05 / (lum + 0.05)
    return float(contrast[mask].mean()), float((contrast[mask] >= 3.0).mean())


def _make_circle_emoji(
    rgb_main: tuple[int, int, int],
    *,
    rgb_accent: tuple[int, int, int] | None = None,
    accent_frac: float = 0.0,
    size: int = 96,
) -> Image.Image:
    """Synthetic RGBA emoji: centered filled circle on a transparent canvas so a dark rim has room."""
    arr = np.zeros((size, size, 4), dtype=np.uint8)
    yy, xx = np.ogrid[:size, :size]
    cx = cy = (size - 1) / 2.0
    r = size * 0.36
    inside = (xx - cx) ** 2 + (yy - cy) ** 2 <= r * r
    coords = np.argwhere(inside)
    n_pix = len(coords)
    n_acc = int(round(n_pix * accent_frac)) if rgb_accent is not None else 0
    for idx, (y, x) in enumerate(coords):
        col = rgb_accent if idx < n_acc else rgb_main
        arr[y, x] = (col[0], col[1], col[2], 255)
    return Image.fromarray(arr, mode="RGBA")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Independent HS22 (b) headroom calculator (never calling hook_place helpers)
# ---------------------------------------------------------------------------

def _indep_box_area(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    return max(0.0, min(a[2], b[2]) - max(a[0], b[0])) * max(0.0, min(a[3], b[3]) - max(a[1], b[1]))


def _indep_headroom_box(face: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """Rule: at least 24 px or 24 % of face height above the top of the face box."""
    x1, y1, x2, y2 = face
    pad = max(24.0, 0.24 * (y2 - y1))
    return (x1, max(0.0, y1 - pad), x2, y2)


def _indep_headline_boxes(hook: dict, center_y: int) -> list[tuple[float, float, float, float]]:
    return [tuple(float(v) for v in b) for b in cards.layout_of({**hook, "center_y": center_y})["labels"]]


def _indep_headroom_overlap(hook: dict, center_y: int, faces: list[list[tuple[float, float, float, float]]]) -> float:
    boxes = _indep_headline_boxes(hook, center_y)
    total = 0.0
    for frame in faces:
        for f in frame:
            hr = _indep_headroom_box(f)
            for b in boxes:
                total += _indep_box_area(b, hr)
    return total


# ---------------------------------------------------------------------------
# 1. HS22 (a): Emoji contrast boundaries, byte-for-byte preservation, broken files
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "label, rgb_main, rgb_accent, accent_frac, expect_styled",
    [
        # Both limits comfortably met: mean ~8.08 >= 2.25, share 1.00 >= 0.20 -> untouched
        ("strong_dark", (80, 80, 80), None, 0.0, False),
        # Just above both limits: 21 % dark (c=5.10) + 79 % light (c=1.67) -> mean ~2.39 >= 2.25, share 0.21 >= 0.20
        ("just_above_both", (200, 200, 200), (110, 110, 110), 0.21, False),
        # Fails ONLY mean_contrast (< 2.25) while strong_share >= 0.20:
        # 25 % (145,145,145) [c=3.16] + 75 % (200,200,200) [c=1.67] -> mean ~2.04 < 2.25, share 0.25 >= 0.20
        ("fails_mean_only", (200, 200, 200), (145, 145, 145), 0.25, True),
        # Fails ONLY strong_share (< 0.20) while mean_contrast >= 2.25:
        # 18 % (40,40,40) [c=14.5] + 82 % (180,180,180) [c=2.07] -> mean ~4.31 >= 2.25, share 0.18 < 0.20
        ("fails_share_only_mixed", (180, 180, 180), (40, 40, 40), 0.18, True),
        # Fails ONLY strong_share (< 0.20) uniform mid-gray: (155,155,155) -> mean ~2.78 >= 2.25, share 0.0 < 0.20
        ("fails_share_only_uniform", (155, 155, 155), None, 0.0, True),
        # Fails BOTH limits: pale cream / white-heart style -> mean ~1.13 < 2.25, share 0.0 < 0.20
        ("pale_fails_both", (245, 240, 215), None, 0.0, True),
        # Pure white silhouette on transparent background -> mean 1.0, share 0.0
        ("pure_white", (255, 255, 255), None, 0.0, True),
    ],
)
def test_hs22a_emoji_contrast_boundaries(
    label: str,
    rgb_main: tuple[int, int, int],
    rgb_accent: tuple[int, int, int] | None,
    accent_frac: float,
    expect_styled: bool,
):
    """Rule: mean WCAG < 2.25 OR share(>=3.0) < 0.20 triggers styling; both met -> untouched."""
    img = _make_circle_emoji(rgb_main, rgb_accent=rgb_accent, accent_frac=accent_frac, size=96)
    before_mean, before_share = _indep_wcag_on_white(img)
    # Double-check our test fixture actually lands on the intended side of the rule limits!
    assert (before_mean < 2.25 or before_share < 0.20) is expect_styled, (
        f"Fixture {label} has mean={before_mean:.3f}, share={before_share:.3f}"
    )

    out_img, changed = headline.style_emoji_for_white(img, size=84)
    assert changed is expect_styled, (
        f"{label}: mean={before_mean:.3f}, share={before_share:.3f}, expected changed={expect_styled}, got {changed}"
    )
    if not expect_styled:
        # Pixel-for-pixel identical when untouched.
        assert np.array_equal(np.asarray(out_img.convert("RGBA")), np.asarray(img.convert("RGBA")))
    else:
        after_mean, after_share = _indep_wcag_on_white(out_img)
        assert out_img.size == (84, 84)
        meets_both = after_mean >= 2.25 and after_share >= 0.20
        strictly_higher = after_mean > before_mean + 1e-3 or after_share > before_share + 1e-3
        assert meets_both or strictly_higher, (
            f"{label}: contrast did not improve: before=({before_mean:.3f}, {before_share:.3f}) "
            f"after=({after_mean:.3f}, {after_share:.3f})"
        )


def test_hs22a_strong_emoji_stays_byte_for_byte(tmp_path: Path):
    """Rule: an emoji that already meets both limits is left byte for byte as it is."""
    src = tmp_path / "strong.webp"
    dest = tmp_path / "strong_styled.png"
    _make_circle_emoji((60, 20, 120), size=96).save(src, format="WEBP", lossless=True)
    before_bytes = src.read_bytes()
    before_hash = _sha256(src)

    result = headline.ensure_emoji_contrast(src, 84, dest)
    assert result == src, f"Strong emoji must return original path {src}, got {result}"
    assert not dest.exists(), "Strong emoji must not write a styled copy"
    assert src.read_bytes() == before_bytes
    assert _sha256(src) == before_hash


def test_hs22a_pale_emoji_writes_improved_styled_copy_and_preserves_source(tmp_path: Path):
    """Weak emoji writes a styled PNG at dest with improved contrast, leaving original file untouched."""
    src = tmp_path / "pale.webp"
    dest = tmp_path / "pale_styled.png"
    pale = _make_circle_emoji((248, 244, 210), size=96)
    pale.save(src, format="WEBP", lossless=True)
    src_hash = _sha256(src)

    result = headline.ensure_emoji_contrast(src, 84, dest)
    assert result == dest and dest.is_file()
    assert _sha256(src) == src_hash  # original cutout never mutated
    with Image.open(dest) as styled:
        mean_c, strong_s = _indep_wcag_on_white(styled)
    assert mean_c >= 2.25 and strong_s >= 0.20, f"Styled pale emoji still weak: mean={mean_c:.3f}, share={strong_s:.3f}"


@pytest.mark.parametrize(
    "case",
    ["missing", "empty", "corrupt_bytes", "bad_dest_dir"],
)
def test_hs22a_broken_picture_file_never_raises_or_costs_clip(tmp_path: Path, case: str):
    """Rule: a broken picture file never costs the clip."""
    dest = tmp_path / "out.png"
    if case == "missing":
        src = tmp_path / "does_not_exist.webp"
    elif case == "empty":
        src = tmp_path / "empty.webp"
        src.write_bytes(b"")
    elif case == "corrupt_bytes":
        src = tmp_path / "corrupt.webp"
        src.write_bytes(b"RIFF\x00\x00\x00\x00NOT_A_VALID_WEBP_IMAGE_DATA!!!")
    else:
        src = tmp_path / "pale.webp"
        _make_circle_emoji((245, 245, 230), size=96).save(src, format="WEBP", lossless=True)
        dest = tmp_path / "no_such_subdir" / "nested" / "out.png"

    result = headline.ensure_emoji_contrast(src, 84, dest)
    assert result == src, f"Broken case {case} must fall back to original path without raising, got {result}"


def test_hs22a_determinism():
    """HS8: styling the same emoji twice produces identical pixels."""
    img = _make_circle_emoji((240, 235, 195), size=96)
    a, ca = headline.style_emoji_for_white(img, 84)
    b, cb = headline.style_emoji_for_white(img, 84)
    assert ca is True and cb is True
    assert np.array_equal(np.asarray(a), np.asarray(b))


@seed(SEED)
@_prop(30)
@given(
    r=st.integers(min_value=0, max_value=255),
    g=st.integers(min_value=0, max_value=255),
    b=st.integers(min_value=0, max_value=255),
)
def test_hs22a_property_contrast_invariant(r: int, g: int, b: int):
    """For any uniform RGBA circle emoji:
    - If WCAG mean >= 2.25 and strong_share >= 0.20, left untouched pixel for pixel.
    - Otherwise styled, and contrast is strictly higher or meets both limits.
    """
    img = _make_circle_emoji((r, g, b), size=64)
    m0, s0 = _indep_wcag_on_white(img)
    out, changed = headline.style_emoji_for_white(img, 64)
    if m0 >= 2.25 and s0 >= 0.20:
        assert changed is False
        assert np.array_equal(np.asarray(out), np.asarray(img))
    else:
        assert changed is True
        m1, s1 = _indep_wcag_on_white(out)
        assert (m1 >= 2.25 and s1 >= 0.20) or (m1 > m0 + 1e-3 or s1 > s0 + 1e-3), (
            f"rgb={(r, g, b)} before=({m0:.3f},{s0:.3f}) after=({m1:.3f},{s1:.3f})"
        )


# ---------------------------------------------------------------------------
# 2. HS22 (b): Headroom above hair inside places.TITLE
# ---------------------------------------------------------------------------

def _sample_hook(text: str = "Big Surprise Inside") -> dict:
    return {"text": text, "archetype": "curiosity_gap", "start": 0.0, "end": 2.4, "emoji": []}


def test_hs22b_no_face_near_band_stays_at_usual_019():
    """Rule: when no face comes near the band, the usual height (0.19 -> 365) stays."""
    hook = _sample_hook()
    # Face sits far below at y=[800, 1000] (headroom top = 800 - 48 = 752 >> headline bottom ~410).
    faces = [[(340.0, 800.0, 740.0, 1000.0)]] * 5
    placed = hook_place.clear_place(hook, faces, (), lambda _b: True)
    assert placed is not None
    assert placed.center_y == USUAL_Y and placed.why == "usual"


def test_hs22b_moves_within_title_band_to_clear_hair_headroom():
    """Face box itself is clear of headline at 365, but hair headroom overlaps at 365 while a higher y
    inside [346, 384] clears headroom completely."""
    hook = _sample_hook()
    box_365 = _indep_headline_boxes(hook, USUAL_Y)[0]
    box_346 = _indep_headline_boxes(hook, TITLE_LO)[0]
    # Place face top y1 so that:
    # - y1 > box_365[3] (no face overlap at 365!)
    # - headroom top (y1 - 0.24*face_h) lies strictly between box_346[3] and box_365[3]!
    face_h = 250.0  # pad = 0.24 * 250 = 60 px (> 24 px)
    headroom_top = (box_346[3] + box_365[3]) / 2.0
    y1 = headroom_top + 60.0
    faces = [[(300.0, y1, 780.0, y1 + face_h)]] * 5

    # Confirm fixture preconditions: 365 has zero face overlap, nonzero headroom overlap; 346 has zero headroom overlap.
    assert y1 > box_365[3]
    assert _indep_headroom_overlap(hook, USUAL_Y, faces) > 0.0
    assert _indep_headroom_overlap(hook, TITLE_LO, faces) == 0.0

    placed = hook_place.clear_place(hook, faces, (), lambda _b: True)
    assert placed is not None
    assert TITLE_LO <= placed.center_y <= TITLE_HI
    assert _indep_headroom_overlap(hook, placed.center_y, faces) == 0.0, (
        f"Expected zero headroom overlap inside [{TITLE_LO}, {TITLE_HI}], got center_y={placed.center_y}"
    )
    assert placed.center_y < USUAL_Y


def test_hs22b_headroom_floor_24px_for_small_face_and_24pct_for_tall_face():
    """Rule: headroom is max(24 px, 24 % of face height)."""
    hook = _sample_hook()
    box_365 = _indep_headline_boxes(hook, USUAL_Y)[0]
    box_346 = _indep_headline_boxes(hook, TITLE_LO)[0]

    # Case A: Small face (h=60 -> 24 % = 14.4 px, so the 24 px floor MUST apply!).
    # Put y1 = box_365[3] + 19.0: gap at 365 is 19 px (> 14.4 px, < 24 px!).
    # Moving up to 346 increases gap to 19 + 19 = 38 px >= 24 px!
    y1_small = box_365[3] + 19.0
    faces_small = [[(350.0, y1_small, 650.0, y1_small + 60.0)]] * 4
    p_small = hook_place.clear_place(hook, faces_small, (), lambda _b: True)
    assert p_small is not None and TITLE_LO <= p_small.center_y <= TITLE_HI
    assert _indep_headroom_overlap(hook, p_small.center_y, faces_small) == 0.0, (
        f"24 px floor violated for small face (h=60): chose y={p_small.center_y}, "
        f"headroom overlap={_indep_headroom_overlap(hook, p_small.center_y, faces_small)}"
    )

    # Case B: Tall face (h=300 -> 24 % = 72 px > 24 px, so 24 % MUST apply!).
    # Put y1 = box_365[3] + 62.0: gap at 365 is 62 px (> 24 px, < 72 px!).
    # Moving up to 346 increases gap to 62 + 19 = 81 px >= 72 px!
    y1_tall = box_365[3] + 62.0
    faces_tall = [[(300.0, y1_tall, 780.0, y1_tall + 300.0)]] * 4
    p_tall = hook_place.clear_place(hook, faces_tall, (), lambda _b: True)
    assert p_tall is not None and TITLE_LO <= p_tall.center_y <= TITLE_HI
    assert _indep_headroom_overlap(hook, p_tall.center_y, faces_tall) == 0.0, (
        f"24 % headroom rule violated for tall face (h=300): chose y={p_tall.center_y}"
    )
    assert p_tall.center_y < USUAL_Y


def test_hs22b_unavoidable_headroom_overlap_stays_in_band_and_minimizes_overlap():
    """Rule: when no height in [346, 384] clears headroom completely, stays inside [346, 384] and picks the
    height with smallest headroom overlap (including when place_hook has lower=True!)."""
    hook = _sample_hook()
    box_365 = _indep_headline_boxes(hook, USUAL_Y)[0]
    # Face sits just below headline bottom at 365, with huge height (300 px -> 72 px headroom):
    # At y=346..384, face box itself is clear of headline at 346..365, while headroom reaches up above box_346[3].
    y1 = box_365[3] + 10.0
    faces = [[(300.0, y1, 780.0, y1 + 300.0)]] * 5
    assert _indep_headroom_overlap(hook, TITLE_LO, faces) > 0.0

    # Check clear_place (lower=False)
    p_clear = hook_place.clear_place(hook, faces, (), lambda _b: True)
    assert p_clear is not None
    assert TITLE_LO <= p_clear.center_y <= TITLE_HI
    assert p_clear.center_y == TITLE_LO, f"Expected minimum headroom overlap at {TITLE_LO}, got {p_clear.center_y}"

    # Check place_on_top
    p_top = hook_place.place_on_top(hook, faces, 1344.0)
    assert TITLE_LO <= p_top.center_y <= TITLE_HI
    assert p_top.center_y == TITLE_LO

    # Check place_hook (default lower=True, used for non-speech / info_card clips):
    # HS15 (c) + HS22 (b): since there IS a place in [346, 384] clear of faces, it MUST stay inside [346, 384]
    # with smallest headroom overlap, NOT jump down to the lower half (>= 960)!
    p_hook = hook_place.place_hook(hook, faces, 1344.0, lower=True)
    assert TITLE_LO <= p_hook.center_y <= TITLE_HI, (
        f"HS15 (c) + HS22 (b): top band [346, 384] has face-clear heights, so headline must stay in top band "
        f"and minimize headroom overlap, NOT jump to lower half y={p_hook.center_y}"
    )
    assert p_hook.center_y == TITLE_LO


def test_hs22b_face_horizontally_beside_headline_keeps_usual_height():
    """A face whose horizontal span does not intersect the headline box does not push the headline."""
    hook = _sample_hook("Short Title")
    box_365 = _indep_headline_boxes(hook, USUAL_Y)[0]
    # Put a face far to the left of box_365[0] (if narrow enough) so headroom does not horizontally overlap.
    if box_365[0] > 120:
        faces = [[(10.0, box_365[3] + 5.0, box_365[0] - 20.0, box_365[3] + 205.0)]] * 4
        placed = hook_place.clear_place(hook, faces, (), lambda _b: True)
        assert placed is not None and placed.center_y == USUAL_Y


def test_hs22b_determinism():
    """HS8: placing the same headline twice gives the exact same Placed result."""
    hook = _sample_hook()
    box_365 = _indep_headline_boxes(hook, USUAL_Y)[0]
    faces = [[(300.0, box_365[3] + 50.0, 780.0, box_365[3] + 300.0)]] * 5
    a = hook_place.clear_place(hook, faces, (), lambda _b: True)
    b = hook_place.clear_place(hook, faces, (), lambda _b: True)
    assert a == b


@seed(SEED)
@_prop(35)
@given(
    face_y1=st.integers(min_value=390, max_value=700),
    face_h=st.integers(min_value=50, max_value=360),
    face_x1=st.integers(min_value=50, max_value=600),
    face_w=st.integers(min_value=120, max_value=400),
)
def test_hs22b_property_headroom_in_title_band(face_y1: int, face_h: int, face_x1: int, face_w: int):
    """Property check over random faces below the headline:
    - Placed center_y stays inside [346, 384] whenever a face-clear top height exists.
    - If 365 has zero headroom overlap, stays at 365.
    - Never chooses a height with strictly worse headroom overlap than 346 (or any sampled clear top height).
    """
    hook = _sample_hook()
    face = (float(face_x1), float(face_y1), float(min(1070, face_x1 + face_w)), float(face_y1 + face_h))
    faces = [[face]] * 3
    placed = hook_place.clear_place(hook, faces, (), lambda _b: True)
    if placed is None:
        return
    assert TITLE_LO <= placed.center_y <= TITLE_HI
    chosen_hr = _indep_headroom_overlap(hook, placed.center_y, faces)
    if _indep_headroom_overlap(hook, USUAL_Y, faces) == 0.0:
        assert placed.center_y == USUAL_Y
    # Check against all 4px-grid top heights that clear the face (brows to chin).
    best_hr = chosen_hr
    for y in range(TITLE_LO, TITLE_HI + 1, 4):
        boxes = _indep_headline_boxes(hook, y)
        brows = (face[0], face[1] + 0.28 * face_h, face[2], face[3])
        if all(_indep_box_area(b, brows) == 0.0 for b in boxes):
            best_hr = min(best_hr, _indep_headroom_overlap(hook, y, faces))
    assert chosen_hr <= best_hr + 1e-3, (
        f"Chose y={placed.center_y} (hr={chosen_hr:.1f}) while better clear top height had hr={best_hr:.1f}"
    )


# ---------------------------------------------------------------------------
# 3. Highest-level wiring tests: screen_plan.arrange AND render.run_render
# ---------------------------------------------------------------------------

def test_hs22b_screen_plan_arrange_wires_headroom():
    """Highest practical layout test: screen_plan.arrange places screen.hook['center_y'] with hair headroom."""
    hook = _sample_hook()
    box_365 = _indep_headline_boxes(hook, USUAL_Y)[0]
    box_346 = _indep_headline_boxes(hook, TITLE_LO)[0]
    # Convert target screen face box (1080x1920) back to source coords for a 1080x1920 full-frame trajectory.
    face_h = 250.0
    headroom_top = (box_346[3] + box_365[3]) / 2.0
    y1 = headroom_top + 60.0
    n = 75
    faces = {str(f): [[300, int(round(y1)), 780, int(round(y1 + face_h))]] for f in range(n)}
    traj = {
        "clip_start": 0.0,
        "clip_end": 3.0,
        "fps": 25,
        "frames": [[0.0, 0.0, 1080.0, 1920.0]] * n,
        "cuts": [],
        "meta": {"faces": faces, "layout": layouts.FULL},
    }
    unit = {"duration": 3.0, "segments": [{"start": 0.0, "end": 3.0}], "mode": "speech"}
    pieces = accents.pieces_of(unit["segments"], None)
    words = [{"text": "hello", "start": 0.2, "end": 0.8, "speaker": "A", "part": 0}]
    opts = AutoclipOptions(info_card=False, graphics=False)

    scr = screen_plan.arrange(unit, words, [traj], pieces, opts, hook=hook, captions=True, layout=layouts.FULL)
    assert scr is not None and scr.hook is not None
    cy = int(scr.hook["center_y"])
    assert TITLE_LO <= cy <= TITLE_HI
    assert cy < USUAL_Y, f"screen_plan.arrange did not apply HS22 (b) headroom: got center_y={cy}"


def test_hs22_render_wiring_styles_pale_preserves_strong_survives_broken_and_draws_headroom(
    tmp_path: Path, monkeypatch,
):
    """End-to-end wiring test through render.run_render (zero ffmpeg, zero real video):
    - Pale emoji gets styled PNG passed in stickers (fails if render.py drops ensure_emoji_contrast wiring).
    - Strong emoji passes original file path byte for byte.
    - Broken emoji file never costs the clip (render succeeds!).
    - Drawn ASS file uses the headroom-adjusted center_y from HS22 (b).
    """
    from publikclip_pipeline.captions import ass as ass_mod, burned_detect
    from publikclip_pipeline.render import ffmpeg_bin, qc as qc_mod, renderer

    pale_path = tmp_path / "pale.webp"
    strong_path = tmp_path / "strong.webp"
    broken_path = tmp_path / "broken.webp"
    _make_circle_emoji((248, 242, 210), size=96).save(pale_path, format="WEBP", lossless=True)
    _make_circle_emoji((50, 20, 120), size=96).save(strong_path, format="WEBP", lossless=True)
    broken_path.write_bytes(b"NOT_AN_IMAGE_CORRUPTED")
    strong_hash = _sha256(strong_path)

    # Map synthetic emoji chars to our synthetic cutout files via headline.emoji_file + accents.cutout_file monkeypatch.
    emoji_map = {"\u2764": pale_path, "\U0001f525": strong_path, "\U0001f4a5": broken_path}
    stem_map = {"pale": (pale_path, 1.0), "strong": (strong_path, 1.0), "broken": (broken_path, 1.0)}
    monkeypatch.setattr(headline, "emoji_file", lambda ch: emoji_map.get(str(ch).replace("\ufe0f", "")))
    monkeypatch.setattr(accents, "cutout_file", lambda name: stem_map.get(name))

    # Build a clip with a face whose headroom overlaps 365 (so HS22 (b) moves headline up in [346, 384]).
    hook_base = {"text": "Big Surprise Inside", "archetype": "curiosity_gap", "start": 0.0, "end": 2.4, "emoji": ["\u2764", "\U0001f525"]}
    box_365 = _indep_headline_boxes(hook_base, USUAL_Y)[0]
    box_346 = _indep_headline_boxes(hook_base, TITLE_LO)[0]
    y1 = (box_346[3] + box_365[3]) / 2.0 + 60.0
    n = 75
    traj_path = tmp_path / "trajectory_00.json"
    traj_path.write_text(json.dumps({
        "clip_start": 0.0,
        "clip_end": 3.0,
        "fps": 25,
        "frames": [[0.0, 0.0, 1080.0, 1920.0]] * n,
        "cuts": [],
        "punches": [],
        "union_locked": [],
        "meta": {"faces": {str(f): [[300, int(round(y1)), 780, int(round(y1 + 250))]] for f in range(n)}, "layout": layouts.FULL},
    }))
    curves_path = tmp_path / "curves.json"
    curves_path.write_text(json.dumps({"rms": [0.1] * 30, "grid_sec": 0.1}))

    captured: list[dict] = []

    def _fake_render_unit(media, out_path, segs, trajs, ass_path, fonts_dir, **kwargs):
        out_path.write_bytes(b"fake_mp4")
        # Inspect stickers while temporary styled PNGs still exist on disk!
        sticker_info = []
        for st_item in kwargs.get("stickers") or []:
            p = Path(st_item["path"])
            exists = p.is_file()
            contrast = None
            if exists:
                try:
                    with Image.open(p) as im:
                        contrast = _indep_wcag_on_white(im)
                except Exception:
                    contrast = None
            sticker_info.append({"path": p, "exists": exists, "contrast": contrast})
        captured.append({
            "ass_text": Path(ass_path).read_text(encoding="utf-8") if ass_path else "",
            "stickers": sticker_info,
        })
        return {"ok": True, "lufs": -14.0}

    monkeypatch.setattr(render_mod, "render_unit", _fake_render_unit)
    monkeypatch.setattr(ffmpeg_bin, "supports_captions", lambda: True)
    monkeypatch.setattr(ass_mod, "emoji_probe", lambda: False)
    monkeypatch.setattr(burned_detect, "detect_burned_captions", lambda *a, **kw: burned_detect.BurnedCaptionResult(has_burned_captions=False))
    monkeypatch.setattr(renderer, "verify_output", lambda p, d: {"ok": True, "duration": d, "width": 1080, "height": 1920})
    monkeypatch.setattr(render_mod.phash, "clip_phash", lambda *a, **kw: None)
    monkeypatch.setattr(qc_mod, "verify_burned_subtitles", lambda *a, **kw: type("R", (), {"ok": True, "reason": "ok", "to_json": lambda self: {"ok": True}})())

    def _make_prior(emoji_list: list[str]) -> dict:
        unit = {
            "start": 0.0, "end": 3.0, "duration": 3.0,
            "segments": [{"start": 0.0, "end": 3.0}],
            "mode": "speech",
            "caption_preset": "classic",
            "hook_overlay": {
                "text": "Big Surprise Inside",
                "archetype": "curiosity_gap",
                "start": 0.0, "end": 2.4,
                "emoji": emoji_list,
            },
            "layer_types": ["hook"],
            "layers": [{"type": "text_info", "adds_info": True}],
            "prepublish_score": 80,
            "kind": "single",
        }
        return {
            "ingest": {"media_path": "fake.mp4", "probe": {"width": 1080, "height": 1920, "duration": 10.0, "fps": 25.0}},
            "diarize": {"segments": [{"speaker": "A", "words": [{"word": "hello", "start": 0.2, "end": 0.8}]}]},
            "events": {"timeline": [], "curves_path": str(curves_path)},
            "score": {"clips": [{"start": 0.0, "end": 3.0}]},
            "camera": {"trajectories": {"0": str(traj_path)}},
            "autoclip": {"order": [0], "units": {"0": unit}, "options_fingerprint": "fp"},
        }

    from types import SimpleNamespace
    opts_dict = {"info_card": False, "graphics": False, "sfx": False, "keyword_callouts": False, "visual_overlays": False}
    ctx1 = SimpleNamespace(
        job=SimpleNamespace(dir=tmp_path, id="t1"),
        job_dir=tmp_path,
        settings=Settings(profile="autoclip", autoclip=opts_dict),
        prior=_make_prior(["\u2764", "\U0001f525"]),
        emit=lambda *a, **k: None,
    )
    render_mod.run_render(ctx1)
    assert len(captured) == 1
    st_list = captured[0]["stickers"]
    assert len(st_list) == 2
    # Sticker 0 (pale) MUST be styled to a new PNG with contrast meeting both limits!
    assert st_list[0]["path"] != pale_path, "Pale emoji was not styled by render.py wiring!"
    assert st_list[0]["contrast"] is not None
    assert st_list[0]["contrast"][0] >= 2.25 and st_list[0]["contrast"][1] >= 0.20
    # Sticker 1 (strong) MUST pass original path byte for byte!
    assert st_list[1]["path"] == strong_path
    assert _sha256(strong_path) == strong_hash
    # Drawn ASS MUST have headline positioned above USUAL_Y (365) inside [346, 384]!
    ass_text = captured[0]["ass_text"]
    assert "Big Surprise Inside" in ass_text
    assert rf"\pos(540,{USUAL_Y})" not in ass_text, "Drawn ASS did not apply HS22 (b) headroom shift!"

    # Run 2: broken emoji file MUST NOT cost the clip!
    ctx2 = SimpleNamespace(
        job=SimpleNamespace(dir=tmp_path, id="t2"),
        job_dir=tmp_path,
        settings=Settings(profile="autoclip", autoclip=opts_dict),
        prior=_make_prior(["\U0001f4a5"]),
        emit=lambda *a, **k: None,
    )
    res2 = render_mod.run_render(ctx2)
    assert len(res2["outputs"]) == 1, "Broken emoji picture file must never cost the clip!"
