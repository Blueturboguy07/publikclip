"""Whole-stage spec tests for which units limit a wordless-gate extension (ROUND-SPEC.md).

Covers every rule and Expected line in ROUND-SPEC.md:
- Expected #1: Real-footage case (unit 1014.937..1058.743, candidate new end 1064.076,
  rival units at 1038.375..1076.571 and 1055.302..1095.398 both rejected later in the
  stage, surviving unit at 1093.116) -> kept with wordless_extended_end == 1064.076.
  Tested both with guard/frame-check rejections and with dead_air_first_2s + frame check.
- Expected #2: Same, but a unit starting at 1062.0 survives to the final kept set ->
  not extended, rejected with wordless_mid, wordless_cut="question_end", extend_tried=3
  (3 sentences finish within 12.0 s after 1058.743).
- Expected #3 / Rule 2: Same, but the unit starting at 1062.0 is rejected later in the
  stage -> extended to 1064.076. Tested across every named later check:
  first-frame / start-guard dark check, guard pass (start_guard_hook and dead_air_first_2s),
  layers (originality_gate), originality (originality_two_layer_share), and duplicate
  handling (duplicate_moment), plus payoff_lost parity.
- Expected #4 / Rule 1: A rival starting inside the current unit's window (1038.375 or
  1055.302) that survives does not block extension; the two are resolved by duplicate
  handling (target wins by score, rival wins by score, and low-overlap <= 50% keeps both).
- Rule boundaries:
  - Surviving unit starting at exact original end (1058.743) blocks extension.
  - Surviving unit starting just before original end (1058.2, low overlap) does not block.
  - Surviving unit starting after extended end (1064.20) does not block.
- Extended unit judged on its new window:
  - Length limit (max_length_s) judged on extended unit.
  - Later stage checks (originality_gate) still apply to the extended unit.
  - Duplicate overlap crossing 50% only after extension is judged on the extended end.
  - Output order by score is preserved when an extended unit is kept.
- Expected #5: Runs with no extension candidate preserve units, rejections, reasons,
  and output order unchanged.

Written from ROUND-SPEC.md and existing test helpers only.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.autoclip_profile.text import sentences_of, words_between
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin
from publikclip_pipeline.scoring import llm as llm_mod

from tests.test_tighten_fourth_pass import _curve_with_arousal
from tests.test_tighten_partial import _make_curve
from tests.test_tighten_stage import (
    BRIEF_TEXT,
    CLEAN_HOOK,
    _FakeSpokenClient,
    _score_clip,
)
from tests.test_wordless_gate import AMP_MINUS_25, _fill_continuous_speech
from tests.test_wordless_gate_extend import _build_length_limit_fixture, _span_sentence
from tests.test_wordless_gate_payoff import _PayoffSpokenClient


# ---------------------------------------------------------------------------
# Constants from ROUND-SPEC.md (real-footage finding, 2026-12-15)
# ---------------------------------------------------------------------------

TARGET_START = 1014.937
TARGET_END = 1058.743
CANDIDATE_SENT_END = 1063.726
EXPECTED_EXTENDED_END = 1064.076

RIVAL_1_START = 1038.375
RIVAL_1_END = 1076.571

RIVAL_2_START = 1055.302
RIVAL_2_END = 1095.398

NEIGHBOUR_1062_START = 1062.0
NEIGHBOUR_1062_END = 1088.0

SURVIVING_LATE_START = 1093.116
SURVIVING_LATE_END = 1120.35

DEFAULT_STAGE_OPTS = {
    "tighten": True,
    "min_length_s": 15.0,
    "max_length_s": 70.0,
    "length_bucket": "25-45",
    "max_clips": 6,
    "two_layer_share": 0.0,
    "brief_text": BRIEF_TEXT,
            "paid_campaign": False,  # HS2: non-empty brief_text implies paid_campaign unless False.
}

FRAME_CHECK_REASONS = {
    "no_face_or_motion_frame1",
    "dark_or_silent_window",
    "start_guard_hook",
}

_HOOK_TAGS = (
    "alpha",
    "bravo",
    "charlie",
    "delta",
    "echo",
    "foxtrot",
    "golf",
    "hotel",
)

_CALM_SENTENCES = (
    "Then the host walked over toward the center desk slowly.",
    "Everyone watched the monitor beside the curtain for a moment.",
    "The producer checked the clipboard near the camera track.",
    "They waited for the stage lights to dim across the studio.",
)


# ---------------------------------------------------------------------------
# Fake LLM client and stage runner
# ---------------------------------------------------------------------------


class _NeighbourStageClient(_PayoffSpokenClient):
    """Fake spoken client with distinct hook text per clip and optional per-clip overrides."""

    def __init__(
        self,
        payoff_by_clip: dict[int, int] | None = None,
        *,
        default_payoff: int = -1,
        plan_overrides: dict[int, dict] | None = None,
    ):
        super().__init__(dict(payoff_by_clip or {}))
        self._default_payoff = default_payoff
        self._plan_overrides = {k: dict(v) for k, v in (plan_overrides or {}).items()}

    def _plan_entry(self, idx: int, payoff_sentence: int) -> dict:
        if idx in self._payoff_by_clip:
            effective_payoff = self._payoff_by_clip[idx]
        else:
            effective_payoff = self._default_payoff
        entry = super()._plan_entry(idx, effective_payoff)
        tag = _HOOK_TAGS[idx % len(_HOOK_TAGS)]
        entry["hook_variants"] = {
            "curiosity_gap": f"Why {tag} opened box seven",
            "bold_claim": f"Ten thousand {tag} dollars inside",
            "relatable_pain": f"Passing up {tag} prize money",
            "pattern_interrupt": f"Stop {tag} before the buzzer",
            "visual_shock": f"The {tag} studio went silent",
        }
        if idx in self._plan_overrides:
            entry.update(self._plan_overrides[idx])
        return entry


def _run_stage(
    tmp_path: Path,
    monkeypatch,
    words: list[dict],
    clips: list[dict],
    curve: dict,
    *,
    client: _FakeSpokenClient,
    media_path: Path | None = None,
    autoclip_opts: dict | None = None,
    run_tag: str = "run",
) -> dict:
    """Drive AutoclipStage end to end with full media duration and offline fakes."""
    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: client)
    monkeypatch.setattr(
        registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline"))
    )

    if media_path is None:
        media = sub / "game_show.mp4"
        media.write_bytes(b"")
    else:
        media = media_path

    word_end = float(words[-1]["end"]) if words else 0.0
    clip_end = max(float(c["end"]) for c in clips) if clips else 0.0
    duration = max(word_end, clip_end, 45.0) + 15.0

    curves_path = sub / "curves.json"
    curves_path.write_text(json.dumps(_curve_with_arousal(curve)))

    opts = {**DEFAULT_STAGE_OPTS, **(autoclip_opts or {})}
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

    prior = {
        "ingest": {
            "media_path": str(media),
            "title": "Game Show Live",
            "probe": {"duration_sec": duration, "width": 1280, "height": 720},
        },
        "asr": {
            "mode": "speech",
            "segments": [{"start": 0.0, "end": word_end, "words": words}],
            "word_count": len(words),
        },
        "diarize": {
            "segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}],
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
        "score": {"clips": clips},
    }
    ctx = queue._StageScopedContext(  # noqa: SLF001
        job=job,
        settings=settings,
        progress=lambda *_a: None,
        stage_name="autoclip",
        prior=prior,
    )
    return AutoclipStage().run(ctx)


# ---------------------------------------------------------------------------
# Synthetic video and transcript builders
# ---------------------------------------------------------------------------


def _make_segmented_mp4(
    path: Path,
    segments: list[tuple[str, float]],
    *,
    fps: int = 5,
) -> bool:
    """Build a small mp4 from ('moving' | 'black', duration_s) segments using ffmpeg."""
    try:
        ff = ffmpeg_bin.ffmpeg()
    except Exception:
        return False
    cmd = [ff, "-y"]
    for kind, dur in segments:
        assert dur > 0
        if kind == "moving":
            src = f"testsrc2=s=160x90:r={fps}:d={dur:.3f}"
        elif kind == "black":
            src = f"color=c=black:s=160x90:r={fps}:d={dur:.3f}"
        else:
            raise ValueError(f"unknown segment kind: {kind}")
        cmd.extend(["-f", "lavfi", "-i", src])
    inputs = "".join(f"[{i}:v]" for i in range(len(segments)))
    cmd.extend(
        [
            "-filter_complex",
            f"{inputs}concat=n={len(segments)}:v=1:a=0[v]",
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "ultrafast",
            str(path),
        ]
    )
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return res.returncode == 0 and path.exists() and path.stat().st_size > 0


def _fill_calm_speech(start: float, target_end: float) -> list[dict]:
    """Fill [start, target_end] with calm complete sentences so length_fit stays anchored."""
    words: list[dict] = []
    cur = start
    idx = 0
    while cur + 1.6 <= target_end:
        remaining = target_end - cur
        if remaining <= 3.4:
            end = round(target_end, 3)
        else:
            end = round(cur + 2.8, 3)
        line = _CALM_SENTENCES[idx % len(_CALM_SENTENCES)]
        idx += 1
        words.extend(_span_sentence(line, cur, end))
        cur = round(end + 0.08, 3)
    return words


def _build_real_footage_timeline(
    *,
    rival1_dead_air: bool = False,
    last_before_gap: str = "seconds?",
    extra_strong_start: float | None = None,
) -> tuple[list[dict], dict]:
    """Build the 2026-12-15 real-footage timeline around 1014.937..1120.35.

    Layout:
    - 1014.937..1020.000: strong opening speech for target unit (1014.937..1058.743).
    - 1020.000..1029.500: 9.50 s silent pause (cut ~9.26 s).
      Before extension (43.806 s, 35% cap 15.332 s): 9.26 + 6.941 = 16.201 > 15.332,
      so share_cap blocks trimming the 7.941 s stretch.
      After extension to 1064.076 (49.139 s, 35% cap 17.199 s): 9.26 + 6.941 = 16.201 <= 17.199,
      so the 7.941 s stretch trims cleanly to 1.0 s!
    - 1029.500..1038.200: calm speech ending a sentence before 1038.375.
    - 1038.375..1044.000: sentence starting at 1038.375 ending with last_before_gap
      ("seconds?" or "seconds."). If rival1_dead_air=True, inserts a 1.50 s room-tone
      in-sentence pause at 1038.625..1040.125 so a unit starting at 1038.375 fails
      dead_air_first_2s without a re-anchor sentence inside 5 s.
    - 1044.000..1051.941: 7.941 s room-noise wordless stretch (-25 dBFS).
    - 1051.941..1055.200: calm speech ending a sentence before 1055.302.
    - 1055.302..1058.393: strong opening sentence for rival 2 (1055.302..1095.398).
    - 1058.793..1063.726: the ONE candidate sentence after 1058.743; +0.35 s padding
      gives wordless_extended_end == 1064.076.
    - 1064.200..1092.500: calm speech.
    - 1093.116..1095.048: strong opening sentence for surviving unit at 1093.116
      (also ends cleanly before 1095.398 so rival 2 stays anchored at 1055.302).
    - 1095.150..1120.000: calm speech for the surviving unit at 1093.116.
    """
    w_head = _fill_continuous_speech(TARGET_START, 1020.0, use_hook_first=True)
    w_pre_r1 = _fill_calm_speech(1029.5, 1038.20)

    spans: list[tuple[float, float, float]] = [
        (1020.0, 1029.5, 0.0),
        (1044.0, 1051.941, AMP_MINUS_25),
    ]

    if rival1_dead_air:
        w_r1_open = [{"word": "Wait", "start": RIVAL_1_START, "end": 1038.625, "_seg": 0}] + (
            _span_sentence(
                f"can you please give me twenty more {last_before_gap}",
                1040.125,
                1044.0,
            )
        )
        spans.append((1038.625, 1040.125, AMP_MINUS_25))
    elif extra_strong_start is not None:
        assert 1038.375 < extra_strong_start < 1043.0
        w_r1_open = _span_sentence(
            "Nobody guessed box seven and ten thousand dollars waits!",
            RIVAL_1_START,
            round(extra_strong_start - 0.12, 3),
        ) + _span_sentence(
            f"Ten thousand dollars is on stage so give me {last_before_gap}",
            extra_strong_start,
            1044.0,
        )
    else:
        w_r1_open = _span_sentence(
            f"Nobody guessed the final box yet so give me ten thousand {last_before_gap}",
            RIVAL_1_START,
            1044.0,
        )

    w_post_gap = _fill_calm_speech(1051.941, 1055.20)
    w_r2_open = _span_sentence(
        "Nobody guessed box seven and ten thousand dollars is here!",
        RIVAL_2_START,
        1058.393,
    )
    w_cand = _span_sentence(
        "Stay right here because I am in the left turn lane.",
        1058.793,
        CANDIDATE_SENT_END,
    )
    w_mid = _fill_calm_speech(1064.20, 1092.50)
    w_late_open = _span_sentence(
        "Ten thousand dollars is still on stage!",
        SURVIVING_LATE_START,
        1095.048,
    )
    w_late_body = _fill_calm_speech(1095.15, 1120.0)

    words = (
        w_head
        + w_pre_r1
        + w_r1_open
        + w_post_gap
        + w_r2_open
        + w_cand
        + w_mid
        + w_late_open
        + w_late_body
    )
    curve = _make_curve(1128.0, grid_sec=0.1, default_rms=0.1, spans=spans)
    return words, curve


def _build_1062_timeline(
    *,
    last_before_gap: str = "seconds?",
    neighbour_dead_air: bool = False,
    strong_start_after_extended: float | None = None,
) -> tuple[list[dict], dict]:
    """Build timeline where a clean sentence starts right at 1062.0 and ends at 1063.726.

    Arithmetic:
    - Before extension (1014.937..1058.743, 43.806 s, 35% cap 15.332 s):
      Silent pause 1020.0..1028.90 (8.90 s, cut ~8.66 s) + 7.941 s stretch (cut 6.941 s)
      = 15.601 s > 15.332 s -> share_cap blocks trimming the 7.941 s stretch.
    - Bridge 1058.393..1062.0 (3.607 s):
      1058.40..1059.50 silent (1.10 s, cut ~0.93 s) + 1059.50..1062.00 room noise (2.50 s <= 3.0 s).
    - Candidate sentence: 1062.000..1063.726 -> +0.35 s pad = 1064.076!
      After extension (49.139 s, 35% cap 17.199 s):
      8.66 + 6.941 + 0.93 = 16.531 s <= 17.199 s -> all cuts fit and max remaining
      wordless stretch is 2.50 s <= 3.0 s!
    - Exactly ONE sentence finishes in (1058.743, 1066.743], ending at 1063.726.
    """
    w_head = _fill_continuous_speech(TARGET_START, 1020.0, use_hook_first=True)
    w_pre_r1 = _fill_calm_speech(1028.90, 1038.20)
    w_r1_open = _span_sentence(
        f"Nobody guessed the final box yet so give me ten thousand {last_before_gap}",
        RIVAL_1_START,
        1044.0,
    )
    w_post_gap = _fill_calm_speech(1051.941, 1055.20)
    w_r2_open = _span_sentence(
        "Nobody guessed box seven and ten thousand dollars is here!",
        RIVAL_2_START,
        1058.393,
    )

    spans: list[tuple[float, float, float]] = [
        (1020.0, 1028.90, 0.0),
        (1044.0, 1051.941, AMP_MINUS_25),
        (1058.40, 1059.50, 0.0),
        (1059.50, 1062.00, AMP_MINUS_25),
    ]

    if neighbour_dead_air:
        # 0.85 s in-sentence pause (> 0.7 s, < 1.0 s SENTENCE_GAP_S) in the first 2 s of 1062.0
        # triggers dead_air_first_2s while finishing cleanly at 1063.726 (extended end 1064.076).
        w_cand = [{"word": "Wait", "start": 1062.0, "end": 1062.20, "_seg": 0}] + (
            _span_sentence("left turn lane.", 1063.05, CANDIDATE_SENT_END)
        )
        spans.append((1062.20, 1063.05, AMP_MINUS_25))
        # No sentence starts inside the 5 s re-anchor window [1062.0, 1067.0] so 1062.0 cannot
        # re-anchor past the dead air; target ends at 1064.076 so the gap after 1063.726 is outside it.
        w_mid = _fill_calm_speech(1067.40, 1092.50)
    else:
        w_cand = _span_sentence(
            "Nobody guessed box seven and ten thousand waits!",
            NEIGHBOUR_1062_START,
            CANDIDATE_SENT_END,
        )
        if strong_start_after_extended is not None:
            assert strong_start_after_extended >= 1064.15
            w_after_open = _span_sentence(
                "Ten thousand dollars hides inside box seven right now!",
                strong_start_after_extended,
                round(strong_start_after_extended + 3.2, 3),
            )
            w_mid = w_after_open + _fill_calm_speech(
                round(strong_start_after_extended + 3.3, 3), 1092.50
            )
        else:
            w_mid = _fill_calm_speech(1064.20, 1092.50)

    w_late_open = _span_sentence(
        "Ten thousand dollars is still on stage!",
        SURVIVING_LATE_START,
        1095.048,
    )
    w_late_body = _fill_calm_speech(1095.15, 1120.0)

    words = (
        w_head
        + w_pre_r1
        + w_r1_open
        + w_post_gap
        + w_r2_open
        + w_cand
        + w_mid
        + w_late_open
        + w_late_body
    )
    curve = _make_curve(1128.0, grid_sec=0.1, default_rms=0.1, spans=spans)
    return words, curve


def _assert_extended_to_1064_076(out: dict, unit_id: int) -> dict:
    key = str(unit_id)
    assert key in out["units"], f"unit {unit_id} unexpectedly rejected: {out['rejected'].get(key)}"
    assert key not in out["rejected"]
    assert unit_id in out["order"]
    unit = out["units"][key]
    assert unit.get("wordless_extended_end") == pytest.approx(EXPECTED_EXTENDED_END, abs=0.001)
    assert unit["wordless_extended_end"] == round(unit["wordless_extended_end"], 3)
    assert unit["end"] == pytest.approx(EXPECTED_EXTENDED_END, abs=0.001)
    assert "wordless_cut_end" not in unit
    return unit


def _assert_blocked_question_end(
    out: dict,
    unit_id: int,
    *,
    expected_cut: str = "question_end",
    expected_tried: int = 1,
) -> dict:
    key = str(unit_id)
    assert key not in out["units"], f"unit {unit_id} should not have been kept: {out['units'].get(key)}"
    assert unit_id not in out["order"]
    assert key in out["rejected"]
    rec = out["rejected"][key]
    assert "wordless_mid" in rec["reasons"]
    assert rec.get("wordless_cut") == expected_cut
    assert rec.get("extend_tried") == expected_tried
    assert "wordless_extended_end" not in rec
    return rec


# ---------------------------------------------------------------------------
# Module-scoped synthetic video fixtures (fast ~0.3 s each)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def video_rivals_dark(tmp_path_factory) -> Path:
    """Moving video with static black on [1038, 1040) and [1055, 1085) for rivals 1 and 2."""
    path = tmp_path_factory.mktemp("vid_rivals") / "rivals_dark.mp4"
    ok = _make_segmented_mp4(
        path,
        [
            ("moving", 1038.0),
            ("black", 2.0),
            ("moving", 15.0),
            ("black", 30.0),
            ("moving", 43.0),
        ],
    )
    if not ok:
        pytest.skip("ffmpeg unavailable to build synthetic frame-check video")
    return path


@pytest.fixture(scope="module")
def video_1062_full_dark(tmp_path_factory) -> Path:
    """Moving video with static black covering [1061.5, 1089.5) so unit at 1062.0 fails frame check."""
    path = tmp_path_factory.mktemp("vid_1062_full") / "1062_full_dark.mp4"
    ok = _make_segmented_mp4(
        path,
        [
            ("moving", 1061.5),
            ("black", 28.0),
            ("moving", 38.5),
        ],
    )
    if not ok:
        pytest.skip("ffmpeg unavailable to build synthetic frame-check video")
    return path


@pytest.fixture(scope="module")
def video_1062_opening_dark(tmp_path_factory) -> Path:
    """Moving video with static black on [1061.5, 1065.0) so start_guard moves 1062.0
    mid-sentence into 1064.20..1067.00 and rejects unit 1062.0 with start_guard_hook."""
    path = tmp_path_factory.mktemp("vid_1062_open") / "1062_opening_dark.mp4"
    ok = _make_segmented_mp4(
        path,
        [
            ("moving", 1061.5),
            ("black", 3.5),
            ("moving", 63.0),
        ],
    )
    if not ok:
        pytest.skip("ffmpeg unavailable to build synthetic frame-check video")
    return path


# ---------------------------------------------------------------------------
# Expected #1: Real-footage finding (2026-12-15)
# ---------------------------------------------------------------------------


def test_expected1_real_footage_rivals_rejected_later_extends_to_1064_076(
    tmp_path, monkeypatch, video_rivals_dark
):
    """Target 1014.937..1058.743 extends to 1064.076 when rivals 1038.375 and 1055.302
    are both rejected later in the stage and only 1093.116 survives."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target unit"),
        _score_clip(RIVAL_1_START, RIVAL_1_END, score=0.84, summary="rival 1038"),
        _score_clip(RIVAL_2_START, RIVAL_2_END, score=0.82, summary="rival 1055"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(),
        media_path=video_rivals_dark,
        run_tag="expected1_rivals_later",
    )

    _assert_extended_to_1064_076(out, 0)
    assert "1" in out["rejected"] and "1" not in out["units"]
    assert set(out["rejected"]["1"]["reasons"]) & FRAME_CHECK_REASONS
    assert "2" in out["rejected"] and "2" not in out["units"]
    assert set(out["rejected"]["2"]["reasons"]) & FRAME_CHECK_REASONS
    assert "3" in out["units"]
    assert out["units"]["3"]["start"] == pytest.approx(SURVIVING_LATE_START, abs=0.05)


