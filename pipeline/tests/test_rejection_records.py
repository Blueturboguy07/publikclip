"""Whole-stage spec tests for rejection records in autoclip.json (ROUND-SPEC.md).

Covers every rule and Expected line in ROUND-SPEC.md:
- Rule 1: A unit rejected with originality_gate carries card_reject and vo_reject
  in its rejection record (reason string, or null when that layer was not tried or
  not refused). If originality_two_layer_share goes through the same path, its
  card_reject and vo_reject values match the held state as well.
- Rule 2: Any rejection record of a unit extended by the wordless gate before
  rejection carries wordless_extended_end (3 decimals), end_before_extension
  (3 decimals), and end set to the extended end that later checks judged. Units
  never extended (including shortened units and failed extension attempts) get
  neither field and keep their original end.
- Rule 3: Kept units' records are unchanged.
- Expected #1: Extended unit (1014.937..1058.743 -> 1064.076) whose card is
  refused and which has no other layer: reasons ["originality_gate"], end 1064.076,
  end_before_extension 1058.743, wordless_extended_end 1064.076, card_reject the
  refusal reason, vo_reject as held.
- Expected #2: Never-extended unit rejected with originality_gate: card_reject and
  vo_reject present, no extension fields, end as today.
- Expected #3: Extended unit rejected later for another reason (first-frame dark
  check, first-frame start_guard_hook, duplicate_moment, originality_two_layer_share):
  extension fields present, no card_reject requirement.
- Expected #4: A run with no rejections of these kinds gives byte-identical records
  to today.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.autoclip_profile.text import sentences_of, words_between
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin
from publikclip_pipeline.scoring import llm as llm_mod

from tests.test_storyline_edits_record import _FixedStage, _clean_moment
from tests.test_tighten_fourth_pass import _curve_with_arousal
from tests.test_tighten_partial import _make_curve
from tests.test_tighten_stage import (
    CLEAN_HOOK,
    SECOND_FOLLOW,
    SECOND_HOOK,
    SECOND_THIRD,
    _score_clip,
)
from tests.test_wordless_gate import AMP_MINUS_25, _fill_continuous_speech
from tests.test_wordless_gate_extend import _span_sentence
from tests.test_wordless_gate_extend_neighbours import (
    DEFAULT_STAGE_OPTS,
    EXPECTED_EXTENDED_END,
    FRAME_CHECK_REASONS,
    NEIGHBOUR_1062_END,
    NEIGHBOUR_1062_START,
    RIVAL_1_END,
    RIVAL_1_START,
    RIVAL_2_END,
    RIVAL_2_START,
    SURVIVING_LATE_END,
    SURVIVING_LATE_START,
    TARGET_END,
    TARGET_START,
    _NeighbourStageClient,
    _build_1062_timeline,
    _build_real_footage_timeline,
    _fill_calm_speech,
    _make_segmented_mp4,
)


# A card with a number nobody says: refused by CARD8. These tests used CLEAN_HOOK, a card that only repeats the audio,
# which CARD11 now accepts.
REFUSED_CARD = "Somebody walks away with 999 dollars tonight"
REFUSED_WHY = "number_not_in_clip"

# ---------------------------------------------------------------------------
# Baselines from current code for unchanged-behaviour byte-identity tests
# ---------------------------------------------------------------------------

EXPECTED_EXP4_REJECTED_JSON = (
    '{"2": {"reasons": ["dead_air_first_2s"], "start": 80.0, "end": 95.0, '
    '"hook": {"start": 80.0, "end": 95.0, "first_word_offset": 0.0, "trimmed": [], '
    '"rejected": true, "reasons": ["dead_air_first_2s"], '
    '"features": {"claim": 0.0, "question": 0.0, "number_or_money": 1.0, '
    '"conflict_or_stakes": 0.0, "reveal": 0.0, "outburst": 0.0}, '
    '"feature_score": 1.0, "needs_context": false, "dead_air_s": 0.85, '
    '"reanchored": false, "reanchor_skips": [{"start": 86.1, "why": "too_short"}, '
    '{"start": 88.98, "why": "too_short"}, {"start": 91.86, "why": "too_short"}], '
    '"opening_tightened": false, "wordless_opening_s": 0.85, "opening_cuts": 0}}, '
    '"3": {"reasons": ["violates_brief"], "start": 120.0, "end": 146.0, "detail": "off topic"}, '
    '"5": {"reasons": ["wordless_mid"], "start": 200.0, "end": 243.75, '
    '"wordless_s": 7.941, "wordless_cut": "question_end", "extend_tried": 0}, '
    '"4": {"reasons": ["duplicate_moment"], "start": 45.0, "end": 71.0, "duplicate_of": 1}}'
)
EXPECTED_EXP4_UNITS_SHA256 = (
    "2a7ca0118e3d1c9ebea6df97ff5f04ac6513149378abef614d1be776a64c617e"
)
EXPECTED_EXP4_FULL_SHA256 = (
    "6b8a61daffdf3c898d0518f5dc76eb0fe6fdc228c533ed7a12b468778818377e"
)

EXPECTED_RULE3_UNITS_SHA256 = (
    "7a66f0291a38e9f928cfc3c7ac0b4e6e26f57ca0119c78ff2fc42c1f18733327"
)
EXPECTED_RULE3_FULL_SHA256 = (
    "122086975d7822ed4204c409213f7ffcc0641ad43c95519633d6c4cd84db2e9e"
)

# The hashes above are from before the card rules (docs/INVARIANTS.md, CARD1 to CARD5). Then the card of every kept
# clip here was recorded on [0.0, 2.5) under the hook on [0.0, 2.4). By CARD1 it now starts at the hook's end, 2.4,
# keeps its length of 2.5 - 0.0 = 2.5 s and ends at min(2.4 + 2.5, T) = 4.9, since every clip here is over 25 s long.
HOOK_TIMES = (0.0, 2.4)
CARD_TIMES_BEFORE_THE_RULES = (0.0, 2.5)
CARD_TIMES = (2.4, 4.9)

# The hashes are also from before CARD6 to CARD13. The fake's card stated a number nobody says ("round five"), so it has
# new words, and a kept plan now holds the card's proof (CARD7).
CARD_TEXT_NOW = "Live studio finals tonight, a big bonus prize round"
CARD_TEXT_BEFORE_THE_RULES = "Live studio finals in Los Angeles, round five bonus prize"
OTHER_CARD_TEXT = "Chicago regional qualifier jackpot stage"   # the fake's other card, unchanged


def _with_card_times_before_the_rules(
    payload: dict, added_ratio: dict[str, float], words: list[dict], calls_before: int
) -> dict:
    """A copy of the record with only the start and end of each card, and of its layer, set back.

    First the card is held against the rules, exactly. The card keeps its length, so it still counts (CARD2) and adds
    2.5 s; `added_ratio` is 2.5 / T by unit. Whatever else has changed stays in the copy, so it breaks the old hash.
    """
    before = copy.deepcopy(payload)
    # CARD13: one call more than before, for the cards of the clips that were cut after planning.
    assert before["llm_calls"] == calls_before + 1
    before["llm_calls"] = calls_before
    assert set(before["units"]) == set(added_ratio)
    for name, unit in before["units"].items():
        assert unit["duration"] > CARD_TIMES[1], "the card would be cut at the end of the clip"
        assert (unit["hook_overlay"]["start"], unit["hook_overlay"]["end"]) == HOOK_TIMES
        (layer,) = [l for l in unit["layers"] if l["type"] == "card"]
        assert json.dumps([unit["card"]["start"], unit["card"]["end"]]) == json.dumps(CARD_TIMES)
        assert json.dumps([layer["start_s"], layer["end_s"]]) == json.dumps(CARD_TIMES)
        assert unit["layer_types"] == ["card"]
        assert (unit["added_value_seconds"], unit["added_value_ratio"]) == (2.5, added_ratio[name])
        said_text = CARD_TEXT_NOW if unit["index"] % 2 == 0 else OTHER_CARD_TEXT
        assert unit["card"]["text"] == layer["text"] == unit["plan"]["context_card"] == said_text
        proof = unit["plan"].pop("card_proof")
        assert len(proof.split()) >= 3 and proof in " ".join(word["word"] for word in words)
        if said_text == CARD_TEXT_NOW:
            unit["card"]["text"] = layer["text"] = unit["plan"]["context_card"] = CARD_TEXT_BEFORE_THE_RULES
        unit["card"]["start"], unit["card"]["end"] = CARD_TIMES_BEFORE_THE_RULES
        layer["start_s"], layer["end_s"] = CARD_TIMES_BEFORE_THE_RULES
        # HS2: _score now runs before _layers so headlines are written best-first; restore pre-HS2 key order.
        score_keys = ("prepublish_score", "score_parts", "base_score", "best_platform")
        saved_score = {k: unit.pop(k) for k in score_keys if k in unit}
        rebuilt_unit = {}
        for k, v in unit.items():
            rebuilt_unit[k] = v
            if k == "loop":
                rebuilt_unit.update(saved_score)
        before["units"][name] = rebuilt_unit
    # HS1/HS2/HS13: verify house-style option defaults and restore pre-HS1 options + fingerprint for SHA check.
    opts = before["options"]
    assert before["options_fingerprint"] == hashlib.sha1(
        json.dumps(opts, sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]
    assert opts.pop("info_card") is True
    assert opts.pop("source_channel") == ""
    assert opts.pop("headline_optional") is False
    assert opts.pop("paid_campaign", False) is False
    assert opts["keyword_callouts"] is False
    assert opts["progress_bar"] is False
    opts["keyword_callouts"] = True
    opts["progress_bar"] = True
    before["options_fingerprint"] = hashlib.sha1(
        json.dumps(opts, sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]
    return before


# ---------------------------------------------------------------------------
# Whole-stage runner writing autoclip.json through queue.run_stages
# ---------------------------------------------------------------------------


class _StorylineEditsClient(_NeighbourStageClient):
    """Fake spoken client that also supplies storyline edits."""

    def __init__(
        self,
        edits: list[dict],
        *,
        plan_overrides: dict[int, dict] | None = None,
    ):
        super().__init__(plan_overrides=plan_overrides)
        self.edits = list(edits)


def _run_stage_to_disk(
    tmp_path: Path,
    monkeypatch,
    words: list[dict],
    clips: list[dict],
    curve: dict,
    *,
    client: _NeighbourStageClient,
    media_path: Path | None = None,
    autoclip_opts: dict | None = None,
    run_tag: str = "run",
) -> tuple[dict, dict, Path]:
    """Run AutoclipStage through queue.run_stages and return (result, disk_data, json_path).

    Stubs LLM client, model registry downloads, and ffmpeg capability downloads so
    every test is fully offline and restored by monkeypatch after each test.
    """
    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: client)
    monkeypatch.setattr(
        registry,
        "ensure",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    if media_path is None:
        monkeypatch.setattr(ffmpeg_bin, "ensure_capable", lambda progress=None: False)
        media = sub / "game_show.mp4"
        media.write_bytes(b"")
    else:
        monkeypatch.setattr(ffmpeg_bin, "ensure_capable", lambda progress=None: True)
        media = media_path

    word_end = float(words[-1]["end"]) if words else 0.0
    clip_end = max(float(c["end"]) for c in clips) if clips else 0.0
    duration = max(word_end, clip_end, 45.0) + 15.0

    curves_path = sub / "curves.json"
    curves_path.write_text(json.dumps(_curve_with_arousal(curve)), encoding="utf-8")

    # HS1: info_card is off unless requested; these tests verify card_reject / originality_gate records.
    opts = {**DEFAULT_STAGE_OPTS, "info_card": True, **(autoclip_opts or {})}
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

    stages = [
        _FixedStage(
            "ingest",
            {
                "media_path": str(media),
                "title": "Game Show Live",
                "probe": {"duration_sec": duration, "width": 1280, "height": 720},
            },
        ),
        _FixedStage(
            "asr",
            {
                "mode": "speech",
                "segments": [{"start": 0.0, "end": word_end, "words": words}],
                "word_count": len(words),
            },
        ),
        _FixedStage(
            "diarize",
            {
                "segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}],
            },
        ),
        _FixedStage("events", {"timeline": [], "curves_path": str(curves_path)}),
        _FixedStage(
            "candidates",
            {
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
        ),
        _FixedStage("score", {"clips": clips}),
        AutoclipStage(),
    ]
    results = queue.run_stages(job, stages, lambda *_a: None)
    json_path = job.dir / "autoclip.json"
    disk_raw = json.loads(json_path.read_text(encoding="utf-8"))
    disk_data = disk_raw.get("data", disk_raw)
    return results["autoclip"], disk_data, json_path


def _assert_three_decimals(val: object, expected: float, field: str) -> None:
    assert isinstance(val, (int, float)), f"{field} must be numeric, got {val!r}"
    fval = float(val)
    assert fval == round(fval, 3), f"{field}={fval!r} is not rounded to 3 decimals"
    assert fval == pytest.approx(expected, abs=0.001), (
        f"{field}={fval!r}, expected {expected!r}"
    )


def _assert_extension_fields(
    rec: dict,
    *,
    expected_before: float = TARGET_END,
    expected_extended: float = EXPECTED_EXTENDED_END,
) -> None:
    assert "wordless_extended_end" in rec, f"missing wordless_extended_end in {rec!r}"
    assert "end_before_extension" in rec, f"missing end_before_extension in {rec!r}"
    _assert_three_decimals(rec["wordless_extended_end"], expected_extended, "wordless_extended_end")
    _assert_three_decimals(rec["end_before_extension"], expected_before, "end_before_extension")
    _assert_three_decimals(rec["end"], expected_extended, "end")
    assert rec["end"] == rec["wordless_extended_end"]


def _assert_no_extension_fields(rec: dict, *, expected_end: float) -> None:
    assert "wordless_extended_end" not in rec, f"unexpected wordless_extended_end in {rec!r}"
    assert "end_before_extension" not in rec, f"unexpected end_before_extension in {rec!r}"
    assert rec["end"] == pytest.approx(expected_end, abs=0.01)


def _clean_single_unit_timeline(start: float = 2.0, end: float = 28.0) -> tuple[list[dict], dict]:
    words = _span_sentence(CLEAN_HOOK, start, start + 3.5) + _fill_calm_speech(
        start + 3.6, end - 0.4
    )
    curve = _make_curve(end + 25.0, grid_sec=0.1, default_rms=0.1)
    return words, curve


def _build_video_offline(path: Path, segments: list[tuple[str, float]]) -> Path:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ffmpeg_bin, "ensure_capable", lambda progress=None: False)
        ok = _make_segmented_mp4(path, segments)
    if not ok:
        pytest.skip("ffmpeg unavailable to build synthetic frame-check video")
    return path


# ---------------------------------------------------------------------------
# Synthetic video fixtures (module-scoped, built via local ffmpeg)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def video_rivals_dark(tmp_path_factory) -> Path:
    """Moving video with static black on [1038, 1040) and [1055, 1085) for rivals 1 and 2."""
    path = tmp_path_factory.mktemp("vid_rr_rivals") / "rivals_dark.mp4"
    return _build_video_offline(
        path,
        [
            ("moving", 1038.0),
            ("black", 2.0),
            ("moving", 15.0),
            ("black", 30.0),
            ("moving", 43.0),
        ],
    )


@pytest.fixture(scope="module")
def video_target_dark_late_moving(tmp_path_factory) -> Path:
    """Static black over [1014.5, 1066.5) so extended unit 1014.937..1064.076 fails
    dark_or_silent_window while surviving unit at 1093.116 has moving frames."""
    path = tmp_path_factory.mktemp("vid_rr_target_dark") / "target_dark.mp4"
    return _build_video_offline(
        path,
        [
            ("moving", 1014.5),
            ("black", 52.0),
            ("moving", 61.5),
        ],
    )


@pytest.fixture(scope="module")
def video_target_opening_dark(tmp_path_factory) -> Path:
    """Static black over [1014.5, 1018.0) so start_guard shifts into mid-sentence and
    rejects extended unit 1014.937..1064.076 with start_guard_hook."""
    path = tmp_path_factory.mktemp("vid_rr_target_open") / "target_open_dark.mp4"
    return _build_video_offline(
        path,
        [
            ("moving", 1014.5),
            ("black", 3.5),
            ("moving", 110.0),
        ],
    )


# ---------------------------------------------------------------------------
# Expected #1 & Rules 1+2: Extended unit rejected with originality_gate
# ---------------------------------------------------------------------------


def test_expected1_extended_unit_rejected_originality_gate_real_footage(
    tmp_path, monkeypatch, video_rivals_dark
):
    """Real-footage finding (2026-12-15): unit 1014.937..1058.743 extended to 1064.076
    whose card is refused (number_not_in_clip) and which has no VO layer is rejected with
    originality_gate and carries end=1064.076, end_before_extension=1058.743,
    wordless_extended_end=1064.076, card_reject='number_not_in_clip', and vo_reject=None."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target refused card"),
        _score_clip(RIVAL_1_START, RIVAL_1_END, score=0.84, summary="rival 1038"),
        _score_clip(RIVAL_2_START, RIVAL_2_END, score=0.82, summary="rival 1055"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            0: {
                "context_card": REFUSED_CARD,
                "card_adds_info": True,
                "vo_line": "",
            }
        }
    )
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        media_path=video_rivals_dark,
        run_tag="exp1_real_footage",
    )

    for payload in (out, disk):
        assert "0" not in payload["units"]
        assert "0" in payload["rejected"]
        assert "3" in payload["units"]
        rec = payload["rejected"]["0"]
        assert rec["reasons"] == ["originality_gate"]
        assert rec["start"] == pytest.approx(TARGET_START, abs=0.001)
        _assert_extension_fields(
            rec,
            expected_before=TARGET_END,
            expected_extended=EXPECTED_EXTENDED_END,
        )
        assert "card_reject" in rec
        assert rec["card_reject"] == REFUSED_WHY
        assert "vo_reject" in rec
        assert rec["vo_reject"] is None
        # Non-extended frame-check rivals stay without extension or layer-reject fields.
        for rival_id in ("1", "2"):
            rrec = payload["rejected"][rival_id]
            assert set(rrec["reasons"]) & FRAME_CHECK_REASONS
            assert "wordless_extended_end" not in rrec
            assert "end_before_extension" not in rrec
            assert "card_reject" not in rrec
            assert "vo_reject" not in rrec


