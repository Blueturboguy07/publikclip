"""Whole-stage tests pinning extended-neighbour retention during the duplicate pass.

Neighbour rule: an extended clip that runs into the start of the next kept clip is
a neighbour conflict, not a duplicate of it, and it must stay in the survivor set
during the duplicate pass so that clips overlapping it are judged against it.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any
import wave

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import frame1, guard, voice
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin, renderer
from publikclip_pipeline.scoring import llm as llm_mod

from tests.test_tighten_fourth_pass import _curve_with_arousal
from tests.test_tighten_partial import _make_curve
from tests.test_tighten_stage import BRIEF_TEXT, _FakeSpokenClient, _score_clip, build_curves
from tests.test_wordless_gate import AMP_MINUS_25
from tests.test_wordless_gate_extend_neighbours import (
    DEFAULT_STAGE_OPTS,
    _NeighbourStageClient,
    _fill_calm_speech,
    _span_sentence,
)


def _fake_synthesize(
    text: str,
    out_wav: Path,
    engine: str = "kokoro",
    voice: str = "af_heart",
) -> dict[str, Any]:
    """Write a short offline mono WAV so VO-enabled spoken clips receive a second layer."""
    assert text.strip()
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 16000)
    return {"engine": engine, "voice": voice, "duration": 4.5}


@pytest.fixture(autouse=True)
def _isolated_offline_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate PUBLIKCLIP_HOME, stub offline voice synthesis, and restore module caches."""
    orig_kokoro = voice._kokoro  # noqa: SLF001
    orig_vt_checked = renderer._vt_checked  # noqa: SLF001
    ffmpeg_bin.resolve.cache_clear()

    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "isolated_home"))
    monkeypatch.setattr(
        registry,
        "ensure",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    monkeypatch.setattr(ffmpeg_bin, "ensure_capable", lambda progress=None: False)
    monkeypatch.setattr(
        ffmpeg_bin,
        "ffmpeg",
        lambda: (_ for _ in ()).throw(FileNotFoundError("offline")),
    )
    monkeypatch.setattr(voice, "kokoro_ready", lambda *a, **k: True)
    monkeypatch.setattr(voice, "available", lambda *a, **k: True)
    monkeypatch.setattr(voice, "synthesize", _fake_synthesize)
    monkeypatch.setattr(frame1, "load_face_detector", lambda *a, **k: None)

    try:
        yield
    finally:
        voice._kokoro = orig_kokoro  # noqa: SLF001
        renderer._vt_checked = orig_vt_checked  # noqa: SLF001
        ffmpeg_bin.resolve.cache_clear()


def _tight_sentence(
    text: str,
    start: float,
    end: float,
    *,
    gap: float = 0.01,
    seg: int = 0,
) -> list[dict[str, Any]]:
    """Place spoken tokens across [start, end] with minimal inter-word gaps."""
    tokens = text.split()
    assert tokens and end > start
    if len(tokens) == 1:
        return [{"word": tokens[0], "start": round(start, 4), "end": round(end, 4), "_seg": seg}]
    word_dur = (end - start - gap * (len(tokens) - 1)) / len(tokens)
    assert word_dur > 0.05
    words: list[dict[str, Any]] = []
    cur = start
    for idx, tok in enumerate(tokens):
        w_start = round(start, 4) if idx == 0 else round(cur, 4)
        w_end = round(end, 4) if idx == len(tokens) - 1 else round(cur + word_dur, 4)
        words.append({"word": tok, "start": w_start, "end": w_end, "_seg": seg})
        cur += word_dur + gap
    return words


def _run_spoken_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    words: list[dict[str, Any]],
    clips: list[dict[str, Any]],
    *,
    curve: dict[str, Any] | None = None,
    client: _FakeSpokenClient | None = None,
    autoclip_opts: dict[str, Any] | None = None,
    run_tag: str = "stage_run",
) -> dict[str, Any]:
    """Run AutoclipStage.run offline against synthetic transcript words, clips, and curves."""
    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    active_client = client if client is not None else _NeighbourStageClient()
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: active_client)

    media = sub / "source.mp4"
    media.write_bytes(b"")

    word_end = float(words[-1]["end"]) if words else 0.0
    clip_end = max((float(c["end"]) for c in clips), default=0.0)
    duration = max(word_end, clip_end, 45.0) + 15.0

    curves_path = sub / "curves.json"
    if curve is None:
        curves_payload = build_curves(words, duration)
    else:
        curves_payload = _curve_with_arousal(curve)
    curves_path.write_text(json.dumps(curves_payload), encoding="utf-8")

    opts = {
        **DEFAULT_STAGE_OPTS,
        "min_length_s": 4.0,
        "max_length_s": 70.0,
        "length_bucket": "25-45",
        "max_clips": 6,
        "vo": True,
        "brief_text": BRIEF_TEXT,
        "info_card": True,  # HS1: exercises card vs card+vo two-layer share.
        **(autoclip_opts or {}),
    }
    settings_obj = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings_obj.to_json()))

    prior = {
        "ingest": {
            "media_path": str(media),
            "title": "Extended Neighbour Duplicate Pass Test",
            "probe": {"duration_sec": duration, "width": 1280, "height": 720},
        },
        "asr": {
            "mode": "speech",
            "segments": [{"start": 0.0, "end": word_end, "words": copy.deepcopy(words)}],
            "word_count": len(words),
        },
        "diarize": {
            "segments": [
                {"start": 0.0, "end": word_end, "speaker": 0, "words": copy.deepcopy(words)}
            ],
        },
        "events": {"timeline": [], "curves_path": str(curves_path)},
        "candidates": {
            "candidates": [
                {
                    "start": c["start"],
                    "end": c["end"],
                    "curve_score": c["score"],
                    "channel_scores": {},
                }
                for c in clips
            ]
        },
        "score": {"clips": copy.deepcopy(clips)},
    }
    ctx = queue._StageScopedContext(  # noqa: SLF001
        job=job,
        settings=settings_obj,
        progress=lambda *_a: None,
        stage_name="autoclip",
        prior=prior,
    )
    return AutoclipStage().run(ctx)