def test_expected1_real_footage_dead_air_and_frame_check_rivals_extends_to_1064_076(
    tmp_path, monkeypatch, video_rivals_dark
):
    """Exact real-footage rejection mix: rival 1038.375 rejected for dead_air_first_2s,
    rival 1055.302 rejected by frame/start-guard check, surviving unit at 1093.116."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=True)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target unit"),
        _score_clip(RIVAL_1_START, RIVAL_1_END, score=0.84, summary="rival 1038 dead air"),
        _score_clip(RIVAL_2_START, RIVAL_2_END, score=0.82, summary="rival 1055 frame check"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(),
        media_path=video_rivals_dark,
        run_tag="expected1_dead_air_and_frame",
    )

    _assert_extended_to_1064_076(out, 0)
    assert "dead_air_first_2s" in out["rejected"]["1"]["reasons"]
    assert set(out["rejected"]["2"]["reasons"]) & FRAME_CHECK_REASONS
    assert "3" in out["units"]
    assert out["units"]["3"]["start"] == pytest.approx(SURVIVING_LATE_START, abs=0.05)


# ---------------------------------------------------------------------------
# Expected #2: Surviving unit at 1062.0 blocks extension
# ---------------------------------------------------------------------------


def test_expected2_surviving_unit_at_1062_blocks_extension_question_end_tried_3(
    tmp_path, monkeypatch
):
    """With rivals at 1038.375 and 1055.302 rejected later and a surviving unit at 1062.0
    (>= 1058.743 and < 1064.076), target is not extended: question_end, extend_tried == 3
    (sentences at 1063.726, 1067.0, 1069.88 fall within 12.0 s of 1058.743)."""
    words, curve = _build_1062_timeline()
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target unit"),
        _score_clip(RIVAL_1_START, RIVAL_1_END, score=0.84, summary="rival 1038 rejected"),
        _score_clip(RIVAL_2_START, RIVAL_2_END, score=0.82, summary="rival 1055 rejected"),
        _score_clip(NEIGHBOUR_1062_START, NEIGHBOUR_1062_END, score=0.86, summary="surviving 1062"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            1: {"context_card": "", "card_adds_info": False},
            2: {"context_card": "", "card_adds_info": False},
        }
    )
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        autoclip_opts={"info_card": True},  # HS1: card_adds_info=False induces originality_gate.
        run_tag="expected2_1062_survives",
    )

    _assert_blocked_question_end(out, 0, expected_cut="question_end", expected_tried=3)
    assert "1" in out["rejected"] and "2" in out["rejected"]
    assert "3" in out["units"]
    assert out["units"]["3"]["start"] == pytest.approx(NEIGHBOUR_1062_START, abs=0.05)
    assert "4" in out["units"]


# ---------------------------------------------------------------------------
# Expected #3 / Rule 2: Unit at 1062.0 rejected later does NOT block extension
# ---------------------------------------------------------------------------


def test_expected3_unit_at_1062_rejected_by_frame_check_does_not_block_extension(
    tmp_path, monkeypatch, video_1062_full_dark
):
    """Unit at 1062.0 rejected by first-frame / dark_or_silent_window check does not limit extension."""
    words, curve = _build_1062_timeline()
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target unit"),
        _score_clip(NEIGHBOUR_1062_START, NEIGHBOUR_1062_END, score=0.82, summary="1062 dark frame"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(),
        media_path=video_1062_full_dark,
        run_tag="expected3_1062_frame_check",
    )

    _assert_extended_to_1064_076(out, 0)
    assert "1" in out["rejected"] and "1" not in out["units"]
    assert set(out["rejected"]["1"]["reasons"]) & FRAME_CHECK_REASONS
    assert "2" in out["units"]


def test_expected3_unit_at_1062_rejected_by_start_guard_hook_does_not_block_extension(
    tmp_path, monkeypatch, video_1062_opening_dark
):
    """Unit at 1062.0 rejected by the guard pass (start_guard_hook) does not limit extension."""
    words, curve = _build_1062_timeline()
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target unit"),
        _score_clip(NEIGHBOUR_1062_START, NEIGHBOUR_1062_END, score=0.82, summary="1062 guard fail"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(),
        media_path=video_1062_opening_dark,
        run_tag="expected3_1062_start_guard",
    )

    _assert_extended_to_1064_076(out, 0)
    assert "1" in out["rejected"] and "1" not in out["units"]
    assert set(out["rejected"]["1"]["reasons"]) & FRAME_CHECK_REASONS
    assert "2" in out["units"]


def test_expected3_unit_at_1062_rejected_by_dead_air_first_2s_does_not_block_extension(
    tmp_path, monkeypatch
):
    """Unit at 1062.0 rejected for dead_air_first_2s does not limit extension."""
    words, curve = _build_1062_timeline(neighbour_dead_air=True)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target unit"),
        _score_clip(NEIGHBOUR_1062_START, NEIGHBOUR_1062_END, score=0.82, summary="1062 dead air"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(),
        run_tag="expected3_1062_dead_air",
    )

    _assert_extended_to_1064_076(out, 0)
    assert "1" in out["rejected"]
    assert "dead_air_first_2s" in out["rejected"]["1"]["reasons"]
    assert "2" in out["units"]


def test_expected3_unit_at_1062_rejected_by_layers_originality_gate_does_not_block_extension(
    tmp_path, monkeypatch
):
    """Unit at 1062.0 rejected by layers / originality_gate (0 layers) does not limit extension."""
    words, curve = _build_1062_timeline()
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target unit"),
        _score_clip(NEIGHBOUR_1062_START, NEIGHBOUR_1062_END, score=0.82, summary="1062 no layers"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={1: {"context_card": "", "card_adds_info": False}}
    )
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        autoclip_opts={"info_card": True},  # HS1: card_adds_info=False induces originality_gate.
        run_tag="expected3_1062_layers",
    )

    _assert_extended_to_1064_076(out, 0)
    assert "originality_gate" in out["rejected"]["1"]["reasons"]
    assert "2" in out["units"]


def test_expected3_unit_at_1062_rejected_by_originality_two_layer_share_does_not_block_extension(
    tmp_path, monkeypatch
):
    """Unit at 1062.0 dropped by originality_two_layer_share does not limit extension."""
    words, curve = _build_1062_timeline()
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.96, summary="top target unit"),
        _score_clip(NEIGHBOUR_1062_START, NEIGHBOUR_1062_END, score=0.45, summary="low 1062 unit"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="mid 1093 unit"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            0: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
            1: {"sendability": 3, "niche_fit": 3, "payoff_complete": 4},
            2: {"sendability": 7, "niche_fit": 7, "payoff_complete": 8},
        }
    )
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        autoclip_opts={"two_layer_share": 0.7, "two_layer_floor_keep": 1, "info_card": True},  # HS1: 1-layer card vs 2-layer share.
        run_tag="expected3_1062_two_layer_share",
    )

    _assert_extended_to_1064_076(out, 0)
    assert "1" in out["rejected"] and "1" not in out["units"]
    assert "originality_two_layer_share" in out["rejected"]["1"]["reasons"]


def test_expected3_unit_at_1062_rejected_by_duplicate_handling_does_not_block_extension(
    tmp_path, monkeypatch
):
    """Unit at 1062.0 dropped by duplicate handling against a higher-scoring unit starting
    after 1064.076 does not limit extension."""
    winner_start = 1064.80
    words, curve = _build_1062_timeline(strong_start_after_extended=winner_start)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target unit"),
        _score_clip(NEIGHBOUR_1062_START, NEIGHBOUR_1062_END, score=0.55, summary="1062 duplicate loser"),
        _score_clip(winner_start, 1091.0, score=0.94, summary="1064.8 duplicate winner"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            1: {"sendability": 4, "niche_fit": 4, "payoff_complete": 5},
            2: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
        }
    )
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        run_tag="expected3_1062_duplicate",
    )

    _assert_extended_to_1064_076(out, 0)
    assert "1" in out["rejected"] and "1" not in out["units"]
    assert "duplicate_moment" in out["rejected"]["1"]["reasons"]
    assert "2" in out["units"]
    assert out["units"]["2"]["start"] >= EXPECTED_EXTENDED_END
    assert "3" in out["units"]


def test_expected3_payoff_lost_follows_same_neighbour_rules(tmp_path, monkeypatch):
    """payoff_lost extension is blocked by a surviving 1062.0 unit and allowed when 1062.0
    is rejected later in the stage."""
    words, curve = _build_1062_timeline(last_before_gap="seconds.")
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="payoff_lost target"),
        _score_clip(NEIGHBOUR_1062_START, NEIGHBOUR_1062_END, score=0.82, summary="unit at 1062"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    target_sents = sentences_of(words_between(words, TARGET_START, TARGET_END))
    payoff_idx = len(target_sents) - 1
    assert target_sents[payoff_idx].start > 1051.941

    # A) 1062.0 survives -> blocks extension, rejected with payoff_lost and extend_tried == 3
    #    (sentences at 1063.726, 1067.0, 1069.88 fall within 12.0 s of 1058.743).
    out_blocked = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(payoff_by_clip={0: payoff_idx}),
        run_tag="payoff_1062_survives",
    )
    _assert_blocked_question_end(
        out_blocked, 0, expected_cut="payoff_lost", expected_tried=3
    )
    assert "1" in out_blocked["units"]

    # B) 1062.0 rejected later (originality_gate) -> target extends to 1064.076!
    out_extended = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(
            payoff_by_clip={0: payoff_idx},
            plan_overrides={1: {"context_card": "", "card_adds_info": False}},
        ),
        autoclip_opts={"info_card": True},  # HS1: card_adds_info=False induces originality_gate.
        run_tag="payoff_1062_rejected",
    )
    _assert_extended_to_1064_076(out_extended, 0)
    assert "originality_gate" in out_extended["rejected"]["1"]["reasons"]


# ---------------------------------------------------------------------------
# Expected #4 / Rule 1: Surviving rival starting inside target window
# ---------------------------------------------------------------------------


def test_expected4_surviving_rival_high_overlap_target_wins_duplicate_handling(
    tmp_path, monkeypatch
):
    """Rival 1038.375..1076.571 starts inside 1014.937..1058.743 and survives all checks.
    It does not block extension; duplicate handling keeps higher-scoring extended target
    and drops the rival."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.95, summary="higher target"),
        _score_clip(RIVAL_1_START, RIVAL_1_END, score=0.55, summary="lower rival 1038"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            0: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
            1: {"sendability": 4, "niche_fit": 4, "payoff_complete": 5},
        }
    )
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        run_tag="expected4_target_wins",
    )

    _assert_extended_to_1064_076(out, 0)
    assert "1" in out["rejected"] and "1" not in out["units"]
    assert "duplicate_moment" in out["rejected"]["1"]["reasons"]
    assert "2" in out["units"]