def test_expected1_extended_unit_rejected_originality_gate_distinct_card_refusal_too_long(
    tmp_path, monkeypatch
):
    """Extended unit whose card is refused for too_long carries the actual held card_reject
    reason ('too_long'), vo_reject=None, and all extension fields."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target too-long card"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            0: {
                "context_card": "Live studio finals in Los Angeles round five bonus prize " * 5,
                "card_adds_info": True,
                "vo_line": "",
            }
        }
    )
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        run_tag="exp1_card_too_long",
    )

    for payload in (out, disk):
        assert "0" not in payload["units"]
        rec = payload["rejected"]["0"]
        assert rec["reasons"] == ["originality_gate"]
        _assert_extension_fields(rec)
        assert "card_reject" in rec and rec["card_reject"] == "too_long"
        assert "vo_reject" in rec and rec["vo_reject"] is None


def test_expected1_extended_unit_rejected_originality_gate_layers_not_tried_nulls(
    tmp_path, monkeypatch
):
    """Extended unit where neither card nor VO was tried still carries card_reject: None
    and vo_reject: None (JSON null) plus all extension fields."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="target no layers tried"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            0: {
                "context_card": "",
                "card_adds_info": False,
                "vo_line": "",
            }
        }
    )
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        run_tag="exp1_layers_not_tried_nulls",
    )

    for payload in (out, disk):
        assert "0" not in payload["units"]
        rec = payload["rejected"]["0"]
        assert rec["reasons"] == ["originality_gate"]
        _assert_extension_fields(rec)
        assert "card_reject" in rec and rec["card_reject"] is None
        assert "vo_reject" in rec and rec["vo_reject"] is None


