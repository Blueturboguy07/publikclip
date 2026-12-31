"""Tests for storyline edit recording and storyline opening gate.

Written from ROUND-SPEC.md only.
"""

from __future__ import annotations

import copy
import json

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.scoring import llm as llm_mod

from tests.test_tighten_fourth_pass import (
    _curve_with_arousal,
    _run_stage,
    _two_second_clean_opener,
)
from tests.test_tighten_partial import _make_curve, _tighten
from tests.test_tighten_render import _FixedStage
from tests.test_tighten_stage import (
    BRIEF_TEXT,
    CLEAN_FOLLOW,
    CLEAN_FOURTH,
    CLEAN_HOOK,
    CLEAN_THIRD,
    SECOND_FOLLOW,
    SECOND_HOOK,
    SECOND_THIRD,
    _FakeSpokenClient,
    _clean_four_sentences,
    _score_clip,
    make_sentence,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _clean_moment(
    start: float,
    *,
    lines: tuple[str, str, str] = (CLEAN_HOOK, CLEAN_FOLLOW, CLEAN_THIRD),
    score: float = 0.88,
    summary: str = "clean moment",
) -> tuple[list[dict], dict]:
    w0, t0 = make_sentence(lines[0], start)
    w1, t1 = make_sentence(lines[1], round(t0 + 0.10, 4))
    w2, t2 = make_sentence(lines[2], round(t1 + 0.10, 4))
    words = w0 + w1 + w2
    return words, _score_clip(start, round(t2 + 0.20, 4), score=score, summary=summary)


def _real_storyline_fixture(
    *,
    seconds_end: float = 1044.0,
    silent_spans: list[tuple[float, float, float]] = (),
) -> tuple[list[dict], list[dict], dict, list[dict]]:
    """Build the Expected spec storyline fixture:
    moment 0 starts at 'Can you give me 20 seconds?' with next word at 1049.2,
    moment 1 is a clean payoff moment at 1080.0."""
    opening = [
        {"word": "Can", "start": 1041.64, "end": 1041.80, "_seg": 0},
        {"word": "you", "start": 1041.80, "end": 1041.95, "_seg": 0},
        {"word": "give", "start": 1041.95, "end": 1042.20, "_seg": 0},
        {"word": "me", "start": 1042.20, "end": 1042.40, "_seg": 0},
        {"word": "20", "start": 1042.40, "end": 1043.50, "_seg": 0},
        {"word": "seconds?", "start": 1043.517, "end": seconds_end, "_seg": 0},
    ]
    m0_s1, t01 = make_sentence(CLEAN_FOLLOW, 1049.20)
    m0_s2, t02 = make_sentence(CLEAN_THIRD, round(t01 + 0.10, 4))
    m0_words = opening + m0_s1 + m0_s2
    c0 = _score_clip(1041.64, round(t02 + 0.20, 4), score=0.92, summary="20 seconds opener")

    m1_words, c1 = _clean_moment(
        1080.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.86,
        summary="mystery key payoff",
    )

    words = m0_words + m1_words
    clips = [c0, c1]
    curve = _make_curve(
        c1["end"] + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=silent_spans,
    )
    edits = [{
        "relation": "setup_payoff",
        "reason": "The twenty-second promise pays off with the mystery key reveal.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 2},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]
    return words, clips, curve, edits


def _assert_edit_record_shape(entry: dict) -> None:
    assert isinstance(entry, dict)
    assert set(entry.keys()) == {"relation", "reason", "segments", "kept", "why"}
    assert isinstance(entry["relation"], str)
    assert isinstance(entry["reason"], str)
    assert isinstance(entry["segments"], list)
    assert isinstance(entry["kept"], bool)
    assert isinstance(entry["why"], str)
    for seg in entry["segments"]:
        assert isinstance(seg, dict)
        assert set(seg.keys()) == {"moment", "first_sentence", "last_sentence"}
        assert isinstance(seg["moment"], int) and not isinstance(seg["moment"], bool)
        assert isinstance(seg["first_sentence"], int) and not isinstance(seg["first_sentence"], bool)
        assert isinstance(seg["last_sentence"], int) and not isinstance(seg["last_sentence"], bool)
    if entry["kept"]:
        assert entry["why"] == ""
    else:
        assert entry["why"] != ""


def _storyline_units(out: dict) -> list[dict]:
    return [u for u in out["units"].values() if u.get("kind") == "storyline"]


def _consumed_set(out: dict) -> set[int]:
    return {int(x) for x in (out.get("consumed") or [])}


def _storyline_planner_calls(client: _FakeSpokenClient) -> list[tuple[str, dict]]:
    return [
        (p, s)
        for p, s in client.calls
        if "edits" in (s.get("properties") or {})
    ]


# ---------------------------------------------------------------------------
# Controls (must pass both before and after this round's implementation)
# ---------------------------------------------------------------------------


def test_control_tighten_exports_wordless_max_and_plan_from_keep_ranges():
    t = _tighten()
    assert t.WORDLESS_MAX_S == 1.8
    assert callable(getattr(t, "plan_from_keep_ranges", None))


def test_control_tightening_off_keeps_wordless_storyline_edit(tmp_path, monkeypatch):
    words, clips, curve, edits = _real_storyline_fixture()

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        edits=edits,
        autoclip_opts={"tighten": False, "min_length_s": 8.0, "max_clips": 3},
        run_tag="ctrl_tighten_off",
    )
    stories = _storyline_units(out)
    assert len(stories) == 1
    assert len(stories[0]["segments"]) == 2
    assert "tightening" not in stories[0]
    assert {0, 1}.issubset(_consumed_set(out))


@pytest.mark.parametrize(
    "curve_data",
    [None, {"rms": [], "grid_sec": 0.1}],
    ids=["no_curve", "empty_curve"],
)
def test_control_no_curve_keeps_wordless_storyline_edit(tmp_path, monkeypatch, curve_data):
    words, clips, _curve, edits = _real_storyline_fixture()

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve_data,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="ctrl_no_curve",
    )
    stories = _storyline_units(out)
    assert len(stories) == 1
    assert len(stories[0]["segments"]) == 2
    assert "tightening" not in stories[0]
    assert {0, 1}.issubset(_consumed_set(out))


def test_control_laugh_event_over_stretch_keeps_storyline_edit(tmp_path, monkeypatch):
    words, clips, curve, edits = _real_storyline_fixture()
    laugh = [{"type": "laugh", "start": 1046.5, "end": 1048.5}]

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        events=laugh,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="ctrl_laugh",
    )
    stories = _storyline_units(out)
    assert len(stories) == 1
    assert len(stories[0]["segments"]) == 2
    assert "tightening" not in stories[0]
    assert {0, 1}.issubset(_consumed_set(out))