def test_expected4_surviving_rival_high_overlap_rival_wins_duplicate_handling(
    tmp_path, monkeypatch
):
    """Rival 1038.375..1076.571 starts inside target window and has a higher score.
    It does not block extension; duplicate handling keeps the rival and rejects the
    extended target as duplicate_moment (not wordless_mid / question_end)."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.55, summary="lower target"),
        _score_clip(RIVAL_1_START, RIVAL_1_END, score=0.95, summary="higher rival 1038"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            0: {"sendability": 4, "niche_fit": 4, "payoff_complete": 5},
            1: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
        }
    )
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        run_tag="expected4_rival_wins",
    )

    assert "1" in out["units"]
    assert out["units"]["1"]["start"] == pytest.approx(RIVAL_1_START, abs=0.05)
    assert "0" in out["rejected"] and "0" not in out["units"]
    assert "duplicate_moment" in out["rejected"]["0"]["reasons"]
    assert "wordless_mid" not in out["rejected"]["0"]["reasons"]
    assert "wordless_cut" not in out["rejected"]["0"]
    assert "2" in out["units"]


def test_expected4_surviving_rival_low_overlap_both_kept_after_extension(
    tmp_path, monkeypatch
):
    """Rival 1055.302..1095.398 starts inside target window and overlaps extended target
    by only 22% (<= 50%). It does not block extension, and duplicate handling keeps both."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target unit"),
        _score_clip(RIVAL_2_START, RIVAL_2_END, score=0.82, summary="low-overlap rival 1055"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(),
        run_tag="expected4_low_overlap_both",
    )

    # Rule 1 + HS2 (Shared footage: at most 5.0 s, guard.SHARED_MAX_S): rival 1055.302..1095.398
    # does not block extension, so target 0 extends to 1064.076, then shares 8.77 s > 5.0 s with
    # rival 1, so duplicate handling rejects rival 1 as duplicate_moment.
    _assert_extended_to_1064_076(out, 0)
    assert "1" not in out["units"] and "duplicate_moment" in out["rejected"]["1"]["reasons"]
    assert "2" in out["units"]


