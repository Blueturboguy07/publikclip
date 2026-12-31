"""Spec tests for the context card that follows the hook (rules CARD1 to CARD5).

Written from the rules and the public contract only, never from the implementation.

A clip opens with a hook text on [hs, he). A context card, one fact the viewer does not hear, is
planned on [cs, ce). T is the clip length. All times are output seconds.

- CARD1: if both are valid and overlap, the card is drawn right after the hook: start he, length
  ce - cs, end min(start + length, T). It is drawn only if at least 2.0 s are left.
- CARD2: a clip records a "card" layer, and counts it in layer_types and for originality, if and
  only if the card is really drawn, with the drawn times. A clip left with no layer that counts is
  refused exactly as a clip without a card is.
- CARD3: a card that does not overlap the hook keeps its times; a clip without a hook keeps its card.
- CARD4: hook and card are never on screen together unless allow_stacked_cards is true; with it
  true, both keep their times.
- CARD5: the music track card (unit["track_card"]) is not affected.

How it is observed
- Drawing: the Dialogue lines of build_unit_ass. "Hook_*" lines are the hook; "Card_*" lines and
  their "CardBox_*" background are the card.
- Finished clips: the real RenderStage, with only the encoder and the two checks that read the
  encoded video replaced, so no video is made. The subtitle file it writes says what is drawn.
- Planning: AutoclipStage.run with a fake language model client.

Test times are whole milliseconds, so "exactly 2.0 s left" is exact and does not depend on how a
float subtraction happens to fall. Where the rules do not decide a case, no test decides it:
- time left within a hundredth of 2.0 s, but not 2.0 s itself, is not generated;
- a moved card that is itself planned shorter than 2.0 s may be drawn or not.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest
from hypothesis import assume, example, given, settings, strategies as st

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import options
from publikclip_pipeline.autoclip_profile import render as ac_render
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin, qc, renderer
from publikclip_pipeline.render.stage import RenderStage
from publikclip_pipeline.scoring import llm as llm_mod
from card_proofs import proves_cards
from test_finished_edit import PROBE as FINISHED_PROBE
from test_finished_edit import _run as run_finished_edit

HOOK_TEXT = "WHY FOUNDERS FAIL FAST"
CARD_TEXT = "Recorded at SaaStr Annual 2026"
TRACK_TEXT = "Nova Wolf \u00b7 Set Me Free"
MIN_LEFT_MS = 2000
# ASS times are hundredths of a second: a rounded time is at most half of one away.
ASS_TOL = 0.005 + 1e-6

SEEDED = dict(derandomize=True, deadline=None, database=None)


# ---------------------------------------------------------------------------
# Building a unit and reading what the viewer sees
# ---------------------------------------------------------------------------


def _unit(total_ms, hook=None, card=None, **extra) -> dict:
    """A unit in the public contract's shape. hook and card are (start, end) in milliseconds."""
    total = total_ms / 1000
    unit = {
        "duration": total,
        "segments": [{"start": 0.0, "end": total}],
        "hook_overlay": None,
        "card": None,
        "card_style": "editorial_card",
    }
    if hook:
        unit["hook_overlay"] = {
            "text": HOOK_TEXT, "archetype": "curiosity_gap", "start": hook[0] / 1000, "end": hook[1] / 1000,
        }
    if card:
        unit["card"] = {"text": CARD_TEXT, "start": card[0] / 1000, "end": card[1] / 1000}
    return {**unit, **extra}


def _seconds(stamp: str) -> float:
    hours, minutes, secs = stamp.split(":")
    return round(int(hours) * 3600 + int(minutes) * 60 + float(secs), 2)


def _dialogues(doc: str, *style_prefixes: str) -> list[tuple[float, float, str]]:
    """(start, end, text) of every Dialogue line whose style name starts with one of the prefixes."""
    out = []
    for line in doc.splitlines():
        if line.startswith("Dialogue:"):
            fields = line.split(":", 1)[1].split(",", 9)
            if fields[3].strip().startswith(style_prefixes):
                out.append((_seconds(fields[1]), _seconds(fields[2]), fields[9]))
    return out


def _window(doc: str, *style_prefixes: str) -> tuple[float, float] | None:
    """The one time window those lines are on screen, or None when there are no such lines."""
    windows = {(s, e) for s, e, _ in _dialogues(doc, *style_prefixes)}
    assert len(windows) <= 1, f"parts of one text are shown at different times: {windows}"
    return windows.pop() if windows else None


def _hook_window(doc: str):
    return _window(doc, "Hook_")


