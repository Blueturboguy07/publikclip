"""FF2 and HS7 tests: inserts only for verified literal meaning; never slang/idioms/proper names/ambiguity.

Derived strictly from FF2 and HS7 in docs/INVARIANTS.md and public signatures.
Includes real ffmpeg render pixel checks verifying slang produces no insert cut while
verified literal context cuts cleanly to the full-screen photograph and back.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from publikclip_pipeline.autoclip_profile import inserts, render as render_mod
from publikclip_pipeline.camera import layouts
from publikclip_pipeline.render import ffmpeg_bin

SEED = 20261227
FPS = 12
SRC_W, SRC_H = 1920, 1080


def _prop(n: int = 35):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


def _words(text: str, start: float = 0.2, step: float = 0.28) -> list[dict]:
    out: list[dict] = []
    t = start
    for tok in text.split():
        out.append({
            "text": tok,
            "word": tok,
            "start": round(t, 3),
            "end": round(t + 0.22, 3),
            "speaker": "A",
            "part": 0,
            "_seg": 0,
        })
        t += step
    return out


FIGURATIVE_AND_SLANG_LINES = [
    ("bread", "We are making serious bread every single month on this show."),
    ("bread", "Stop chasing bread and start building real ownership."),
    ("bag", "She secured the bag on that record deal before turning twenty."),
    ("bag", "Do not fumble the bag when the opportunity hits your desk."),
    ("cooked", "Bro you are completely cooked if those messages leak online."),
    ("cooked", "Our defense was totally cooked by the third quarter."),
    ("fire", "That freestyle verse was pure fire from start to finish."),
    ("fire", "His latest album is straight fire on every single track."),
    ("cold", "That comeback on live radio was ice cold."),
    ("cold", "He is cold with the negotiations in every room."),
    ("apple", "Apple announced a brand new silicon chip at the keynote yesterday."),
    ("snake", "He turned out to be a total snake behind everybody's back."),
    ("shark", "That venture partner is an absolute shark at the negotiating table."),
    ("gold", "Every single quote from that podcast episode is pure gold."),
    ("crown", "She wears the crown as the funniest host on the internet."),
    ("goat", "Everybody knows he is the undisputed goat of comedy podcasts."),
]


@pytest.mark.parametrize("trigger,sentence", FIGURATIVE_AND_SLANG_LINES)
def test_ff2_slang_idioms_and_proper_names_never_get_insert(trigger: str, sentence: str):
    full_line = "Listen closely to what happened next. " + sentence + " Nobody in the studio believed it."
    words = _words(full_line, start=0.2, step=0.28)
    duration = words[-1]["end"] + 2.0

    plan = inserts.plan(words, duration, headline="Wild studio story", literal_visuals=())
    pics = inserts.pictures(plan)
    assert pics == [], (
        f"FF2 breach: figurative/slang line for {trigger!r} got insert(s): "
        f"{[(n.word, n.thing, n.reason) for n in plan if n.picture]}"
    )


def test_ff2_absent_or_ambiguous_context_shows_no_insert():
    """FF2: When context is absent or ambiguous, no insert is shown."""
    ambiguous_lines = [
        "Listen closely now. He mentioned bread and then walked right out of the room.",
        "Listen closely now. We talked about gold for twenty minutes straight.",
        "Listen closely now. She brought up the snake again before leaving.",
        "Listen closely now. Everybody kept saying coffee and laughing loudly.",
    ]
    for line in ambiguous_lines:
        words = _words(line, start=0.2, step=0.28)
        duration = words[-1]["end"] + 2.0
        plan = inserts.plan(words, duration, headline="Studio moment", literal_visuals=())
        assert inserts.pictures(plan) == [], (
            f"unconfirmed/ambiguous context produced insert for {line!r}: "
            f"{[(n.word, n.thing, n.reason) for n in plan if n.picture]}"
        )


def test_ff2_confirmed_literal_context_allows_insert_and_renders_pixels(tmp_path: Path):
    """HS7 + FF2: verified literal meaning shows the full-screen insert; slang line does not."""
    ff = ffmpeg_bin.ffmpeg()

    literal_line = "Listen closely to this recipe right now because nobody else knows how we did it. We baked warm sourdough bread inside a stone oven this morning and served slices to everyone."
    words_lit = _words(literal_line, start=0.2, step=0.28)
    bread_word = next(w for w in words_lit if "bread" in w["text"].lower())
    duration = words_lit[-1]["end"] + 2.0

    confirmed = [{
        "word": "bread",
        "phrase": "sourdough bread",
        "thing": "bread",
        "literal": True,
        "at": bread_word["start"],
        "start": bread_word["start"],
        "quote": "We baked warm sourdough bread inside a stone oven this morning",
    }]
    plan_lit = inserts.plan(
        words_lit,
        duration,
        headline="Baking sourdough bread",
        full=True,
        literal_visuals=confirmed,
    )
    pics_lit = inserts.pictures(plan_lit)
    assert len(pics_lit) == 1, (
        f"verified literal bread failed to plan insert: "
        f"{[(n.word, n.thing, n.reason) for n in plan_lit]}"
    )

    # Pure magenta source (#ff00ff -> green channel ~0) so a real photo insert is unmistakable in pixels
    src = tmp_path / "magenta_src.mp4"
    res = subprocess.run([
        ff, "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=#ff00ff:s={SRC_W}x{SRC_H}:r={FPS}:d={duration:.2f}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:d={duration:.2f}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k",
        str(src),
    ], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr

    cw = SRC_H * 9.0 / 16.0
    cx = (SRC_W - cw) / 2.0
    n_frames = int(duration * FPS) + 2
    trajs = [{
        "clip_start": 0.0,
        "clip_end": duration,
        "fps": FPS,
        "frames": [[round(cx, 2), 0.0, round(cw, 2), float(SRC_H)]] * n_frames,
        "cuts": [],
        "punches": [],
        "meta": {"layout": layouts.FULL},
    }]

    ins_dir = tmp_path / "ins_media"
    ins_dir.mkdir()
    made_pics = [inserts.make(g, ins_dir, float(FPS)) for g in pics_lit]
    out_lit = tmp_path / "out_literal.mp4"
    render_mod.render_unit(
        str(src), out_lit, [{"start": 0.0, "end": duration}], trajs, None, None,
        lufs=-14.0, true_peak=-1.0, src_w=SRC_W, src_h=SRC_H,
        graphics=made_pics, source_fps=float(FPS), require_full=True,
    )

    slang_line = "Listen closely to this story. He was making serious bread every single month on tour."
    words_slang = _words(slang_line, start=0.2, step=0.28)
    plan_slang = inserts.plan(words_slang, duration, headline="Tour money talk", literal_visuals=())
    pics_slang = inserts.pictures(plan_slang)
    assert pics_slang == []
    out_slang = tmp_path / "out_slang.mp4"
    render_mod.render_unit(
        str(src), out_slang, [{"start": 0.0, "end": duration}], trajs, None, None,
        lufs=-14.0, true_peak=-1.0, src_w=SRC_W, src_h=SRC_H,
        graphics=pics_slang, source_fps=float(FPS), require_full=True,
    )

    def _frame_at(mp4: Path, t_s: float) -> np.ndarray:
        r = subprocess.run([
            ff, "-v", "error", "-ss", f"{t_s:.3f}", "-i", str(mp4),
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ], capture_output=True, check=True)
        return np.frombuffer(r.stdout, dtype=np.uint8).reshape((1920, 1080, 3))

    def _green_mean(rgb: np.ndarray) -> float:
        return float(rgb[:, :, 1].mean())

    g0 = pics_lit[0]
    mid_t = (g0.start + g0.end) / 2.0

    f_lit_mid = _frame_at(out_lit, mid_t)
    assert _green_mean(f_lit_mid[400:1500, :, :]) > 25.0, "literal insert photograph not visible in rendered pixels"
    f_lit_before = _frame_at(out_lit, 0.3)
    assert _green_mean(f_lit_before[400:1500, :, :]) < 18.0
    f_slang_mid = _frame_at(out_slang, mid_t)
    assert _green_mean(f_slang_mid[400:1500, :, :]) < 18.0, "slang clip unexpectedly rendered a non-source visual"


_SAMPLE_THINGS = ["bread", "coffee", "guitar", "pizza", "dog", "cat", "car", "boat", "gold", "snake"]


@seed(SEED)
@_prop(35)
@given(
    noun=st.sampled_from(_SAMPLE_THINGS),
    confirmed=st.booleans(),
    figurative_flag=st.booleans(),
)
def test_ff2_property_no_insert_without_verified_literal_meaning(
    noun: str, confirmed: bool, figurative_flag: bool
):
    line = f"Wait until you hear this part. We saw the {noun} right in front of us yesterday."
    words = _words(line, start=0.2, step=0.28)
    noun_w = next(w for w in words if noun in w["text"].lower())
    duration = words[-1]["end"] + 2.0

    if confirmed and not figurative_flag:
        lvis = [{
            "word": noun,
            "phrase": noun,
            "thing": noun,
            "literal": True,
            "at": noun_w["start"],
            "start": noun_w["start"],
        }]
    elif figurative_flag:
        lvis = [{
            "word": noun,
            "phrase": noun,
            "thing": noun,
            "literal": False,
            "at": noun_w["start"],
            "start": noun_w["start"],
        }]
    else:
        lvis = []

    plan = inserts.plan(words, duration, headline="Story clip", literal_visuals=lvis)
    pics = inserts.pictures(plan)

    if not confirmed or figurative_flag:
        assert pics == [], f"FF2 violated for noun={noun} confirmed={confirmed} fig={figurative_flag}: {plan}"