def test_expected1_payoff_lost_extended_unit_rejected_originality_gate(tmp_path, monkeypatch):
    """Unit extended via the payoff_lost path and then rejected with originality_gate carries
    all extension fields plus held card_reject ('too_short') and vo_reject (None)."""
    words, curve = _build_real_footage_timeline(
        rival1_dead_air=False,
        last_before_gap="seconds.",
    )
    target_sents = sentences_of(words_between(words, TARGET_START, TARGET_END))
    payoff_idx = len(target_sents) - 1
    assert target_sents[payoff_idx].start > 1051.941

    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="payoff_lost extended target"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    client = _NeighbourStageClient(
        payoff_by_clip={0: payoff_idx},
        plan_overrides={
            0: {
                "context_card": "Hi",
                "card_adds_info": True,
                "vo_line": "",
            }
        },
    )
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        run_tag="exp1_payoff_lost_orig_gate",
    )

    for payload in (out, disk):
        assert "0" not in payload["units"]
        rec = payload["rejected"]["0"]
        assert rec["reasons"] == ["originality_gate"]
        _assert_extension_fields(rec)
        assert "card_reject" in rec and rec["card_reject"] == "too_short"
        assert "vo_reject" in rec and rec["vo_reject"] is None


# ---------------------------------------------------------------------------
# Expected #2 & Rule 1: Never-extended unit rejected with originality_gate
# ---------------------------------------------------------------------------