def _card_window(doc: str):
    window = _window(doc, "Card_", "CardBox_")
    if window is not None:
        assert _dialogues(doc, "Card_"), "a card background is drawn without its text"
    return window


def _draw(unit: dict) -> str:
    n = len(unit["segments"])
    preset = unit.get("caption_preset") or "podcast_clean"
    # Looked up at call time: this is the same function the render stage draws with.
    return ac_render.build_unit_ass(unit, [[] for _ in range(n)], [[] for _ in range(n)], preset, False, "")


def _shown(unit: dict):
    doc = _draw(unit)
    hook = _hook_window(doc)
    # HS2: a headline ending within 0.05 s of duration is written to duration + 0.2 s so the last frame shows it.
    # CARD1 to CARD4 compare against the planned hook span inside the video.
    planned = unit.get("hook_overlay")
    if hook is not None and planned is not None and float(planned["end"]) >= unit["duration"] - 0.05:
        assert abs(hook[1] - (unit["duration"] + 0.2)) <= ASS_TOL, (hook, unit["duration"])
        hook = (hook[0], float(planned["end"]))
    return hook, _card_window(doc)


def _same(window, expected_ms) -> bool:
    if window is None or expected_ms is None:
        return window is None and expected_ms is None
    return all(abs(got - want / 1000) <= ASS_TOL for got, want in zip(window, expected_ms))


def _overlap(a, b) -> bool:
    return max(a[0], b[0]) < min(a[1], b[1])


# ---------------------------------------------------------------------------
# Generated clips
# ---------------------------------------------------------------------------


def _clip_lengths():
    return st.one_of(st.integers(2500, 6000), st.integers(6000, 20000), st.integers(20000, 90000))


@st.composite
def _hooks(draw, total: int):
    """A hook inside the clip. Often one that ends close to T, or exactly 2.0 s before it."""
    where = draw(st.sampled_from(["opening", "exactly_2s_left", "near_2s_left", "near_end", "any"]))
    if where == "opening":
        return 0, draw(st.integers(300, min(3500, total)))
    if where == "exactly_2s_left":
        end = total - MIN_LEFT_MS
    elif where == "near_2s_left":
        end = total - draw(st.sampled_from([1500, 1900, 1950, 1980, 1990, 2010, 2020, 2050, 2100, 2500]))
    elif where == "near_end":
        end = total - draw(st.integers(0, 600))
    else:
        end = draw(st.integers(300, total))
    assume(end >= 300)
    start = draw(st.one_of(st.just(0), st.integers(0, end - 300)))
    return start, end


@st.composite
def _overlapping(draw, min_card: int = 500):
    """(T, hook, card) with hook and card overlapping by at least 10 ms, both inside the clip."""
    total = draw(_clip_lengths())
    hook = draw(_hooks(total))
    start = draw(st.one_of(st.just(0), st.just(hook[0]), st.integers(0, hook[1] - 10)))
    lowest_end = max(start + min_card, hook[0] + 10)
    assume(lowest_end <= total)
    end = draw(st.one_of(st.integers(lowest_end, min(total, lowest_end + 3000)), st.integers(lowest_end, total)))
    left = total - hook[1]
    assume(left == MIN_LEFT_MS or abs(left - MIN_LEFT_MS) >= 10)
    return total, hook, (start, end)


@st.composite
def _apart(draw, min_card: int = 500):
    """(T, hook, card) that do not overlap: card before or after the hook, touching it or not."""
    total = draw(_clip_lengths())
    side = draw(st.sampled_from(["after", "touches_hook_end", "before", "touches_hook_start"]))
    if side in ("after", "touches_hook_end"):
        hook_end = draw(st.integers(300, total - min_card))
        hook = (draw(st.one_of(st.just(0), st.integers(0, hook_end - 300))), hook_end)
        start = hook_end if side == "touches_hook_end" else draw(st.integers(hook_end, total - min_card))
        end = draw(st.one_of(st.just(total), st.integers(start + min_card, total)))
    else:
        hook_start = draw(st.integers(min_card, total - 300))
        hook = (hook_start, draw(st.one_of(st.just(total), st.integers(hook_start + 300, total))))
        end = hook_start if side == "touches_hook_start" else draw(st.integers(min_card, hook_start))
        start = draw(st.integers(0, end - min_card))
    return total, hook, (start, end)


_any_layout = st.one_of(_overlapping(), _apart())