def _build_neighbour_dup_pass_timeline(
    *,
    b_offset: float = 0.0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build shared spoken timeline for B, A, C, and M on [92.0, 168.0].

    Geometry (for b_offset in {0.0, 0.5}):
    - B: [140.0 + b_offset, 149.0 + b_offset], not extended, two-layer.
    - A: starts 100.0, original end 140.0, extends to 150.0 (covers > 50% of B), two-layer.
    - C: [122.0, 132.0], inside A's original [100.0, 140.0] (> 50% overlap with A, 0% with B),
      one-layer, not extended.
    - M: starts 110.0, original end 122.0, extends to 128.0 (covers 60% of C), two-layer.
    """
    words: list[dict[str, Any]] = []
    words += _fill_calm_speech(92.0, 99.0)

    # A opens at 100.0 with 5.10 s continuous question speech, followed by a 4.90 s silent pause.
    words += _tight_sentence(
        "Did nobody guess the final box before ten thousand dollars vanished?",
        100.0,
        105.10,
    )

    # M opens at 110.0; at [110.0, 122.0] (35% cap 4.20 s) the 6.55 s room-noise stretch
    # cannot be trimmed <= 3.0 s, and shortening before 115.00 lands on a question ('?'),
    # so M extends to the sentence ending at 127.75 (+ 0.25 short tail pad == 128.0 exact).
    words += _tight_sentence(
        "Why did nobody open vault seven before ten thousand vanished?",
        110.0,
        113.60,
    )
    words += _tight_sentence("Why seven?", 114.60, 115.00)
    words += _tight_sentence("Watch.", 121.55, 121.75)

    # C spans [122.0, 132.0] with continuous speech (131.75 + 0.25 short tail pad == 132.0 exact).
    words += _span_sentence(
        "Ten thousand dollars sits inside vault nine right now while every judge watches closely across the studio.",
        122.05,
        127.75,
    )
    words += _span_sentence(
        "Every contestant cheered when the golden lid finally opened wide.",
        128.05,
        131.75,
    )

    # A's original end at 140.0 (139.65 + 0.35 tail pad == 140.0 exact); at 40.0 s (cap 14.00 s)
    # A leaves > 3.0 s wordless after a question, whereas at 50.0 s (cap 17.50 s) all cuts fit.
    words += _span_sentence("Will seven hold?", 132.05, 132.95)
    words += _span_sentence("Watch now.", 139.25, 139.65)

    # B spans [140.0 + b_offset, 149.0 + b_offset]; its sentences end with '?' so A's
    # wordless-gate extension skips them and lands on 'Done.' at 149.65 (+ 0.35 == 150.0 exact).
    b_start = round(140.0 + b_offset, 3)
    b_first_word = 140.05 if b_offset == 0.0 else b_start
    b_q_end = round(148.75 + b_offset, 3)
    words += _span_sentence(
        "Who locked fifty thousand dollars inside vault three tonight?",
        b_first_word,
        round(b_start + 4.20, 3),
    )
    words += _span_sentence(
        "Did the champion risk every bonus prize before midnight?",
        round(b_start + 4.30, 3),
        b_q_end,
    )
    after_b_word_start = round(149.05 + b_offset, 3)
    words += _span_sentence("Done.", after_b_word_start, 149.65)
    words += _fill_calm_speech(155.0, 168.0)

    spans: list[tuple[float, float, float]] = [
        (105.10, 110.00, 0.0),
        (113.60, 114.60, 0.0),
        (115.00, 121.55, AMP_MINUS_25),
        (132.95, 139.25, AMP_MINUS_25),
    ]
    curve = _make_curve(175.0, grid_sec=0.1, default_rms=0.1, spans=spans)
    return words, curve


def _clip_specs(b_offset: float = 0.0) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    """Return {name: (score_clip_dict, llm_plan_override)} ranked B > A > C > M."""
    b_start = round(140.0 + b_offset, 3)
    b_end = round(149.0 + b_offset, 3)
    return {
        "B": (
            _score_clip(b_start, b_end, score=0.96, summary="rank 0 downstream clip B"),
            {
                "sendability": 10,
                "niche_fit": 10,
                "payoff_complete": 10,
                "context_card": "Finals stage round for the big regional prize",
                "card_adds_info": True,
                "vo_line": (
                    "Producers confirmed backstage that three backup keys failed during afternoon rehearsal."
                ),
            },
        ),
        "A": (
            _score_clip(100.0, 140.0, score=0.90, summary="rank 1 extended clip A"),
            {
                "sendability": 10,
                "niche_fit": 9,
                "payoff_complete": 9,
                "context_card": "Regional qualifier taped before a very big crowd",
                "card_adds_info": True,
                "vo_line": (
                    "Archive logs show nobody picked podium seven across four prior seasons."
                ),
            },
        ),
        "C": (
            _score_clip(122.0, 132.0, score=0.65, summary="rank 2 single-layer clip C"),
            {
                "sendability": 5,
                "niche_fit": 5,
                "payoff_complete": 5,
                "context_card": "Winter bracket semifinal bonus round full breakdown",
                "card_adds_info": True,
                "vo_line": "",
            },
        ),
        "M": (
            _score_clip(110.0, 122.0, score=0.50, summary="rank 3 extended clip M"),
            {
                "sendability": 3,
                "niche_fit": 3,
                "payoff_complete": 4,
                "context_card": "Charity opener recorded on a custom studio rig",
                "card_adds_info": True,
                "vo_line": (
                    "Stage crew revealed later that podium four held the spare envelope."
                ),
            },
        ),
    }


def _assert_required_batch_outcome(
    payload: dict[str, Any],
    order_names: tuple[str, ...],
    *,
    b_offset: float,
) -> None:
    """Assert kept={B, M}, A rejected with wordless_mid, C rejected with originality_two_layer_share."""
    idx_of = {name: idx for idx, name in enumerate(order_names)}
    b_idx, a_idx, c_idx, m_idx = (idx_of["B"], idx_of["A"], idx_of["C"], idx_of["M"])
    b_start = round(140.0 + b_offset, 3)
    b_end = round(149.0 + b_offset, 3)

    assert payload["order"] == [b_idx, m_idx]
    assert set(payload["units"].keys()) == {str(b_idx), str(m_idx)}
    assert set(payload["rejected"].keys()) == {str(a_idx), str(c_idx)}

    unit_b = payload["units"][str(b_idx)]
    assert unit_b["start"] == pytest.approx(b_start, abs=1e-6)
    assert unit_b["end"] == pytest.approx(b_end, abs=1e-6)
    assert "wordless_extended_end" not in unit_b
    assert set(unit_b["layer_types"]) == {"card", "vo"}

    unit_m = payload["units"][str(m_idx)]
    assert str(m_idx) not in payload["rejected"]
    assert unit_m["start"] == pytest.approx(110.0, abs=1e-6)
    assert unit_m["end"] == pytest.approx(128.0, abs=1e-6)
    assert unit_m["wordless_extended_end"] == pytest.approx(128.0, abs=1e-6)
    assert set(unit_m["layer_types"]) == {"card", "vo"}
    assert unit_b["prepublish_score"] > unit_m["prepublish_score"]

    rej_a = payload["rejected"][str(a_idx)]
    assert str(a_idx) not in payload["units"]
    assert rej_a["reasons"] == ["wordless_mid"]
    assert "duplicate_moment" not in rej_a["reasons"]
    assert "duplicate_hook" not in rej_a["reasons"]
    assert rej_a["start"] == pytest.approx(100.0, abs=1e-6)
    assert rej_a["end"] == pytest.approx(140.0, abs=1e-6)
    assert "wordless_extended_end" not in rej_a

    rej_c = payload["rejected"][str(c_idx)]
    assert str(c_idx) not in payload["units"]
    assert rej_c["reasons"] == ["originality_two_layer_share"]
    assert "duplicate_moment" not in rej_c["reasons"]
    assert rej_c["start"] == pytest.approx(122.0, abs=1e-6)
    assert rej_c["end"] == pytest.approx(132.0, abs=1e-6)


@pytest.mark.parametrize(
    ("variant", "b_offset"),
    [
        ("exact_orig_end", 0.0),
        ("half_sec_after_orig_end", 0.5),
    ],
)
def test_preconditions_windows_layers_overlaps_and_score_ranking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
    b_offset: float,
) -> None:
    """Verify solo clip windows, extension endpoints, layer counts, overlaps, and B > A > C > M."""
    words, curve = _build_neighbour_dup_pass_timeline(b_offset=b_offset)
    specs = _clip_specs(b_offset=b_offset)
    solo_units: dict[str, dict[str, Any]] = {}

    for name in ("B", "A", "C", "M"):
        clip, override = specs[name]
        out = _run_spoken_stage(
            tmp_path,
            monkeypatch,
            words,
            [clip],
            curve=curve,
            client=_NeighbourStageClient(plan_overrides={0: override}),
            autoclip_opts={"two_layer_share": 0.0, "two_layer_floor_keep": 0},
            run_tag=f"solo_{variant}_{name}",
        )
        assert list(out["units"].keys()) == ["0"]
        solo_units[name] = out["units"]["0"]

    b_start = round(140.0 + b_offset, 3)
    b_end = round(149.0 + b_offset, 3)

    assert solo_units["B"]["start"] == pytest.approx(b_start, abs=1e-6)
    assert solo_units["B"]["end"] == pytest.approx(b_end, abs=1e-6)
    assert "wordless_extended_end" not in solo_units["B"]
    assert set(solo_units["B"]["layer_types"]) == {"card", "vo"}

    assert solo_units["A"]["start"] == pytest.approx(100.0, abs=1e-6)
    assert solo_units["A"]["end"] == pytest.approx(150.0, abs=1e-6)
    assert solo_units["A"]["wordless_extended_end"] == pytest.approx(150.0, abs=1e-6)
    assert set(solo_units["A"]["layer_types"]) == {"card", "vo"}

    assert solo_units["C"]["start"] == pytest.approx(122.0, abs=1e-6)
    assert solo_units["C"]["end"] == pytest.approx(132.0, abs=1e-6)
    assert "wordless_extended_end" not in solo_units["C"]
    assert solo_units["C"]["layer_types"] == ["card"]

    assert solo_units["M"]["start"] == pytest.approx(110.0, abs=1e-6)
    assert solo_units["M"]["end"] == pytest.approx(128.0, abs=1e-6)
    assert solo_units["M"]["wordless_extended_end"] == pytest.approx(128.0, abs=1e-6)
    assert set(solo_units["M"]["layer_types"]) == {"card", "vo"}

    # Score rank strictly B > A > C > M.
    assert (
        solo_units["B"]["prepublish_score"]
        > solo_units["A"]["prepublish_score"]
        > solo_units["C"]["prepublish_score"]
        > solo_units["M"]["prepublish_score"]
    )

    # Overlap preconditions on full windows (HS2: at most 5.0 s shared footage, guard.SHARED_MAX_S).
    _u = lambda s, e: {"segments": [{"start": s, "end": e}]}
    assert guard.shared_s(_u(100.0, 150.0), _u(b_start, b_end)) > guard.SHARED_MAX_S
    assert guard.shared_s(_u(100.0, 140.0), _u(122.0, 132.0)) > guard.SHARED_MAX_S
    assert guard.shared_s(_u(122.0, 132.0), _u(b_start, b_end)) == 0.0
    assert guard.shared_s(_u(110.0, 128.0), _u(122.0, 132.0)) > guard.SHARED_MAX_S


def test_extended_neighbour_stays_in_duplicate_pass_b_at_exact_original_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Variant 1: B=[140.0, 149.0] starts at A's exact original end (140.0).

    Batch [B, A, C, M] with two_layer_share=0.75 and two_layer_floor_keep=0 must keep
    exactly B and M, reject A with wordless_mid, and reject C with originality_two_layer_share.
    """
    words, curve = _build_neighbour_dup_pass_timeline(b_offset=0.0)
    specs = _clip_specs(b_offset=0.0)
    order_names = ("B", "A", "C", "M")
    clips = [specs[name][0] for name in order_names]
    overrides = {idx: specs[name][1] for idx, name in enumerate(order_names)}

    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve=curve,
        client=_NeighbourStageClient(plan_overrides=overrides),
        autoclip_opts={"two_layer_share": 0.75, "two_layer_floor_keep": 0},
        run_tag="batch_exact_orig_end",
    )

    _assert_required_batch_outcome(out, order_names, b_offset=0.0)