def test_expected2_never_extended_unit_rejected_originality_gate_card_refused(
    tmp_path, monkeypatch
):
    """Never-extended unit rejected with originality_gate carries card_reject ('number_not_in_clip')
    and vo_reject (None), no extension fields, and unchanged end."""
    w0, _ = _clean_single_unit_timeline(2.0, 28.0)
    w1, _ = _clean_single_unit_timeline(40.0, 66.0)
    curve = _make_curve(90.0, grid_sec=0.1, default_rms=0.1)
    clips = [
        _score_clip(2.0, 28.0, score=0.90, summary="kept unit"),
        _score_clip(40.0, 66.0, score=0.82, summary="card refused unit"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            1: {
                "context_card": REFUSED_CARD,
                "card_adds_info": True,
                "vo_line": "",
            }
        }
    )
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        w0 + w1,
        clips,
        curve,
        client=client,
        run_tag="exp2_never_ext_card_refused",
    )

    for payload in (out, disk):
        assert "0" in payload["units"]
        assert "1" not in payload["units"]
        rec = payload["rejected"]["1"]
        assert rec["reasons"] == ["originality_gate"]
        assert rec["start"] == pytest.approx(40.0, abs=0.05)
        _assert_no_extension_fields(rec, expected_end=66.0)
        assert "card_reject" in rec and rec["card_reject"] == REFUSED_WHY
        assert "vo_reject" in rec and rec["vo_reject"] is None