# ---------------------------------------------------------------------------
# CARD1: an overlapping card is drawn right after the hook
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "total, hook, card, expected",
    [
        (12000, (0, 2200), (0, 2500), (2200, 4700)),
        (12000, (0, 2200), (1000, 5000), (2200, 6200)),
        (12000, (0, 6000), (2000, 4500), (6000, 8500)),
        (12000, (1000, 3000), (0, 2500), (3000, 5500)),
        (12000, (1000, 2000), (0, 4000), (2000, 6000)),
        (12000, (0, 2200), (2190, 4690), (2200, 4700)),
        (12000, (2500, 5000), (0, 2510), (5000, 7510)),
        (5000, (0, 2400), (0, 4000), (2400, 5000)),
        (4700, (0, 2200), (0, 2500), (2200, 4700)),
        (4690, (0, 2200), (0, 2500), (2200, 4690)),
    ],
    ids=[
        "both_open_the_clip", "card_starts_inside_hook", "card_inside_hook", "card_starts_before_hook",
        "hook_inside_card", "overlap_of_one_hundredth", "card_before_hook_overlaps_by_one_hundredth",
        "cut_at_clip_end", "ends_exactly_at_clip_end", "cut_by_one_hundredth",
    ],
)
def test_overlapping_card_is_drawn_right_after_the_hook(total, hook, card, expected):
    hook_seen, card_seen = _shown(_unit(total, hook, card))
    assert _same(hook_seen, hook), "the hook itself does not move"
    assert _same(card_seen, expected), card_seen


def test_moved_card_still_shows_its_own_text():
    doc = _draw(_unit(12000, (0, 2200), (0, 2500)))
    shown = " ".join(text for _, _, text in _dialogues(doc, "Card_"))
    for word in CARD_TEXT.split():
        assert word in shown


# In floats T - he comes out as exactly 2.0 for the first row, just below it for the second and just
# above it for the third. To the viewer all of them leave exactly 2.0 s.
EDGE_HOOK_ENDS = [
    1000, 2200, 2300, 10000,
    800, 1300, 2100, 14400,
    2030, 2400,
]


def test_edge_values_cover_both_float_sides():
    left = [(end + 2000) / 1000 - end / 1000 for end in EDGE_HOOK_ENDS]
    assert min(left) < 2.0 < max(left) and 2.0 in left


@pytest.mark.parametrize("hook_end", EDGE_HOOK_ENDS)
def test_two_seconds_left_is_the_edge(hook_end):
    hook, card = (0, hook_end), (0, 2500)
    _, exactly = _shown(_unit(hook_end + 2000, hook, card))
    assert _same(exactly, (hook_end, hook_end + 2000)), "exactly 2.0 s left is enough"
    _, less = _shown(_unit(hook_end + 1990, hook, card))
    assert less is None, "1.99 s left is not enough"


@pytest.mark.parametrize("total, hook_end", [(3000, 2200), (2500, 2500), (12000, 12000), (12000, 11000)])
def test_no_card_when_the_hook_runs_to_the_end_or_nearly(total, hook_end):
    hook_seen, card_seen = _shown(_unit(total, (0, hook_end), (0, 2500)))
    assert card_seen is None
    assert _same(hook_seen, (0, hook_end)), "the hook stays when the card cannot be shown"


@settings(max_examples=400, **SEEDED)
@given(layout=_overlapping(min_card=2000))
@example(layout=(4200, (0, 2200), (0, 2500)))
@example(layout=(4100, (0, 2100), (0, 2500)))
@example(layout=(2500, (0, 500), (0, 2500)))
@example(layout=(2500, (0, 2500), (0, 2500)))
def test_CARD1_overlapping_card_follows_the_hook(layout):
    total, hook, card = layout
    hook_seen, card_seen = _shown(_unit(total, hook, card))
    assert _same(hook_seen, hook)
    if total - hook[1] < MIN_LEFT_MS:
        assert card_seen is None
        return
    assert card_seen is not None, "there is room for the card, so it must be drawn"
    start, end = card_seen
    assert abs(start - hook[1] / 1000) <= ASS_TOL
    if hook[1] + (card[1] - card[0]) <= total:
        assert abs((end - start) - (card[1] - card[0]) / 1000) <= 2 * ASS_TOL, "it keeps its length"
        assert abs(end - (hook[1] + card[1] - card[0]) / 1000) <= ASS_TOL
    else:
        assert abs(end - total / 1000) <= ASS_TOL, "it is cut at the end of the clip"