def test_control_clean_first_segment_keeps_storyline_edit(tmp_path, monkeypatch):
    w0, c0 = _clean_moment(2.0, score=0.92, summary="box seven setup")
    w1, c1 = _clean_moment(
        30.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.85,
        summary="mystery key reveal",
    )
    edits = [{
        "relation": "setup_payoff",
        "reason": "Box seven setup connects directly to the mystery key reveal.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 2},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]
    curve = _make_curve(c1["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        w0 + w1,
        [c0, c1],
        curve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="ctrl_clean_first",
    )
    stories = _storyline_units(out)
    assert len(stories) == 1
    assert len(stories[0]["segments"]) == 2
    assert "tightening" not in stories[0]
    assert "keep_ranges" not in stories[0]
    assert {0, 1}.issubset(_consumed_set(out))


def test_control_wordless_stretch_after_5s_keeps_storyline_edit(tmp_path, monkeypatch):
    # First segment has > 5.2 s continuous speech before a 4.0 s gap (starts >= 5.0 s).
    s0, t0 = make_sentence(CLEAN_HOOK, 2.0)
    s1, t1 = make_sentence("Watch closely right now!", round(t0 + 0.05, 4))
    assert t1 - 2.0 > 5.2
    s2, t2 = make_sentence(CLEAN_FOLLOW, round(t1 + 4.00, 4))
    c0 = _score_clip(2.0, round(t2 + 0.20, 4), score=0.92, summary="late gap moment")

    w1, c1 = _clean_moment(
        35.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.85,
        summary="payoff moment",
    )
    edits = [{
        "relation": "setup_payoff",
        "reason": "Late gap after five seconds should still pass the opening gate.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 2},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]
    curve = _make_curve(c1["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        s0 + s1 + s2 + w1,
        [c0, c1],
        curve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="ctrl_after_5s",
    )
    stories = _storyline_units(out)
    assert len(stories) == 1
    assert {0, 1}.issubset(_consumed_set(out))


def test_control_wordless_stretch_in_second_segment_only_keeps_storyline_edit(
    tmp_path, monkeypatch
):
    # First segment is clean; second segment has a 3.5 s gap after 2.04 s.
    w0, c0 = _clean_moment(2.0, score=0.92, summary="clean first segment")

    m1_a, t1a = _two_second_clean_opener(30.0)
    m1_b, t1b = make_sentence(SECOND_FOLLOW, round(t1a + 3.50, 4))
    m1_c, t1c = make_sentence(SECOND_THIRD, round(t1b + 0.10, 4))
    c1 = _score_clip(30.0, round(t1c + 0.20, 4), score=0.85, summary="gappy second segment")

    edits = [{
        "relation": "setup_payoff",
        "reason": "Clean first segment should not be blocked by a gap in segment two.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 2},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]
    curve = _make_curve(c1["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        w0 + m1_a + m1_b + m1_c,
        [c0, c1],
        curve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="ctrl_seg2_gap",
    )
    stories = _storyline_units(out)
    assert len(stories) == 1
    assert {0, 1}.issubset(_consumed_set(out))


# ---------------------------------------------------------------------------
# Section 1: autoclip.json records storyline_edits
# ---------------------------------------------------------------------------


def test_section1_valid_edit_recorded_in_autoclip_json_on_disk(tmp_path, monkeypatch):
    sub = tmp_path / "sec1_disk"
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))

    w0, c0 = _clean_moment(2.0, score=0.92, summary="box seven setup")
    w1, c1 = _clean_moment(
        30.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.85,
        summary="mystery key reveal",
    )
    words = w0 + w1
    clips = [c0, c1]
    edits = [{
        "relation": "setup_payoff",
        "reason": "Box seven setup connects directly to the mystery key reveal.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 2},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]

    client = _FakeSpokenClient(edits=edits)
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: client)
    monkeypatch.setattr(
        registry,
        "ensure",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")),
    )

    media = sub / "game_show.mp4"
    media.write_bytes(b"")
    duration = c1["end"] + 5.0
    curves = sub / "curves.json"
    curves.write_text(
        json.dumps(_curve_with_arousal(_make_curve(duration, grid_sec=0.1, default_rms=0.1)))
    )

    settings = config.Settings(
        profile="autoclip",
        autoclip={
            "min_length_s": 8.0,
            "max_clips": 3,
            "two_layer_share": 0.0,
            "brief_text": BRIEF_TEXT,
            "paid_campaign": False,  # HS2: non-empty brief_text implies paid_campaign unless False.
            "tighten": True,
        },
    )
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))
    word_end = float(words[-1]["end"])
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
            {"segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}]},
        ),
        _FixedStage("events", {"timeline": [], "curves_path": str(curves)}),
        _FixedStage(
            "candidates",
            {
                "candidates": [
                    {"start": c["start"], "end": c["end"], "curve_score": 0.85, "channel_scores": {}}
                    for c in clips
                ]
            },
        ),
        _FixedStage("score", {"clips": clips}),
        AutoclipStage(),
    ]
    results = queue.run_stages(job, stages, lambda *_a: None)
    disk = json.loads((job.dir / "autoclip.json").read_text(encoding="utf-8"))
    out = results["autoclip"]
    disk_data = disk.get("data", disk)

    for payload in (out, disk_data):
        assert "storyline_edits" in payload
        records = payload["storyline_edits"]
        assert len(records) == 1
        _assert_edit_record_shape(records[0])
        assert records[0] == {
            "relation": "setup_payoff",
            "reason": "Box seven setup connects directly to the mystery key reveal.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": 2},
                {"moment": 1, "first_sentence": 0, "last_sentence": 2},
            ],
            "kept": True,
            "why": "",
        }


def test_section1_expected_two_edits_valid_and_nonexistent_moment(tmp_path, monkeypatch):
    w0, c0 = _clean_moment(2.0, score=0.92, summary="moment zero")
    w1, c1 = _clean_moment(
        30.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.88,
        summary="moment one",
    )
    w2, c2 = _clean_moment(
        60.0,
        lines=(CLEAN_FOURTH, CLEAN_FOLLOW, CLEAN_THIRD),
        score=0.82,
        summary="moment two",
    )
    edits = [
        {
            "relation": "setup_payoff",
            "reason": "Box seven setup pays off in the vault reveal.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": 2},
                {"moment": 1, "first_sentence": 0, "last_sentence": 2},
            ],
        },
        {
            "relation": "contrast",
            "reason": "Compares moment two against a missing moment.",
            "segments": [
                {"moment": 2, "first_sentence": 0, "last_sentence": 2},
                {"moment": 99, "first_sentence": 0, "last_sentence": 1},
            ],
        },
    ]
    curve = _make_curve(c2["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        w0 + w1 + w2,
        [c0, c1, c2],
        curve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 4},
        run_tag="sec1_expected_two",
    )
    assert "storyline_edits" in out
    records = out["storyline_edits"]
    assert len(records) == 2
    for rec in records:
        _assert_edit_record_shape(rec)

    assert records[0]["relation"] == "setup_payoff"
    assert records[0]["reason"] == edits[0]["reason"]
    assert records[0]["segments"] == edits[0]["segments"]
    assert records[0]["kept"] is True
    assert records[0]["why"] == ""

    assert records[1]["relation"] == "contrast"
    assert records[1]["reason"] == edits[1]["reason"]
    assert records[1]["segments"] == edits[1]["segments"]
    assert records[1]["kept"] is False
    assert records[1]["why"] in {"unusable_moment", "invalid"}

    assert {0, 1}.issubset(_consumed_set(out))
    assert 2 not in _consumed_set(out)


def test_section1_no_storyline_call_records_empty_list(tmp_path, monkeypatch):
    w0, c0 = _clean_moment(2.0, score=0.92, summary="single moment only")
    curve = _make_curve(c0["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out, client = _run_stage(
        tmp_path,
        monkeypatch,
        w0,
        [c0],
        curve,
        edits=[],
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec1_no_call",
    )
    assert _storyline_planner_calls(client) == []
    assert "storyline_edits" in out
    assert out["storyline_edits"] == []


def test_section1_empty_planner_answer_records_empty_list(tmp_path, monkeypatch):
    w0, c0 = _clean_moment(2.0, score=0.92, summary="moment zero")
    w1, c1 = _clean_moment(
        30.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.85,
        summary="moment one",
    )
    curve = _make_curve(c1["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out, client = _run_stage(
        tmp_path,
        monkeypatch,
        w0 + w1,
        [c0, c1],
        curve,
        edits=[],
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec1_empty_answer",
    )
    assert len(_storyline_planner_calls(client)) == 1
    assert "storyline_edits" in out
    assert out["storyline_edits"] == []


def test_section1_unreadable_entries_recorded_as_invalid_preserving_answer_order(
    tmp_path, monkeypatch
):
    w0, c0 = _clean_moment(2.0, score=0.92, summary="moment zero")
    w1, c1 = _clean_moment(
        30.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.85,
        summary="moment one",
    )
    valid_edit = {
        "relation": "setup_payoff",
        "reason": "Clean third entry should still become a storyline unit.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 2},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }
    edits: list = [
        "not-a-dict",
        42,
        None,
        {
            "relation": "callback",
            "reason": "Segments field is not a list.",
            "segments": "malformed",
        },
        valid_edit,
    ]
    curve = _make_curve(c1["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        w0 + w1,
        [c0, c1],
        curve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec1_unreadable",
    )
    assert "storyline_edits" in out
    records = out["storyline_edits"]
    assert len(records) == 5
    for rec in records:
        _assert_edit_record_shape(rec)

    for idx in (0, 1, 2):
        assert records[idx]["segments"] == []
        assert records[idx]["kept"] is False
        assert records[idx]["why"] == "invalid"

    assert records[3]["segments"] == []
    assert records[3]["kept"] is False
    assert records[3]["why"] == "invalid"

    assert records[4] == {
        "relation": valid_edit["relation"],
        "reason": valid_edit["reason"],
        "segments": valid_edit["segments"],
        "kept": True,
        "why": "",
    }
    assert len(_storyline_units(out)) == 1


def test_section1_unusable_moment_and_consumed_moment_recorded(tmp_path, monkeypatch):
    # Moment 0, 1, 2 are clean spoken moments; moment 3 exists in score["clips"]
    # but has zero words in its window so it is not usable.
    w0, c0 = _clean_moment(2.0, score=0.92, summary="moment zero")
    w1, c1 = _clean_moment(
        30.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.88,
        summary="moment one",
    )
    w2, c2 = _clean_moment(
        60.0,
        lines=(CLEAN_FOURTH, CLEAN_FOLLOW, CLEAN_THIRD),
        score=0.84,
        summary="moment two",
    )
    c3 = _score_clip(95.0, 110.0, score=0.70, summary="wordless unusable clip")

    edits = [
        {
            "relation": "setup_payoff",
            "reason": "References moment three which has no usable sentences.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": 2},
                {"moment": 3, "first_sentence": 0, "last_sentence": 1},
            ],
        },
        {
            "relation": "setup_payoff",
            "reason": "Valid storyline joining moments zero and one.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": 2},
                {"moment": 1, "first_sentence": 0, "last_sentence": 2},
            ],
        },
        {
            "relation": "callback",
            "reason": "Reuses moment one already consumed by the previous kept edit.",
            "segments": [
                {"moment": 1, "first_sentence": 0, "last_sentence": 2},
                {"moment": 2, "first_sentence": 0, "last_sentence": 2},
            ],
        },
    ]
    curve = _make_curve(c3["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        w0 + w1 + w2,
        [c0, c1, c2, c3],
        curve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 4},
        run_tag="sec1_unusable",
    )
    assert "storyline_edits" in out
    records = out["storyline_edits"]
    assert len(records) == 3
    for rec in records:
        _assert_edit_record_shape(rec)

    # First edit dropped because moment 3 is not usable; does NOT consume moment 0.
    assert records[0]["kept"] is False
    assert records[0]["why"] in {"unusable_moment", "invalid"}

    # Second edit succeeds using moments 0 and 1.
    assert records[1]["kept"] is True
    assert records[1]["why"] == ""

    # Third edit dropped because moment 1 is already consumed (non-empty reason).
    assert records[2]["kept"] is False
    assert records[2]["why"] != ""

    assert _consumed_set(out) == {0, 1}


def test_section1_single_segment_validation_failure_recorded_in_order(tmp_path, monkeypatch):
    w0, c0 = _clean_moment(2.0, score=0.92, summary="moment zero")
    w1, c1 = _clean_moment(
        30.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.85,
        summary="moment one",
    )
    edits = [
        {
            "relation": "setup_payoff",
            "reason": "Only one segment is not a storyline.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": 2},
            ],
        },
        {
            "relation": "setup_payoff",
            "reason": "Valid two-segment edit after the dropped one.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": 2},
                {"moment": 1, "first_sentence": 0, "last_sentence": 2},
            ],
        },
    ]
    curve = _make_curve(c1["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        w0 + w1,
        [c0, c1],
        curve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec1_single_seg",
    )
    assert "storyline_edits" in out
    records = out["storyline_edits"]
    assert len(records) == 2
    for rec in records:
        _assert_edit_record_shape(rec)

    assert records[0]["kept"] is False
    assert records[0]["why"] != ""
    assert records[0]["relation"] == "setup_payoff"
    assert records[0]["reason"] == edits[0]["reason"]

    assert records[1]["kept"] is True
    assert records[1]["why"] == ""


def test_section1_segment_too_long_recorded(tmp_path, monkeypatch):
    # Moment 0 has a 42 s continuous segment (10 sentences * ~4.2 s each),
    # while moment 1 is a short 4.4 s segment (total ~46.4 s <= 60 s).
    pool = [CLEAN_HOOK, CLEAN_FOLLOW, CLEAN_THIRD, CLEAN_FOURTH]
    m0_words: list[dict] = []
    cur = 2.0
    n_sents = 10
    for i in range(n_sents):
        sw, cur = make_sentence(pool[i % len(pool)], cur)
        m0_words.extend(sw)
        if i + 1 < n_sents:
            cur = round(cur + 0.10, 4)
    assert (cur - 2.0) > 40.0
    c0 = _score_clip(2.0, round(cur + 0.20, 4), score=0.92, summary="very long moment")

    m1_start = round(cur + 20.0, 1)
    w1, c1 = _clean_moment(
        m1_start,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.85,
        summary="short payoff moment",
    )
    edits = [{
        "relation": "setup_payoff",
        "reason": "First segment spans over forty seconds on its own.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": n_sents - 1},
            {"moment": 1, "first_sentence": 0, "last_sentence": 0},
        ],
    }]
    curve = _make_curve(c1["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        m0_words + w1,
        [c0, c1],
        curve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_length_s": 90.0, "max_clips": 3},
        run_tag="sec1_seg_too_long",
    )
    assert "storyline_edits" in out
    records = out["storyline_edits"]
    assert len(records) == 1
    _assert_edit_record_shape(records[0])
    assert records[0]["kept"] is False
    assert records[0]["why"] == "segment_too_long"
    assert _storyline_units(out) == []
    assert _consumed_set(out) == set()


# ---------------------------------------------------------------------------
# Section 2: Opening gate for storylines
# ---------------------------------------------------------------------------


def test_section2_expected_real_case_wordless_opening_dropped_and_off_kept(
    tmp_path, monkeypatch
):
    words, clips, curve, edits = _real_storyline_fixture()

    out_on, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        curve,
        edits=copy.deepcopy(edits),
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec2_real_on",
    )
    assert _storyline_units(out_on) == []
    assert 0 not in _consumed_set(out_on)
    assert 1 not in _consumed_set(out_on)
    assert "storyline_edits" in out_on
    assert len(out_on["storyline_edits"]) == 1
    rec_on = out_on["storyline_edits"][0]
    _assert_edit_record_shape(rec_on)
    assert rec_on == {
        "relation": edits[0]["relation"],
        "reason": edits[0]["reason"],
        "segments": edits[0]["segments"],
        "kept": False,
        "why": "wordless_opening",
    }

    # Unconsumed moments fall through to single units: moment 0 has its > 3.0 s
    # wordless stretch capped to 1.0 s by single-unit tightening (under the 1.8 s
    # opening gate), so both moment 0 and clean moment 1 become accepted single units.
    assert "0" not in out_on["rejected"]
    assert "0" in out_on["units"]
    u0 = out_on["units"]["0"]
    assert u0["kind"] == "single"
    assert 0 in out_on["order"]
    trimmed = [
        p for p in u0["tightening"]["pauses"] if p.get("why") == "wordless_trimmed"
    ]
    assert len(trimmed) == 1
    assert trimmed[0]["kept"] is False
    assert abs(trimmed[0]["start"] - 1044.0) < 0.05
    assert abs(trimmed[0]["end"] - 1049.2) < 0.05
    assert trimmed[0]["cuts"] == [[1044.5, 1048.7]]
    assert "1" not in out_on["rejected"]
    assert "1" in out_on["units"]
    assert out_on["units"]["1"]["kind"] == "single"
    assert 1 in out_on["order"]

    # Exact same data with tightening off: kept and recorded as kept=True, why="".
    out_off, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        curve,
        edits=copy.deepcopy(edits),
        autoclip_opts={"tighten": False, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec2_real_off",
    )
    assert len(_storyline_units(out_off)) == 1
    assert {0, 1}.issubset(_consumed_set(out_off))
    assert "storyline_edits" in out_off
    assert len(out_off["storyline_edits"]) == 1
    rec_off = out_off["storyline_edits"][0]
    _assert_edit_record_shape(rec_off)
    assert rec_off["kept"] is True
    assert rec_off["why"] == ""