def test_expected2_never_extended_unit_rejected_originality_gate_layers_not_tried_nulls(
    tmp_path, monkeypatch
):
    """Never-extended unit where neither card nor VO was tried still carries both
    card_reject: None and vo_reject: None, no extension fields, and unchanged end."""
    w0, _ = _clean_single_unit_timeline(2.0, 28.0)
    w1, _ = _clean_single_unit_timeline(40.0, 66.0)
    curve = _make_curve(90.0, grid_sec=0.1, default_rms=0.1)
    clips = [
        _score_clip(2.0, 28.0, score=0.90, summary="kept unit"),
        _score_clip(40.0, 66.0, score=0.82, summary="no layers tried unit"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            1: {
                "context_card": "",
                "card_adds_info": False,
                "vo_line": "",
            }
        }
    )
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        w0 + w1,
        clips,
        curve,
        client=client,
        run_tag="exp2_never_ext_nulls",
    )

    for payload in (out, disk):
        rec = payload["rejected"]["1"]
        assert rec["reasons"] == ["originality_gate"]
        _assert_no_extension_fields(rec, expected_end=66.0)
        assert "card_reject" in rec and rec["card_reject"] is None
        assert "vo_reject" in rec and rec["vo_reject"] is None


def test_expected2_shortened_never_extended_unit_rejected_originality_gate(
    tmp_path, monkeypatch
):
    """Unit shortened (never extended) by the wordless gate and rejected with originality_gate
    carries card_reject and vo_reject, gets neither extension field, and keeps end unchanged."""
    words, curve = _build_real_footage_timeline(
        rival1_dead_air=False,
        last_before_gap="seconds.",
    )
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="shortened unit"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            0: {
                "context_card": REFUSED_CARD,
                "card_adds_info": True,
                "vo_line": "",
            }
        }
    )
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        run_tag="exp2_shortened_orig_gate",
    )

    for payload in (out, disk):
        assert "0" not in payload["units"]
        rec = payload["rejected"]["0"]
        assert rec["reasons"] == ["originality_gate"]
        _assert_no_extension_fields(rec, expected_end=TARGET_END)
        assert "card_reject" in rec and rec["card_reject"] == REFUSED_WHY
        assert "vo_reject" in rec and rec["vo_reject"] is None