# ---------------------------------------------------------------------------
# CARD3: no overlap, no change
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "total, hook, card",
    [
        (12000, (0, 2200), (2200, 4700)),
        (12000, (0, 2200), (2210, 4710)),
        (12000, (0, 2200), (6000, 8500)),
        (12000, (2500, 5000), (0, 2500)),
        (12000, (6000, 8000), (1000, 3500)),
        (12000, (0, 2200), (11000, 12000)),
        (5000, (0, 1670), (1970, 4800)),
        (3000, (0, 1000), (1300, 2800)),
        (3000, (0, 1000), (1000, 3000)),
        (3000, (2500, 3000), (0, 2500)),
    ],
    ids=[
        "touches_hook_end", "one_hundredth_after", "well_after", "touches_hook_start", "before_hook",
        "last_second_of_the_clip", "short_clip_card_after", "very_short_clip_card_after",
        "very_short_clip_touching", "very_short_clip_card_first",
    ],
)
def test_card_that_does_not_overlap_keeps_its_times(total, hook, card):
    hook_seen, card_seen = _shown(_unit(total, hook, card))
    assert _same(hook_seen, hook)
    assert _same(card_seen, card), card_seen


@pytest.mark.parametrize("total, card", [(12000, (0, 2500)), (12000, (4000, 9000)), (2500, (0, 2500)), (3000, (1500, 3000))])
def test_clip_without_a_hook_keeps_its_card(total, card):
    hook_seen, card_seen = _shown(_unit(total, None, card))
    assert hook_seen is None
    assert _same(card_seen, card), card_seen


@settings(max_examples=400, **SEEDED)
@given(layout=_apart(), with_hook=st.booleans())
@example(layout=(12000, (0, 2200), (2200, 4700)), with_hook=True)
@example(layout=(12000, (2500, 5000), (0, 2500)), with_hook=True)
def test_CARD3_card_without_overlap_keeps_its_times(layout, with_hook):
    total, hook, card = layout
    hook_seen, card_seen = _shown(_unit(total, hook if with_hook else None, card))
    assert _same(hook_seen, hook if with_hook else None)
    assert _same(card_seen, card), card_seen


# ---------------------------------------------------------------------------
# CARD4: never together, unless stacking is allowed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("total, hook, card", [
    (12000, (0, 2200), (0, 2500)),
    (3000, (0, 2200), (0, 2500)),
    (12000, (1000, 3000), (0, 2500)),
    (12000, (0, 2200), (5000, 7500)),
])
def test_allowed_stacking_keeps_both_times(total, hook, card):
    hook_seen, card_seen = _shown(_unit(total, hook, card, allow_stacked_cards=True))
    assert _same(hook_seen, hook)
    assert _same(card_seen, card), card_seen


def test_stacking_explicitly_off_is_the_default():
    layout = (12000, (0, 2200), (0, 2500))
    assert _shown(_unit(*layout, allow_stacked_cards=False)) == _shown(_unit(*layout)) == ((0.0, 2.2), (2.2, 4.7))


@settings(max_examples=400, **SEEDED)
@given(layout=_any_layout, stacked=st.sampled_from([None, False, True]))
@example(layout=(12000, (0, 2200), (0, 2500)), stacked=True)
def test_CARD4_never_together_unless_allowed(layout, stacked):
    total, hook, card = layout
    extra = {} if stacked is None else {"allow_stacked_cards": stacked}
    hook_seen, card_seen = _shown(_unit(total, hook, card, **extra))
    assert _same(hook_seen, hook)
    if stacked:
        assert _same(card_seen, card), card_seen
    elif card_seen is not None:
        assert not _overlap(hook_seen, card_seen), (hook_seen, card_seen)


# ---------------------------------------------------------------------------
# CARD5: the music track card is left alone
# ---------------------------------------------------------------------------


def _track(total: int) -> dict:
    return {"text": TRACK_TEXT, "start": 0.0, "end": total / 1000}


@pytest.mark.parametrize("hook", [None, (0, 2200), (0, 12000)], ids=["no_hook", "opening_hook", "held_hook"])
def test_track_card_is_shown_for_its_own_time_under_any_hook(hook):
    doc = _draw(_unit(12000, hook, None, track_card=_track(12000)))
    assert _window(doc, "Track") == (0.0, 12.0)
    assert any(TRACK_TEXT in text for _, _, text in _dialogues(doc, "Track"))
    assert _card_window(doc) is None