def test_section2_uses_already_shortened_words_from_long_word_clamp(tmp_path, monkeypatch):
    # Raw Whisper timestamp for 'seconds?' spans 1043.517..1049.119 (only 0.081 s gap
    # before 1049.2). The level curve is silent on 1044.0..1046.1 so long-word clamping
    # shortens 'seconds?' to 1044.0, exposing a 5.2 s wordless stretch in segment 0.
    words, clips, curve, edits = _real_storyline_fixture(
        seconds_end=1049.119,
        silent_spans=[
            (1044.0, 1046.1, 0.0),
            (1047.1, 1047.9, 0.0),
        ],
    )

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec2_shortened_words",
    )
    assert _storyline_units(out) == []
    assert 0 not in _consumed_set(out)
    assert 1 not in _consumed_set(out)
    assert "storyline_edits" in out
    assert len(out["storyline_edits"]) == 1
    rec = out["storyline_edits"][0]
    _assert_edit_record_shape(rec)
    assert rec["kept"] is False
    assert rec["why"] == "wordless_opening"


def test_section2_silent_gap_drops_storyline_then_single_unit_tightens_and_keeps_moment(
    tmp_path, monkeypatch
):
    # Moment 0 has 2.04 s clean speech + 3.50 s SILENT gap + clean sentences.
    # Storyline opening gate uses a single kept range (no cuts), so 3.50 s > 2.5 s drops
    # the storyline edit with why="wordless_opening" and does not consume its moments.
    # As a single unit, tightening cuts the silent gap so moment 0 passes and is kept.
    m0_a, t0a = _two_second_clean_opener(2.0)
    gap_end = round(t0a + 3.50, 4)
    m0_b, t0b = make_sentence(CLEAN_FOLLOW, gap_end)
    m0_c, t0c = make_sentence(CLEAN_THIRD, round(t0b + 0.10, 4))
    m0_d, t0d = make_sentence(CLEAN_FOURTH, round(t0c + 0.10, 4))
    c0 = _score_clip(2.0, round(t0d + 0.20, 4), score=0.92, summary="silent opening gap")

    w1, c1 = _clean_moment(
        40.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.85,
        summary="clean payoff",
    )
    edits = [{
        "relation": "setup_payoff",
        "reason": "Silent opening gap is not tightened on storylines.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": 3},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]
    curve = _make_curve(
        c1["end"] + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(t0a, gap_end, 0.0)],
    )

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        m0_a + m0_b + m0_c + m0_d + w1,
        [c0, c1],
        curve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec2_silent_fallback",
    )
    assert _storyline_units(out) == []
    assert _consumed_set(out) == set()
    assert "storyline_edits" in out
    assert len(out["storyline_edits"]) == 1
    assert out["storyline_edits"][0]["kept"] is False
    assert out["storyline_edits"][0]["why"] == "wordless_opening"

    # Both moments proceed as single units; moment 0 is tightened and accepted.
    assert "0" not in out["rejected"]
    assert "1" not in out["rejected"]
    assert out["units"]["0"]["kind"] == "single"
    assert out["units"]["0"]["tightening"]["cuts_n"] >= 1
    assert out["units"]["1"]["kind"] == "single"