# ---------------------------------------------------------------------------
# Expected #3 & Rule 2: Extended unit rejected later for another reason
# ---------------------------------------------------------------------------


def test_expected3_extended_unit_rejected_by_first_frame_dark_check(
    tmp_path, monkeypatch, video_target_dark_late_moving
):
    """Extended unit 1014.937..1058.743 -> 1064.076 rejected later by dark_or_silent_window
    carries wordless_extended_end, end_before_extension, and extended end, with no
    card_reject requirement."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="dark extended target"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="moving 1093"),
    ]
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(),
        media_path=video_target_dark_late_moving,
        run_tag="exp3_first_frame_dark",
    )

    for payload in (out, disk):
        assert "0" not in payload["units"]
        assert "1" in payload["units"]
        rec = payload["rejected"]["0"]
        assert set(rec["reasons"]) & FRAME_CHECK_REASONS, f"unexpected reasons: {rec['reasons']!r}"
        assert rec["start"] == pytest.approx(TARGET_START, abs=0.001)
        _assert_extension_fields(rec)


def test_expected3_extended_unit_rejected_by_first_frame_start_guard_hook(
    tmp_path, monkeypatch, video_target_opening_dark
):
    """Extended unit 1014.937..1058.743 -> 1064.076 rejected later by start_guard_hook
    carries wordless_extended_end, end_before_extension, and extended end, with no
    card_reject requirement."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="opening-dark extended target"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="moving 1093"),
    ]
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(),
        media_path=video_target_opening_dark,
        run_tag="exp3_first_frame_start_guard",
    )

    for payload in (out, disk):
        assert "0" not in payload["units"]
        assert "1" in payload["units"]
        rec = payload["rejected"]["0"]
        assert "start_guard_hook" in rec["reasons"]
        assert rec["start"] == pytest.approx(TARGET_START, abs=0.001)
        _assert_extension_fields(rec)


def test_expected3_extended_unit_rejected_by_duplicate_moment(tmp_path, monkeypatch):
    """Extended unit 1014.937..1058.743 -> 1064.076 rejected later by duplicate_moment
    carries wordless_extended_end, end_before_extension, and extended end, while keeping
    duplicate_of intact."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.55, summary="lower extended target"),
        _score_clip(RIVAL_1_START, RIVAL_1_END, score=0.95, summary="higher rival 1038"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            0: {"sendability": 4, "niche_fit": 4, "payoff_complete": 5},
            1: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
        }
    )
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        run_tag="exp3_duplicate_moment",
    )

    for payload in (out, disk):
        assert "0" not in payload["units"]
        assert "1" in payload["units"]
        rec = payload["rejected"]["0"]
        assert rec["reasons"] == ["duplicate_moment"]
        assert rec.get("duplicate_of") == 1
        _assert_extension_fields(rec)


def test_expected3_extended_unit_rejected_by_two_layer_share(tmp_path, monkeypatch):
    """Extended unit 1014.937..1058.743 -> 1064.076 dropped by originality_two_layer_share
    carries extension fields; if layer-reject fields are also emitted on this path, their
    values match the held state (card succeeded -> None, VO not tried -> None)."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.50, summary="lower extended single-layer"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.96, summary="top 1093 unit"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            0: {"sendability": 4, "niche_fit": 4, "payoff_complete": 5},
            1: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
        }
    )
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        autoclip_opts={"two_layer_share": 0.7, "two_layer_floor_keep": 1},
        run_tag="exp3_two_layer_share",
    )

    for payload in (out, disk):
        assert "0" not in payload["units"]
        assert "1" in payload["units"]
        rec = payload["rejected"]["0"]
        assert rec["reasons"] == ["originality_two_layer_share"]
        _assert_extension_fields(rec)
        if "card_reject" in rec or "vo_reject" in rec:
            assert "card_reject" in rec and "vo_reject" in rec
            assert rec["card_reject"] is None
            assert rec["vo_reject"] is None