@settings(max_examples=200, **SEEDED)
@given(layout=_any_layout, has_hook=st.booleans(), has_card=st.booleans(), stacked=st.booleans())
@example(layout=(12000, (0, 2200), (0, 2500)), has_hook=True, has_card=True, stacked=False)
@example(layout=(3000, (0, 2200), (0, 2500)), has_hook=True, has_card=True, stacked=False)
def test_CARD5_track_card_is_not_affected(layout, has_hook, has_card, stacked):
    total, hook, card = layout
    hook, card = hook if has_hook else None, card if has_card else None
    alone = _draw(_unit(total, None, None, track_card=_track(total)))
    unit = _unit(total, hook, card, allow_stacked_cards=stacked)
    both = _draw({**unit, "track_card": _track(total)})
    assert _dialogues(alone, "Track"), "the track card must be drawn for this test to mean anything"
    assert _dialogues(both, "Track") == _dialogues(alone, "Track")
    assert _same(_window(both, "Track"), (0, total))
    # And the other way round: it does not move the hook or the context card either.
    raw = _draw(unit)
    assert (_hook_window(both), _card_window(both)) == (_hook_window(raw), _card_window(raw))


# ---------------------------------------------------------------------------
# CARD2 on finished clips: the real render stage, without encoding anything
# ---------------------------------------------------------------------------


class _Fixed(queue.Stage):
    schema_version = 1

    def __init__(self, name: str, data: dict):
        self.name, self._data = name, data

    def run(self, ctx) -> dict:
        return self._data


def _planned_unit(index: int, total: int, hook, card, other_layers=(), **extra) -> dict:
    """A planned clip as the render stage receives it, claiming its card at the planned times."""
    unit = _unit(total, hook, card)
    layers = []
    if hook:
        layers.append({"type": "text_info", "start_s": hook[0] / 1000, "end_s": hook[1] / 1000, "text": HOOK_TEXT,
                       "adds_info": False, "role": "hook_overlay", "archetype": "curiosity_gap"})
    if card:
        layers.append({"type": "card", "start_s": card[0] / 1000, "end_s": card[1] / 1000, "text": CARD_TEXT,
                       "adds_info": True})
    layers += [dict(layer) for layer in other_layers]
    counted = sorted({layer["type"] for layer in layers if layer["adds_info"]})
    return {
        **unit, "index": index, "kind": "single", "start": 0.0, "end": total / 1000,
        "segments": [{"moment": index, "start": 0.0, "end": total / 1000}],
        "layers": layers, "layer_types": counted, "originality_planned": counted, "loop": False,
        "caption_preset": "viral_gold", "vo": None, "muted_pass": True, "rank": index, "prepublish_score": 80.0,
        "score_parts": {}, "base_score": 0.8, "best_platform": "shorts", "evidence": {}, "variety": {}, **extra,
    }


def _finish(units: list[dict]) -> dict:
    """Run the real RenderStage on planned clips and return its result. No video is encoded."""

    def no_encoding(*args, **kwargs):
        Path(kwargs["out_path"] if "out_path" in kwargs else args[1]).write_bytes(b"not a video")

    # HS2: each render fixture is a distinct source moment. Card times remain output-relative.
    at = 0.0
    located = []
    for unit in units:
        end = at + unit["duration"]
        located.append({**unit, "start": at, "end": end,
                        "segments": [{"moment": unit["index"], "start": at, "end": end}]})
        at = end + 1.0
    units = located
    longest = max(u["duration"] for u in units)
    with pytest.MonkeyPatch.context() as mp, tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        mp.setenv("PUBLIKCLIP_HOME", str(root / "home"))
        mp.setattr(ffmpeg_bin, "ensure_capable", lambda progress=None: True)
        mp.setattr(ffmpeg_bin, "supports_captions", lambda: True)
        mp.setattr(ac_render, "render_unit", no_encoding)
        mp.setattr(renderer, "verify_output",
                   lambda _p, d, *_a, **_k: {"ok": True, "streams": True, "width": 1080, "height": 1920, "duration": d})
        mp.setattr(qc, "verify_burned_subtitles",
                   lambda *_a, **_k: qc.SubtitleQCResult(ok=True, reason="", non_black_start=True))
        media = root / "show.mp4"
        media.write_bytes(b"")
        card_options = options.AutoclipOptions(info_card=True).to_json()  # HS1
        plan_settings = config.Settings(profile="autoclip", autoclip=card_options)
        job = queue.create_job("file", str(media), json.dumps(plan_settings.to_json()))
        curves = job.dir / "curves.json"
        curves.write_text(json.dumps({"rms": [0.2] * int(at * 10 + 50), "grid_sec": 0.1}))
        camera = job.dir / "camera.json"
        camera.write_text(json.dumps({
            "fps": 25, "frames": [[0.0, 0.0, 405.0, 720.0]] * int(longest * 25 + 25), "cuts": [], "punches": [],
        }))
        prior = {
            "ingest": {"media_path": str(media), "probe": {"width": 1280, "height": 720, "duration_sec": at}},
            "diarize": {"segments": []},
            "events": {"curves_path": str(curves), "timeline": []},
            "score": {"clips": [
                {"start": u["start"], "end": u["end"], "score": 0.8, "best_platform": "shorts"} for u in units
            ]},
            "autoclip": {
                "profile": "autoclip", "options": card_options,
                "units": {str(u["index"]): u for u in units}, "order": [u["index"] for u in units], "rejected": {},
            },
            "camera": {"trajectories": {str(u["index"]): str(camera) for u in units}},
        }
        stages = [_Fixed(name, data) for name, data in prior.items()] + [RenderStage()]
        result = queue.run_stages(job, stages, lambda *_a, **_k: None)["render"]
        result["by_clip"] = {o["clip"]: {**o, "doc": Path(o["ass"]).read_text()} for o in result["outputs"]}
        return result