def test_section2_exact_boundary_at_wordless_max_s(tmp_path, monkeypatch):
    # Edit 0 (moments 0, 1): first segment has exact 1.80 s gap after 2.0 s (4.0..5.8, <= 1.8 -> kept).
    m0_a, t0a = make_sentence(
        "The contestants walked onto the main studio stage.",
        2.0,
        word_dur=0.25,
        word_gap=0.0,
    )
    assert t0a == 4.0
    m0_b, t0b = make_sentence(CLEAN_FOLLOW, 5.8)
    m0_c, t0c = make_sentence(CLEAN_THIRD, round(t0b + 0.10, 4))
    c0 = _score_clip(2.0, round(t0c + 0.20, 4), score=0.92, summary="exact 1.80s")
    w1, c1 = _clean_moment(
        35.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.88,
        summary="payoff one",
    )

    # Edit 1 (moments 2, 3): first segment has 1.90 s gap after 2.0 s (> 1.8 -> dropped).
    m2_a, t2a = make_sentence(
        "The contestants walked onto the main studio stage.",
        70.0,
        word_dur=0.25,
        word_gap=0.0,
    )
    assert t2a == 72.0
    m2_b, t2b = make_sentence(CLEAN_FOLLOW, 73.9)
    m2_c, t2c = make_sentence(CLEAN_THIRD, round(t2b + 0.10, 4))
    c2 = _score_clip(70.0, round(t2c + 0.20, 4), score=0.84, summary="over 1.90s")
    w3, c3 = _clean_moment(
        105.0,
        lines=(CLEAN_FOURTH, SECOND_FOLLOW, SECOND_THIRD),
        score=0.80,
        summary="payoff two",
    )

    edits = [
        {
            "relation": "setup_payoff",
            "reason": "Exact 1.80 s boundary passes.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": 2},
                {"moment": 1, "first_sentence": 0, "last_sentence": 2},
            ],
        },
        {
            "relation": "setup_payoff",
            "reason": "1.90 s exceeds WORDLESS_MAX_S.",
            "segments": [
                {"moment": 2, "first_sentence": 0, "last_sentence": 2},
                {"moment": 3, "first_sentence": 0, "last_sentence": 2},
            ],
        },
    ]
    curve = _make_curve(c3["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        m0_a + m0_b + m0_c + w1 + m2_a + m2_b + m2_c + w3,
        [c0, c1, c2, c3],
        curve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 4},
        run_tag="sec2_boundary",
    )
    assert len(_storyline_units(out)) == 1
    assert {0, 1}.issubset(_consumed_set(out))
    assert 2 not in _consumed_set(out)
    assert 3 not in _consumed_set(out)

    assert "storyline_edits" in out
    records = out["storyline_edits"]
    assert len(records) == 2
    for rec in records:
        _assert_edit_record_shape(rec)

    assert records[0]["kept"] is True
    assert records[0]["why"] == ""
    assert records[1]["kept"] is False
    assert records[1]["why"] == "wordless_opening"