# ---------------------------------------------------------------------------
# Unchanged-behaviour checks (must pass on current code and after fix)
# ---------------------------------------------------------------------------


def test_rule1_two_layer_share_non_extended_storyline_card_refused_if_same_path(
    tmp_path, monkeypatch
):
    """Unchanged-compatible Rule 1 check: a non-extended storyline unit whose card was
    refused ('restates_audio') and which is dropped by originality_two_layer_share has no
    extension fields, and if two-layer share emits card_reject/vo_reject, they match held values."""
    w0, c0 = _clean_moment(2.0, score=0.84, summary="moment zero")
    w1, c1 = _clean_moment(
        30.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.80,
        summary="moment one",
    )
    w2, c2 = _clean_moment(60.0, score=0.94, summary="moment two")
    w3, c3 = _clean_moment(
        90.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.90,
        summary="moment three",
    )
    edits = [
        {
            "relation": "setup_payoff",
            "reason": "Single-layer storyline whose card was refused.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": 2},
                {"moment": 1, "first_sentence": 0, "last_sentence": 2},
            ],
        },
        {
            "relation": "callback",
            "reason": "Two-layer storyline surviving share check.",
            "segments": [
                {"moment": 2, "first_sentence": 0, "last_sentence": 2},
                {"moment": 3, "first_sentence": 0, "last_sentence": 2},
            ],
        },
    ]
    curve = _make_curve(c3["end"] + 15.0, grid_sec=0.1, default_rms=0.1)
    # Single clips 0..3 are consumed by the two storylines; storyline 0 receives plan index 0
    # (or unit index 4 depending on batching), so refuse card only on storyline 0 via index 0
    # and verify the single-layer storyline is rejected by originality_two_layer_share.
    client = _StorylineEditsClient(
        edits=edits,
        plan_overrides={
            0: {"context_card": REFUSED_CARD, "card_adds_info": True, "vo_line": ""},
            4: {"context_card": REFUSED_CARD, "card_adds_info": True, "vo_line": ""},
        },
    )
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        w0 + w1 + w2 + w3,
        [c0, c1, c2, c3],
        curve,
        client=client,
        autoclip_opts={
            "min_length_s": 8.0,
            "max_clips": 4,
            "two_layer_share": 1.0,
            "two_layer_floor_keep": 0,
        },
        run_tag="rule1_two_layer_storyline",
    )

    for payload in (out, disk):
        two_layer_rejs = [
            rec
            for rec in payload["rejected"].values()
            if "originality_two_layer_share" in rec.get("reasons", [])
        ]
        assert len(two_layer_rejs) == 1
        rec = two_layer_rejs[0]
        assert "wordless_extended_end" not in rec
        assert "end_before_extension" not in rec
        if "card_reject" in rec or "vo_reject" in rec:
            assert "card_reject" in rec and "vo_reject" in rec
            assert rec["card_reject"] == REFUSED_WHY
            assert rec["vo_reject"] is None


def test_rule2_failed_extension_attempt_does_not_get_extension_fields(tmp_path, monkeypatch):
    """Unchanged behaviour: a unit that tried to extend (extend_tried == 3 under 12.0 s) and was
    rejected by wordless_mid was never extended, so it gets neither extension field and keeps original end."""
    words, curve = _build_1062_timeline()
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.90, summary="blocked target"),
        _score_clip(NEIGHBOUR_1062_START, NEIGHBOUR_1062_END, score=0.86, summary="surviving 1062"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.85, summary="surviving 1093"),
    ]
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NeighbourStageClient(),
        run_tag="rule2_failed_extend_unchanged",
    )

    for payload in (out, disk):
        rec = payload["rejected"]["0"]
        assert "wordless_mid" in rec["reasons"]
        assert rec.get("extend_tried") == 3
        assert "wordless_extended_end" not in rec
        assert "end_before_extension" not in rec
        assert "card_reject" not in rec
        assert "vo_reject" not in rec
        assert rec["end"] == pytest.approx(TARGET_END, abs=0.001)