# A clip with nothing in doubt. The render stage refuses a job in which no clip is left.
CONTROL = 0


def _control() -> dict:
    return _planned_unit(CONTROL, 12000, None, (0, 2500))


def _context_layers(layers) -> list[dict]:
    return [layer for layer in layers if layer["type"] == "card" and layer.get("role") != "track_card"]


def _counted(clip: dict):
    """The layer types a finished clip counts. Finished clips list them as `originality` today."""
    return clip["layer_types"] if "layer_types" in clip else clip["originality"]


def _assert_card_record_is_true(clip: dict) -> tuple[float, float] | None:
    """The finished clip claims a context card exactly when its subtitle file draws one."""
    drawn = _card_window(clip["doc"])
    for layers in (clip["layers"], clip["evidence"]["layers"]):
        recorded = _context_layers(layers)
        if drawn is None:
            assert recorded == [], "a card layer is recorded but no card is drawn"
        else:
            assert len(recorded) == 1, "a card is drawn but not recorded once"
            assert abs(recorded[0]["start_s"] - drawn[0]) <= ASS_TOL, (recorded[0], drawn)
            assert abs(recorded[0]["end_s"] - drawn[1]) <= ASS_TOL, (recorded[0], drawn)
            assert recorded[0]["text"] == CARD_TEXT and recorded[0]["adds_info"] is True
    return drawn


def test_finished_clip_records_the_moved_card_with_its_drawn_times():
    clip = _finish([_control(), _planned_unit(1, 12000, (0, 2200), (0, 2500))])["by_clip"][1]
    assert _assert_card_record_is_true(clip) == (2.2, 4.7)
    assert clip["excluded"] is False
    assert _counted(clip) == ["card"]


def test_finished_clip_records_the_cut_end_of_the_card():
    clip = _finish([_control(), _planned_unit(1, 4500, (0, 2200), (0, 2500))])["by_clip"][1]
    assert _assert_card_record_is_true(clip) == (2.2, 4.5)


def test_finished_clip_that_loses_its_card_is_refused_like_one_without_a_card():
    lost = _finish([_control(), _planned_unit(1, 3000, (0, 2200), (0, 2500))])
    never = _finish([_control(), _planned_unit(1, 3000, (0, 2200), None)])
    a, b = lost["by_clip"][1], never["by_clip"][1]
    assert b["excluded"] is True, "a clip without any counting layer is refused; the comparison rests on it"
    assert _assert_card_record_is_true(a) is None
    for key in ("excluded", "exclude_reason", "layers", "originality"):
        assert a[key] == b[key], key
    for key in ("originality_share", "two_layer_share", "excluded"):
        assert lost[key] == never[key], key
    assert lost["by_clip"][CONTROL]["excluded"] is False


OTHER_LAYER = {"type": "storyline", "start_s": 0.0, "end_s": 3.0, "text": "setup before payoff", "adds_info": True}


def test_lost_card_leaves_other_counting_layers_and_the_clip_stays():
    clip = _finish([_control(), _planned_unit(1, 3000, (0, 2200), (0, 2500), [OTHER_LAYER])])["by_clip"][1]
    assert _assert_card_record_is_true(clip) is None
    assert clip["excluded"] is False
    assert _counted(clip) == ["storyline"]
    assert OTHER_LAYER in clip["layers"]