def test_extended_neighbour_stays_in_duplicate_pass_b_half_second_after_original_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Variant 2: B=[140.5, 149.5] starts 0.5 s after A's original end (140.0).

    Batch [B, A, C, M] with two_layer_share=0.75 and two_layer_floor_keep=0 must keep
    exactly B and M, reject A with wordless_mid, and reject C with originality_two_layer_share.
    """
    words, curve = _build_neighbour_dup_pass_timeline(b_offset=0.5)
    specs = _clip_specs(b_offset=0.5)
    order_names = ("B", "A", "C", "M")
    clips = [specs[name][0] for name in order_names]
    overrides = {idx: specs[name][1] for idx, name in enumerate(order_names)}

    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve=curve,
        client=_NeighbourStageClient(plan_overrides=overrides),
        autoclip_opts={"two_layer_share": 0.75, "two_layer_floor_keep": 0},
        run_tag="batch_half_sec_after_orig_end",
    )

    _assert_required_batch_outcome(out, order_names, b_offset=0.5)


@pytest.mark.parametrize("b_offset", [0.0, 0.5])
@pytest.mark.parametrize(
    "order_names",
    [
        ("A", "M", "C", "B"),
        ("M", "C", "A", "B"),
    ],
)
def test_extended_neighbour_duplicate_pass_outcome_invariant_to_candidate_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    b_offset: float,
    order_names: tuple[str, ...],
) -> None:
    """Required outcome holds whether candidates arrive in chronological or reversed order."""
    words, curve = _build_neighbour_dup_pass_timeline(b_offset=b_offset)
    specs = _clip_specs(b_offset=b_offset)
    clips = [specs[name][0] for name in order_names]
    overrides = {idx: specs[name][1] for idx, name in enumerate(order_names)}

    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve=curve,
        client=_NeighbourStageClient(plan_overrides=overrides),
        autoclip_opts={"two_layer_share": 0.75, "two_layer_floor_keep": 0},
        run_tag=f"batch_{b_offset}_{''.join(order_names)}",
    )

    _assert_required_batch_outcome(out, order_names, b_offset=b_offset)