def test_rule3_kept_extended_and_regular_units_byte_identical_to_today(tmp_path, monkeypatch):
    """Unchanged behaviour (Rule 3): kept extended unit and kept non-extended unit produce
    byte-identical records to today, but for the card times (CARD1), and gain no rejection-only fields."""
    words, curve = _build_real_footage_timeline(rival1_dead_air=False)
    clips = [
        _score_clip(TARGET_START, TARGET_END, score=0.95, summary="kept extended target"),
        _score_clip(SURVIVING_LATE_START, SURVIVING_LATE_END, score=0.75, summary="kept 1093"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            0: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
            1: {"sendability": 6, "niche_fit": 6, "payoff_complete": 7},
        }
    )
    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        run_tag="rule3_kept_units_exact",
    )

    for payload in (out, disk):
        assert payload["order"] == [0, 1]
        assert payload["rejected"] == {}
        u0 = payload["units"]["0"]
        u1 = payload["units"]["1"]
        assert u0["wordless_extended_end"] == pytest.approx(EXPECTED_EXTENDED_END, abs=0.001)
        assert u0["end"] == pytest.approx(EXPECTED_EXTENDED_END, abs=0.001)
        assert "end_before_extension" not in u0
        assert u0["card_reject"] is None
        assert "vo_reject" not in u0
        assert "wordless_extended_end" not in u1
        assert "end_before_extension" not in u1

    # T: 32.938 s and 27.234 s. 2.5 / 32.938 = 0.0759 and 2.5 / 27.234 = 0.0918.
    before = _with_card_times_before_the_rules(disk, {"0": 0.076, "1": 0.092}, words, calls_before=3)
    units_sha = hashlib.sha256(json.dumps(before["units"]).encode("utf-8")).hexdigest()
    full_sha = hashlib.sha256(json.dumps(before).encode("utf-8")).hexdigest()
    assert units_sha == EXPECTED_RULE3_UNITS_SHA256
    assert full_sha == EXPECTED_RULE3_FULL_SHA256


def test_expected4_run_without_target_rejections_gives_byte_identical_records(
    tmp_path, monkeypatch
):
    """Unchanged behaviour (Expected #4): a multi-unit run with kept units and non-extended,
    non-originality rejections (dead_air_first_2s, violates_brief, duplicate_moment,
    wordless_mid) produces byte-identical rejection and kept-unit records to today, but for
    the card times (CARD1)."""
    w0 = _span_sentence(CLEAN_HOOK, 2.0, 5.5) + _fill_calm_speech(5.6, 27.6)
    w1_a = _span_sentence(CLEAN_HOOK, 40.0, 44.5)
    w1_b = _span_sentence(
        "Ten thousand dollars hides inside box seven right now!", 45.0, 48.5
    )
    w1_c = _fill_calm_speech(48.6, 70.6)
    w2 = (
        [{"word": "Wait", "start": 80.0, "end": 80.25, "_seg": 0}]
        + _span_sentence("ten thousand dollars vanished from the desk!", 81.10, 86.0)
        + _fill_calm_speech(86.1, 94.6)
    )
    w3 = _span_sentence(CLEAN_HOOK, 120.0, 124.0) + _fill_calm_speech(124.1, 145.6)
    w5_a = _fill_continuous_speech(200.0, 205.0, use_hook_first=True)
    w5_b = _fill_continuous_speech(215.0, 229.0, last_word="seconds?", use_hook_first=False)
    w5_c = _fill_continuous_speech(236.941, 243.4, use_hook_first=False)

    all_words = w0 + w1_a + w1_b + w1_c + w2 + w3 + w5_a + w5_b + w5_c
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
        _score_clip(45.0, 71.0, score=0.60, summary="duplicate loser unit 4"),
        _score_clip(200.0, 243.8, score=0.88, summary="wordless unit 5"),
    ]
    client = _NeighbourStageClient(
        plan_overrides={
            0: {"sendability": 7, "niche_fit": 7, "payoff_complete": 7},
            1: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
            3: {"violates_brief": True, "violation_reason": "off topic"},
            4: {"sendability": 4, "niche_fit": 4, "payoff_complete": 5},
        }
    )

    out, disk, _ = _run_stage_to_disk(
        tmp_path,
        monkeypatch,
        all_words,
        clips,
        curve,
        client=client,
        autoclip_opts={"max_clips": 8},
        run_tag="exp4_byte_identical",
    )

    assert out["order"] == [1, 0]
    assert set(out["units"].keys()) == {"0", "1"}
    assert disk["rejected"] == out["rejected"]

    rejected_json = json.dumps(disk["rejected"])
    assert rejected_json == EXPECTED_EXP4_REJECTED_JSON
    assert rejected_json.encode("utf-8") == EXPECTED_EXP4_REJECTED_JSON.encode("utf-8")

    # T: 27.95 - 2.0 = 25.95 s and 65.83 - 40.0 = 25.83 s. 2.5 / 25.95 = 0.0963 and 2.5 / 25.83 = 0.0968.
    before = _with_card_times_before_the_rules(disk, {"0": 0.096, "1": 0.097}, all_words, calls_before=4)
    units_sha = hashlib.sha256(json.dumps(before["units"]).encode("utf-8")).hexdigest()
    full_sha = hashlib.sha256(json.dumps(before).encode("utf-8")).hexdigest()
    assert units_sha == EXPECTED_EXP4_UNITS_SHA256
    assert full_sha == EXPECTED_EXP4_FULL_SHA256