def test_lost_context_card_does_not_take_the_track_card_with_it():
    track_layer = {"type": "card", "start_s": 0.0, "end_s": 3.0, "text": TRACK_TEXT, "adds_info": True,
                   "role": "track_card"}
    unit = _planned_unit(1, 3000, (0, 2200), (0, 2500), [track_layer], track_card=_track(3000))
    clip = _finish([_control(), unit])["by_clip"][1]
    assert _assert_card_record_is_true(clip) is None
    assert track_layer in clip["layers"]
    assert _window(clip["doc"], "Track") == (0.0, 3.0)
    assert clip["excluded"] is False
    assert _counted(clip) == ["card"]


def test_card_that_is_not_drawn_for_its_wording_is_not_recorded_either():
    """Such wording is never drawn (see test_meta_leak_phrases_rejected_...), so it cannot count."""
    unit = _planned_unit(1, 12000, None, (0, 2500))
    leaked = "According to the video they raised twenty million"
    unit["card"]["text"] = unit["layers"][0]["text"] = leaked
    clip = _finish([_control(), unit])["by_clip"][1]
    assert _card_window(clip["doc"]) is None
    assert _context_layers(clip["layers"]) == []
    assert clip["excluded"] is True


@settings(max_examples=60, **SEEDED)
@given(
    clips=st.lists(
        st.tuples(_any_layout, st.booleans(), st.sampled_from([False, True]), st.booleans()), min_size=1, max_size=4
    )
)
@example(clips=[((12000, (0, 2200), (0, 2500)), True, False, False), ((3000, (0, 2200), (0, 2500)), True, False, False)])
def test_CARD2_card_is_recorded_if_and_only_if_drawn(clips):
    units = [_control()]
    for i, ((total, hook, card), has_hook, stacked, other) in enumerate(clips, start=1):
        units.append(_planned_unit(i, total, hook if has_hook else None, card, [OTHER_LAYER] if other else [],
                                   allow_stacked_cards=stacked))
    done = _finish(units)["by_clip"]
    for i, (_layout, _has_hook, _stacked, other) in enumerate(clips, start=1):
        drawn = _assert_card_record_is_true(done[i])
        assert set(_counted(done[i])) == ({"card"} if drawn else set()) | ({"storyline"} if other else set())
        assert done[i]["excluded"] is (drawn is None and not other)


# ---------------------------------------------------------------------------
# CARD2 on planned clips: AutoclipStage, whose units carry layer_types
# ---------------------------------------------------------------------------

LINES = {
    # Said at 0.27 s a word, so the clip lengths follow from the word counts.
    "3.7s": ["Nobody guessed the final box yet and ten thousand dollars is still here!"],
    "4.8s": ["Nobody guessed the final box yet and ten thousand dollars is still on the table right now!"],
    "11.5s": [
        "Nobody guessed the final box yet and ten thousand dollars is still on the table!",
        "Pick one number right now before the buzzer stops the clock for good.",
        "Every contestant thought box seven was empty until the host opened the lid.",
    ],
}
PLANNED_CARD = "Live studio finals tonight, a big bonus prize round"