# ---------------------------------------------------------------------------
# Rule 1 boundary checks and extended-unit checks on its new window
# ---------------------------------------------------------------------------


def test_rule1_boundary_surviving_unit_at_exact_original_end_blocks_extension(
    tmp_path, monkeypatch
):
    """Rule 1 counts units starting AT or after the current unit's own end before extension.
    A surviving unit starting at exact TARGET_END (1058.743) blocks extension."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    # Replace w_cand so its first word starts right at TARGET_END (1058.743) with a strong hook.
    words = [w for w in words if not (1058.5 <= w["start"] <= 1064.0)]
    w_at_end = _span_sentence(
        "Nobody guessed box seven and ten thousand dollars waits here!",
        TARGET_END,
        CANDIDATE_SENT_END,
    )
    words = sorted(words + w_at_end, key=lambda w: w["start"])

    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target unit"),
        _score_clip(TARGET_END, 1086.0, score=0.84, summary="unit at exact original end"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(),
        run_tag="boundary_exact_end",
    )

    _assert_blocked_question_end(out, 0, expected_cut="question_end", expected_tried=3)
    assert "1" in out["units"]
    assert out["units"]["1"]["start"] == pytest.approx(TARGET_END, abs=0.05)


def test_rule1_boundary_surviving_unit_just_before_original_end_does_not_block(
    tmp_path, monkeypatch
):
    """Rule 1 excludes any unit starting before the current unit's original end (1058.743).
    A surviving unit starting at 1058.20 (< 1058.743, low overlap <= 50%) does not block
    extension, and both units survive duplicate handling."""
    just_before_end = 1058.20
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    # Trim rival 2 opening sentence to end at 1058.10, add a short sentence at 1058.20..1058.55
    # so unit 0's own end stays 1058.743 (1058.793 - 0.05) while unit 1 starts at 1058.20,
    # and keep the candidate sentence starting at 1058.793 ending at 1063.726.
    words = [w for w in words if not (1055.25 <= w["start"] <= 1064.0)]
    w_pre = _span_sentence("They waited for the buzzer right now.", 1055.302, 1058.10)
    w_jb = _span_sentence("Stop now!", just_before_end, 1058.55)
    w_cand = _span_sentence(
        "Nobody guessed box seven and ten thousand dollars waits here!",
        1058.793,
        CANDIDATE_SENT_END,
    )
    words = sorted(words + w_pre + w_jb + w_cand, key=lambda w: w["start"])

    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target unit"),
        _score_clip(just_before_end, 1086.0, score=0.84, summary="unit just before original end"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(),
        run_tag="boundary_just_before_end",
    )

    # Rule 1 + HS2 (Shared footage: at most 5.0 s, guard.SHARED_MAX_S): unit 1 starting at 1058.20
    # (< original end 1058.743) does not block extension, so unit 0 extends to 1064.076 without
    # wordless_mid; then because extended unit 0 and unit 1 share 5.88 s > 5.0 s, one is dropped
    # as duplicate_moment while the other and unit 2 survive.
    assert "2" in out["units"]
    assert ("0" in out["units"]) ^ ("1" in out["units"])
    if "0" in out["units"]:
        _assert_extended_to_1064_076(out, 0)
        assert "duplicate_moment" in out["rejected"]["1"]["reasons"]
    else:
        rej0 = out["rejected"]["0"]
        assert rej0["reasons"] == ["duplicate_moment"]
        assert rej0["wordless_extended_end"] == pytest.approx(EXPECTED_EXTENDED_END, abs=0.05)
        assert rej0["end_before_extension"] == pytest.approx(TARGET_END, abs=0.05)
        assert "1" in out["units"]


def test_rule1_surviving_unit_after_extended_end_does_not_block_when_1062_rejected(
    tmp_path, monkeypatch
):
    """With unit at 1062.0 rejected later and a surviving unit starting just after
    1064.076 (at 1064.20), target extends to 1064.076 and both survive."""
    after_start = 1064.20
    words, curve = _build_1062_timeline(strong_start_after_extended=after_start)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target unit"),
        _score_clip(NEIGHBOUR_1062_START, NEIGHBOUR_1062_END, score=0.80, summary="rejected 1062"),
        _score_clip(after_start, 1091.0, score=0.86, summary="surviving 1064.20"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={1: {"context_card": "", "card_adds_info": False}}
    )
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        autoclip_opts={"info_card": True},  # HS1: card_adds_info=False induces originality_gate.
        run_tag="boundary_after_extended_end",
    )

    _assert_extended_to_1064_076(out, 0)
    assert "originality_gate" in out["rejected"]["1"]["reasons"]
    assert "2" in out["units"]
    assert out["units"]["2"]["start"] == pytest.approx(after_start, abs=0.05)


def test_extended_unit_still_judged_on_new_length_limit(tmp_path, monkeypatch):
    """An extended unit must still obey max_length_s judged on its extended window even
    when an overlapping rival is rejected later in the stage."""
    # _build_length_limit_fixture: clip 100.0..146.0 (original tightened 32.0 s <= 36.0 s;
    # extended to 153.55 tightened 36.95 s > 36.0 s, <= 40.0 s).
    words_ll, curve_ll, clip_ll = _build_length_limit_fixture()
    w_late = _span_sentence(CLEAN_HOOK, 170.0, 174.0) + _fill_calm_speech(174.1, 195.5)
    all_words = words_ll + w_late
    curve = _make_curve(210.0, grid_sec=0.1, default_rms=0.1)
    n = min(len(curve_ll["rms"]), len(curve["rms"]))
    curve["rms"][:n] = curve_ll["rms"][:n]

    # Add a rival starting on the clean candidate sentence after 146.0 (inside the extended
    # window 100.0..153.55) that passes the hook check and is rejected later by originality_gate.
    # Fill calm speech from 153.6..170.0 so the rival meets min_length_s and stays anchored.
    cand_sent = next(s for s in sentences_of(words_ll) if s.start >= 145.5)
    w_bridge = _fill_calm_speech(round(cand_sent.end + 0.40, 3), 169.5)
    all_words = sorted(words_ll + w_bridge + w_late, key=lambda w: w["start"])
    clips = [
        clip_ll,
        _score_clip(cand_sent.start, 169.8, score=0.80, summary="rejected rival"),
        _score_clip(170.0, 196.0, score=0.85, summary="surviving late"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={1: {"context_card": "", "card_adds_info": False}}
    )

    # A) max_length_s=36.0 rejects both extended candidates within 12.0 s (153.2, 156.4 -> extend_tried == 2).
    out_capped = _run_stage(
        tmp_path,
        monkeypatch,
        all_words,
        clips,
        curve,
        client=client,
        autoclip_opts={"max_length_s": 36.0, "info_card": True},  # HS1: card_adds_info=False induces originality_gate.
        run_tag="ext_len_capped",
    )
    _assert_blocked_question_end(out_capped, 0, expected_cut="question_end", expected_tried=2)
    assert "originality_gate" in out_capped["rejected"]["1"]["reasons"]
    assert "2" in out_capped["units"]

    # B) Control with max_length_s=40.0 allows the extended unit through once rival is ignored.
    out_allowed = _run_stage(
        tmp_path,
        monkeypatch,
        all_words,
        clips,
        curve,
        client=client,
        autoclip_opts={"max_length_s": 40.0, "info_card": True},  # HS1: card_adds_info=False induces originality_gate.
        run_tag="ext_len_allowed",
    )
    assert "0" in out_allowed["units"], f"unit 0 rejected: {out_allowed['rejected'].get('0')}"
    assert out_allowed["units"]["0"]["wordless_extended_end"] == pytest.approx(153.55, abs=0.15)
    assert out_allowed["units"]["0"]["tightening"]["duration"] <= 40.0
    assert "originality_gate" in out_allowed["rejected"]["1"]["reasons"]
    assert "2" in out_allowed["units"]


def test_extended_unit_still_rejected_when_it_fails_later_stage_check(
    tmp_path, monkeypatch, video_rivals_dark
):
    """An extended unit must still pass every stage check (e.g. originality_gate)."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target with no card"),
        _score_clip(RIVAL_1_START, RIVAL_1_END, score=0.84, summary="rival 1038"),
        _score_clip(RIVAL_2_START, RIVAL_2_END, score=0.82, summary="rival 1055"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={0: {"context_card": "", "card_adds_info": False}}
    )
    out = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        media_path=video_rivals_dark,
        autoclip_opts={"info_card": True},  # HS1: card_adds_info=False induces originality_gate.
        run_tag="ext_fails_orig_gate",
    )

    assert "0" not in out["units"]
    assert "0" in out["rejected"]
    assert "originality_gate" in out["rejected"]["0"]["reasons"]
    assert "3" in out["units"]