def test_section2_uses_first_segment_source_window_when_first_sentence_nonzero(
    tmp_path, monkeypatch
):
    # Case A: Moment 0 has a clean 5.35 s sentence 0 (> 5.0 s), then sentence 1 (2.04 s)
    # followed by a 3.20 s gap and sentences 2..4. Measured from moment 0's start the gap
    # begins after 7.4 s, but when the edit starts at first_sentence=1 the gap starts at
    # 2.04 s inside segment 0's source window (< 5.0 s) -> dropped!
    s0, t0 = make_sentence(
        "Every player in the Los Angeles studio waited while the host walked to the stage.",
        2.0,
        word_dur=0.31,
        word_gap=0.05,
    )
    assert t0 - 2.0 > 5.2
    s1, t1 = _two_second_clean_opener(round(t0 + 0.10, 4))
    s2, t2 = make_sentence(CLEAN_FOLLOW, round(t1 + 3.20, 4))
    s3, t3 = make_sentence(CLEAN_THIRD, round(t2 + 0.10, 4))
    s4, t4 = make_sentence(CLEAN_FOURTH, round(t3 + 0.10, 4))
    c0 = _score_clip(2.0, round(t4 + 0.20, 4), score=0.92, summary="mid-moment opener")

    w1, c1 = _clean_moment(
        45.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.85,
        summary="payoff",
    )
    edits_bad = [{
        "relation": "setup_payoff",
        "reason": "Box seven setup connects directly to the mystery key reveal.",
        "segments": [
            {"moment": 0, "first_sentence": 1, "last_sentence": 3},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]
    curve_a = _make_curve(c1["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out_bad, _ = _run_stage(
        tmp_path,
        monkeypatch,
        s0 + s1 + s2 + s3 + s4 + w1,
        [c0, c1],
        curve_a,
        edits=edits_bad,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec2_seg_win_bad",
    )
    assert _storyline_units(out_bad) == []
    assert _consumed_set(out_bad) == set()
    assert "storyline_edits" in out_bad
    assert out_bad["storyline_edits"][0]["kept"] is False
    assert out_bad["storyline_edits"][0]["why"] == "wordless_opening"

    # Case B: Moment 0 has a 3.5 s gap after sentence 0, but edit starts at first_sentence=1
    # where sentences 1..3 are clean -> segment 0's source window is clean -> kept!
    b0, bt0 = _two_second_clean_opener(2.0)
    b_rest, bt_end = _clean_four_sentences(round(bt0 + 3.50, 4))
    bc0 = _score_clip(2.0, round(bt_end + 0.20, 4), score=0.92, summary="skip bad sentence 0")
    bw1, bc1 = _clean_moment(
        40.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.85,
        summary="payoff b",
    )
    edits_good = [{
        "relation": "setup_payoff",
        "reason": "Skips sentence zero so segment zero opens cleanly.",
        "segments": [
            {"moment": 0, "first_sentence": 1, "last_sentence": 3},
            {"moment": 1, "first_sentence": 0, "last_sentence": 2},
        ],
    }]
    curve_b = _make_curve(bc1["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    out_good, _ = _run_stage(
        tmp_path,
        monkeypatch,
        b0 + b_rest + bw1,
        [bc0, bc1],
        curve_b,
        edits=edits_good,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec2_seg_win_good",
    )
    assert len(_storyline_units(out_good)) == 1
    assert {0, 1}.issubset(_consumed_set(out_good))
    assert "storyline_edits" in out_good
    assert out_good["storyline_edits"][0]["kept"] is True
    assert out_good["storyline_edits"][0]["why"] == ""


def test_section2_events_forwarded_to_wordless_opening(tmp_path, monkeypatch):
    words, clips, curve, edits = _real_storyline_fixture()

    # Short laugh (< 0.5 s) does not excuse the stretch -> dropped.
    out_short_laugh, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        curve,
        events=[{"type": "laugh", "start": 1046.5, "end": 1046.9}],
        edits=copy.deepcopy(edits),
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec2_ev_short",
    )
    assert _storyline_units(out_short_laugh) == []
    assert "storyline_edits" in out_short_laugh
    assert out_short_laugh["storyline_edits"][0]["kept"] is False
    assert out_short_laugh["storyline_edits"][0]["why"] == "wordless_opening"

    # A "pause" event covering the stretch is ignored -> dropped.
    out_pause, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        curve,
        events=[{"type": "pause", "start": 1044.0, "end": 1049.2}],
        edits=copy.deepcopy(edits),
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec2_ev_pause",
    )
    assert _storyline_units(out_pause) == []
    assert "storyline_edits" in out_pause
    assert out_pause["storyline_edits"][0]["kept"] is False
    assert out_pause["storyline_edits"][0]["why"] == "wordless_opening"

    # Laugh >= 0.5 s over 1044.0..1049.2 excuses the stretch and records kept=True, why="".
    out_laugh, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        curve,
        events=[{"type": "laugh", "start": 1046.5, "end": 1048.5}],
        edits=copy.deepcopy(edits),
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 3},
        run_tag="sec2_ev_laugh",
    )
    assert len(_storyline_units(out_laugh)) == 1
    assert "storyline_edits" in out_laugh
    assert out_laugh["storyline_edits"][0]["kept"] is True
    assert out_laugh["storyline_edits"][0]["why"] == ""