def _plan_spoken(lines: list[str], with_card: bool = True) -> tuple[dict | None, str, float]:
    """Plan one spoken clip. Returns (unit or None, refusal text, end of the source clip)."""
    words, at = [], 0.0
    for line in lines:
        for token in line.split():
            words.append({"word": token, "start": round(at, 4), "end": round(at + 0.22, 4), "_seg": 0})
            at += 0.27
        at += 0.1
    clip_end = round(at + 0.5, 3)
    answer = {
        "sendability": 9, "niche_fit": 9, "payoff_complete": 9, "payoff_sentence": len(lines) - 1,
        "violates_brief": False, "violation_reason": "", "sponsor_read": False, "sensitive_topic": False,
        "context_card": PLANNED_CARD if with_card else "", "card_adds_info": with_card, "vo_line": "",
        "vo_position": "hook",
        "hook_variants": {
            "curiosity_gap": "Box seven mystery revealed live", "bold_claim": "Box seven changes the whole round",
            "relatable_pain": "Box seven left everyone speechless", "pattern_interrupt": "Box seven stopped the studio",
            "visual_shock": "Box seven shocked the entire crowd",
        },
    }

    class Client:
        backend, model = "gemini", "fake-model"

        @proves_cards
        def generate_json(self, prompt, schema, images=None):
            props = (schema or {}).get("properties", {})
            if "sendability" in props:
                return dict(answer)
            raise AssertionError(f"Unknown planner question: {sorted(props)}")

    def offline(*_a, **_k):
        raise RuntimeError("offline")

    clip = {"start": 0.0, "end": clip_end, "score": 0.9, "final_score": 0.9, "summary": "box seven", "hook": 9,
            "hook_type": "claim", "funniness": 5, "shock": 7, "curiosity_gap": 8, "value": 6, "self_contained": True,
            "bait_phrases": [], "punchline_index": -1}
    segment = {"start": 0.0, "end": words[-1]["end"], "speaker": 0, "words": words}
    with pytest.MonkeyPatch.context() as mp, tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        mp.setenv("PUBLIKCLIP_HOME", str(root / "home"))
        mp.setattr(llm_mod, "make_client", lambda *_a, **_k: Client())
        mp.setattr(registry, "ensure", offline)
        media, curves = root / "show.mp4", root / "curves.json"
        media.write_bytes(b"")
        curves.write_text(json.dumps({"rms": [0.1] * 900, "grid_sec": 0.1, "arousal": [0.1] * 900, "arousal_grid_sec": 0.1}))
        # HS1: these assertions exercise the legacy short hook and info card.
        plan_settings = config.Settings(
            profile="autoclip", autoclip={"min_length_s": 3.0, "two_layer_share": 0.0, "info_card": True}
        )
        job = queue.create_job("file", str(media), json.dumps(plan_settings.to_json()))
        prior = {
            "ingest": {"media_path": str(media), "title": "Game Show Live",
                       "probe": {"duration_sec": 90.0, "width": 1280, "height": 720}},
            "asr": {"mode": "speech", "segments": [segment], "word_count": len(words)},
            "diarize": {"segments": [segment]},
            "events": {"timeline": [], "curves_path": str(curves)},
            "candidates": {"candidates": [{"start": 0.0, "end": clip_end, "curve_score": 0.9, "channel_scores": {}}]},
            "score": {"clips": [clip]},
        }
        ctx = queue._StageScopedContext(  # noqa: SLF001
            job=job, settings=plan_settings, progress=lambda *_a: None, stage_name="autoclip", prior=prior)
        try:
            out = AutoclipStage().run(ctx)
        except queue.StageError as err:
            return None, str(err), clip_end
    return out["units"].get("0"), json.dumps(out["rejected"].get("0")), clip_end


def _assert_plan_is_true(unit: dict) -> tuple[float, float]:
    """A planned clip claims a card exactly when drawing that clip shows one. Returns its window."""
    hook_seen, card_seen = _shown(unit)
    recorded = _context_layers(unit["layers"])
    assert (card_seen is not None) == (len(recorded) == 1) == ("card" in unit["layer_types"]), (card_seen, recorded)
    assert card_seen is not None, "a planned clip with no other counting layer must show its card"
    assert abs(recorded[0]["start_s"] - card_seen[0]) <= ASS_TOL, (recorded[0], card_seen)
    assert abs(recorded[0]["end_s"] - card_seen[1]) <= ASS_TOL, (recorded[0], card_seen)
    assert not _overlap(hook_seen, card_seen)
    return card_seen


@pytest.mark.parametrize("length", ["4.8s", "11.5s"])
def test_planned_spoken_clip_records_the_card_it_shows(length):
    unit, why, _ = _plan_spoken(LINES[length])
    assert unit is not None, why
    _, end = _assert_plan_is_true(unit)
    assert end <= unit["duration"] + ASS_TOL


def test_planned_clip_too_short_for_hook_and_card_is_refused_like_one_without_a_card():
    longer, why, _ = _plan_spoken(LINES["4.8s"])
    assert longer is not None, why
    unit, refused, clip_end = _plan_spoken(LINES["3.7s"])
    assert clip_end < longer["hook_overlay"]["end"] + 2.0, "the same hook must leave less than 2.0 s here"
    no_card_unit, no_card_refused, _ = _plan_spoken(LINES["3.7s"], with_card=False)
    assert no_card_unit is None, "a clip without a card is refused; the comparison rests on it"
    assert unit is None, f"kept with layers {unit and unit['layers']}"
    assert refused == no_card_refused


@pytest.mark.parametrize("seconds", [3.0, 4.0, 5.0, 6.0, 8.0, 33.0])
def test_planned_finished_edit_records_the_card_it_shows(monkeypatch, tmp_path, seconds):
    """Finished edits plan their card after the hook already, so nothing has to move (CARD3)."""
    out, _ = run_finished_edit(monkeypatch, tmp_path, None, {**FINISHED_PROBE, "duration_sec": seconds}, min_length_s=1.0, info_card=True)  # HS1
    unit = out["units"]["1"]
    card = unit["card"]
    seen = _assert_plan_is_true(unit)
    assert _same(seen, (card["start"] * 1000, card["end"] * 1000)), (seen, card)