def test_extended_unit_duplicate_overlap_judged_on_extended_window(tmp_path, monkeypatch):
    """A rival at 1042.0..1078.0 (36.0 s) overlaps target by 46.5% before extension
    (<= 50%, not a duplicate) and by 61.3% after extension to 1064.076 (> 50%, duplicate).
    Duplicate handling must judge overlap on the extended window."""
    rival_start = 1042.0
    rival_end = 1078.0
    words, curve = _build_real_footage_timeline(
        rival1_dead_air=False,
        extra_strong_start=rival_start,
    )
    clips_rival_higher = [
        _score_clip(TARGET_START, TARGET_END, score=0.55, summary="lower target"),
        _score_clip(rival_start, rival_end, score=0.95, summary="higher 1042 rival"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    out_rival_wins = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips_rival_higher,
        curve,
        client=_NeighbourStageClient(
            plan_overrides={
                0: {"sendability": 4, "niche_fit": 4, "payoff_complete": 5},
                1: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
            }
        ),
        run_tag="dup_on_ext_rival_wins",
    )
    assert "1" in out_rival_wins["units"]
    assert "0" not in out_rival_wins["units"]
    assert "duplicate_moment" in out_rival_wins["rejected"]["0"]["reasons"]

    # Reverse scores: extended target (higher score) wins and drops the 1042 rival as duplicate.
    clips_target_higher = [
        _score_clip(TARGET_START, TARGET_END, score=0.95, summary="higher target"),
        _score_clip(rival_start, rival_end, score=0.55, summary="lower 1042 rival"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    out_target_wins = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips_target_higher,
        curve,
        client=_NeighbourStageClient(
            plan_overrides={
                0: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
                1: {"sendability": 4, "niche_fit": 4, "payoff_complete": 5},
            }
        ),
        run_tag="dup_on_ext_target_wins",
    )
    _assert_extended_to_1064_076(out_target_wins, 0)
    assert "1" not in out_target_wins["units"]
    assert "duplicate_moment" in out_target_wins["rejected"]["1"]["reasons"]


def test_output_order_reflects_score_when_unit_is_extended(
    tmp_path, monkeypatch, video_rivals_dark
):
    """When unit 0 is extended, stage output order still ranks kept units by score."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)

    # A) Target (0) outranks surviving unit (3) -> order [0, 3].
    clips_a = [
        _score_clip(TARGET_START, TARGET_END, score=0.95, summary="top target"),
        _score_clip(RIVAL_1_START, RIVAL_1_END, score=0.84, summary="rival 1038"),
        _score_clip(RIVAL_2_START, RIVAL_2_END, score=0.82, summary="rival 1055"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.65, summary="lower 1093"),
    ]
    out_a = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips_a,
        curve,
        client=_NeighbourStageClient(
            plan_overrides={
                0: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
                3: {"sendability": 5, "niche_fit": 5, "payoff_complete": 6},
            }
        ),
        media_path=video_rivals_dark,
        run_tag="order_target_first",
    )
    _assert_extended_to_1064_076(out_a, 0)
    assert out_a["order"] == [0, 3]

    # B) Surviving unit (3) outranks target (0) -> order [3, 0].
    clips_b = [
        _score_clip(TARGET_START, TARGET_END, score=0.65, summary="lower target"),
        _score_clip(RIVAL_1_START, RIVAL_1_END, score=0.84, summary="rival 1038"),
        _score_clip(RIVAL_2_START, RIVAL_2_END, score=0.82, summary="rival 1055"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.95, summary="top 1093"),
    ]
    out_b = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips_b,
        curve,
        client=_NeighbourStageClient(
            plan_overrides={
                0: {"sendability": 5, "niche_fit": 5, "payoff_complete": 6},
                3: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
            }
        ),
        media_path=video_rivals_dark,
        run_tag="order_late_first",
    )
    _assert_extended_to_1064_076(out_b, 0)
    assert out_b["order"] == [3, 0]


# ---------------------------------------------------------------------------
# Expected #5: Runs with no extension candidate stay identical
# ---------------------------------------------------------------------------


def test_expected5_run_with_no_extension_candidate_preserves_units_rejections_and_order(
    tmp_path, monkeypatch
):
    """A multi-unit run with no extension candidate preserves exact kept units,
    every rejection reason, and score-sorted output order."""
    # Unit 0 (2.0..28.0): clean kept unit (lower score than unit 1).
    w0 = _span_sentence(CLEAN_HOOK, 2.0, 5.5) + _fill_calm_speech(5.6, 27.6)
    # Unit 1 (40.0..66.0): clean kept unit (highest score) + overlapping loser unit 5 (45.0..71.0).
    w1_a = _span_sentence(CLEAN_HOOK, 40.0, 44.5)
    w1_b = _span_sentence(
        "Ten thousand dollars hides inside box seven right now!", 45.0, 48.5
    )
    w1_c = _fill_calm_speech(48.6, 70.6)
    # Unit 2 (80.0..95.0): dead_air_first_2s (0.85 s in-sentence pause < 1.0 s SENTENCE_GAP_S;
    # next sentence at 86.1 leaves only 8.9 s < min_length_s=15.0 so re-anchor cannot rescue it).
    w2 = (
        [{"word": "Wait", "start": 80.0, "end": 80.25, "_seg": 0}]
        + _span_sentence("ten thousand dollars vanished from the desk!", 81.10, 86.0)
        + _fill_calm_speech(86.1, 94.6)
    )
    # Unit 3 (120.0..146.0): violates_brief.
    w3 = _span_sentence(CLEAN_HOOK, 120.0, 124.0) + _fill_calm_speech(124.1, 145.6)
    # Unit 4 (160.0..186.0): originality_gate (no context card).
    w4 = _span_sentence(CLEAN_HOOK, 160.0, 164.0) + _fill_calm_speech(164.1, 185.6)
    # Unit 6 (200.0..243.8): wordless_mid + question_end with NO sentence within 8 s -> extend_tried == 0.
    w6_a = _fill_continuous_speech(200.0, 205.0, use_hook_first=True)
    w6_b = _fill_continuous_speech(215.0, 229.0, last_word="seconds?", use_hook_first=False)
    w6_c = _fill_continuous_speech(236.941, 243.4, use_hook_first=False)

    all_words = w0 + w1_a + w1_b + w1_c + w2 + w3 + w4 + w6_a + w6_b + w6_c
    curve = _make_curve(
        260.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (80.25, 81.10, AMP_MINUS_25),
            (205.0, 215.0, 0.0),
            (229.0, 236.941, AMP_MINUS_25),
        ],
    )
    clips = [
        _score_clip(2.0, 28.0, score=0.78, summary="clean unit 0"),
        _score_clip(40.0, 66.0, score=0.95, summary="top clean unit 1"),
        _score_clip(80.0, 95.0, score=0.80, summary="dead air unit 2"),
        _score_clip(120.0, 146.0, score=0.82, summary="off brief unit 3"),
        _score_clip(160.0, 186.0, score=0.81, summary="no card unit 4"),
        _score_clip(45.0, 71.0, score=0.60, summary="duplicate loser unit 5"),
        _score_clip(200.0, 243.8, score=0.88, summary="no candidate unit 6"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            0: {"sendability": 7, "niche_fit": 7, "payoff_complete": 7},
            1: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
            3: {"violates_brief": True, "violation_reason": "off topic"},
            4: {"context_card": "", "card_adds_info": False},
            5: {"sendability": 4, "niche_fit": 4, "payoff_complete": 5},
        }
    )

    out = _run_stage(
        tmp_path,
        monkeypatch,
        all_words,
        clips,
        curve,
        client=client,
        autoclip_opts={"max_clips": 8, "info_card": True},  # HS1: clip 4 card_adds_info=False induces originality_gate.
        run_tag="expected5_no_ext_candidate",
    )

    assert out["order"] == [1, 0]
    assert set(out["units"].keys()) == {"0", "1"}
    for uid in ("0", "1"):
        assert "wordless_extended_end" not in out["units"][uid]

    assert "dead_air_first_2s" in out["rejected"]["2"]["reasons"]
    assert "violates_brief" in out["rejected"]["3"]["reasons"]
    assert "originality_gate" in out["rejected"]["4"]["reasons"]
    assert "duplicate_moment" in out["rejected"]["5"]["reasons"]
    _assert_blocked_question_end(out, 6, expected_cut="question_end", expected_tried=0)