def test_section2_dropped_edit_moments_stay_available_for_later_storyline_edit(
    tmp_path, monkeypatch
):
    words01, clips01, _curve, _edits = _real_storyline_fixture()
    w2, c2 = _clean_moment(
        1120.0,
        lines=(CLEAN_FOURTH, CLEAN_FOLLOW, CLEAN_THIRD),
        score=0.82,
        summary="third clean moment",
    )
    words = words01 + w2
    clips = clips01 + [c2]
    curve = _make_curve(c2["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    edits = [
        {
            "relation": "setup_payoff",
            "reason": "Starts on wordless moment zero and should drop without consuming moment one.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": 2},
                {"moment": 1, "first_sentence": 0, "last_sentence": 2},
            ],
        },
        {
            "relation": "callback",
            "reason": "Joins clean moment one with clean moment two.",
            "segments": [
                {"moment": 1, "first_sentence": 0, "last_sentence": 2},
                {"moment": 2, "first_sentence": 0, "last_sentence": 2},
            ],
        },
    ]

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        edits=edits,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 4},
        run_tag="sec2_later_edit",
    )
    assert 0 not in _consumed_set(out)
    assert {1, 2}.issubset(_consumed_set(out))
    assert len(_storyline_units(out)) == 1

    assert "storyline_edits" in out
    records = out["storyline_edits"]
    assert len(records) == 2
    for rec in records:
        _assert_edit_record_shape(rec)

    assert records[0]["kept"] is False
    assert records[0]["why"] == "wordless_opening"
    assert records[1]["kept"] is True
    assert records[1]["why"] == ""
