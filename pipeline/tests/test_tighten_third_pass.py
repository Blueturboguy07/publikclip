"""Tests for gap tightening, third pass (Sections 1 to 3 and expected real case).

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

from tests.test_tighten_partial import _make_curve, _make_words, _pf, _tighten
from tests.test_tighten_silent_runs import _assert_runs_approx
from tests.test_tighten_stage import (
    BRIEF_TEXT,
    CLEAN_FOLLOW,
    CLEAN_FOURTH,
    CLEAN_HOOK,
    CLEAN_THIRD,
    _FakeSpokenClient,
    _score_clip,
    make_sentence,
)


def _run_stage_third_pass(
    tmp_path,
    monkeypatch,
    words: list[dict],
    clips: list[dict],
    curve_data: dict | None,
    *,
    keep_pauses: list[str] | None = None,
    autoclip_opts: dict | None = None,
    run_tag: str = "run",
) -> tuple[dict, _FakeSpokenClient]:
    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    client = _FakeSpokenClient(keep_pauses=keep_pauses)
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: client)
    monkeypatch.setattr(registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))

    media = sub / "game_show.mp4"
    media.write_bytes(b"")
    duration = max(max(c["end"] for c in clips) + 5.0, 45.0)
    events_prior: dict = {"timeline": []}
    if curve_data is not None:
        curves = sub / "curves.json"
        curves.write_text(json.dumps(curve_data))
        events_prior["curves_path"] = str(curves)

    opts = {
        "min_length_s": 8.0,
        "max_clips": 4,
        "two_layer_share": 0.0,
        "brief_text": BRIEF_TEXT,
            "paid_campaign": False,  # HS2: non-empty brief_text implies paid_campaign unless False.
        **(autoclip_opts or {}),
    }
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

    word_end = float(words[-1]["end"]) if words else duration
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
        "diarize": {"segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}]},
        "events": events_prior,
        "candidates": {
            "candidates": [
                {"start": c["start"], "end": c["end"], "curve_score": 0.8, "channel_scores": {}}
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
    return AutoclipStage().run(ctx), client


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


def test_third_pass_planned_keep_max_constant():
    t = _tighten()
    assert hasattr(t, "PLANNED_KEEP_MAX_S")
    assert t.PLANNED_KEEP_MAX_S == 0.8


# ---------------------------------------------------------------------------
# Section 1: Long words end at the first silence
# ---------------------------------------------------------------------------


def test_clamp_long_words_mid_word_silence_followed_by_sound():
    t = _tighten()
    words = [
        {"word": "hello", "start": 1.0, "end": 1.4, "speaker": 0, "_seg": 0},
        {"word": "seconds?", "start": 2.0, "end": 6.0, "speaker": 1, "_seg": 1, "prob": 0.91},
    ]
    orig = copy.deepcopy(words)
    # Loud 2.0..2.6, silent 2.6..4.0, loud 4.0..6.0 (sound reaches word end).
    curve = _make_curve(
        8.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(2.6, 4.0, 0.0)],
    )
    out = t.clamp_long_words(words, curve)

    assert words == orig
    assert out is not words
    assert out[1]["start"] == pytest.approx(2.0)
    assert out[1]["end"] == pytest.approx(2.6)
    assert out[1]["clamped_from"] == pytest.approx(6.0)
    assert out[1]["speaker"] == 1 and out[1]["_seg"] == 1 and out[1]["prob"] == 0.91
    assert "clamped_from" not in out[0]


def test_clamp_long_words_picks_first_qualifying_stretch_not_longest_or_last():
    t = _tighten()
    # Word 10.0..16.0:
    # - loud 10.0..10.5
    # - silent stretch 1: 10.5..11.0 (0.5 s, starts >= 10.3)
    # - loud 11.0..11.5
    # - silent stretch 2: 11.5..14.5 (3.0 s, longer)
    # - loud 14.5..16.0
    words = [{"word": "stretched", "start": 10.0, "end": 16.0}]
    curve = _make_curve(
        18.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(10.5, 11.0, 0.0), (11.5, 14.5, 0.0)],
    )
    out = t.clamp_long_words(words, curve)
    assert out[0]["end"] == pytest.approx(10.5)
    assert out[0]["clamped_from"] == pytest.approx(16.0)


def test_clamp_long_words_early_stretch_still_ends_word_at_start_plus_min_word():
    t = _tighten()
    words = [
        # First stretch [10.0, 10.6] ends after 10.3 -> new end max(10.0, 10.3) = 10.3 (later stretch is not looked at).
        {"word": "skip_first", "start": 10.0, "end": 14.0},
        # First stretch [15.1, 15.6] ends after 15.3 -> new end max(15.1, 15.3) = 15.3.
        {"word": "skip_early_mid", "start": 15.0, "end": 17.5},
        # Only stretch [20.0, 22.0] ends after 20.3 -> new end max(20.0, 20.3) = 20.3.
        {"word": "all_silent", "start": 20.0, "end": 22.0},
        # Only stretch [25.2, 27.0] ends after 25.3 -> new end max(25.2, 25.3) = 25.3.
        {"word": "too_early_only", "start": 25.0, "end": 27.0},
    ]
    curve = _make_curve(
        29.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (10.0, 10.6, 0.0),
            (11.2, 12.5, 0.0),
            (15.1, 15.6, 0.0),
            (16.0, 16.5, 0.0),
            (20.0, 22.0, 0.0),
            (25.2, 27.0, 0.0),
        ],
    )
    out = t.clamp_long_words(words, curve)

    assert out[0]["end"] == pytest.approx(10.3)
    assert out[0]["clamped_from"] == pytest.approx(14.0)

    assert out[1]["end"] == pytest.approx(15.3)
    assert out[1]["clamped_from"] == pytest.approx(17.5)

    assert out[2]["end"] == pytest.approx(20.3)
    assert out[2]["clamped_from"] == pytest.approx(22.0)

    assert out[3]["end"] == pytest.approx(25.3)
    assert out[3]["clamped_from"] == pytest.approx(27.0)


def test_clamp_long_words_exact_min_word_s_boundary():
    t = _tighten()
    # Exact boundary: start=1.0, start + MIN_WORD_S = 1.3; silent stretch [1.3, 2.0] -> clamped to 1.3.
    # Just before boundary: start=5.0, start + MIN_WORD_S = 5.3; silent stretch [5.2, 6.0] ends after 5.3
    # -> new end max(5.2, 5.3) = 5.3 (a silence starting before start + MIN_WORD_S is not ignored).
    words = [
        {"word": "exact_at", "start": 1.0, "end": 3.0},
        {"word": "just_before", "start": 5.0, "end": 7.0},
    ]
    curve = _make_curve(
        9.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(1.3, 2.0, 0.0), (5.2, 6.0, 0.0)],
    )
    out = t.clamp_long_words(words, curve)

    assert out[0]["end"] == pytest.approx(1.3)
    assert out[0]["clamped_from"] == pytest.approx(3.0)

    assert out[1]["end"] == pytest.approx(5.3)
    assert out[1]["clamped_from"] == pytest.approx(7.0)


# ---------------------------------------------------------------------------
# Section 2: Every long silence in a mixed gap is cut; Pause.to_json() "cuts"
# ---------------------------------------------------------------------------


def test_plan_cuts_mixed_gap_cuts_every_long_run_and_skips_short():
    t = _tighten()
    # Window [0.0, 26.0] (35% cap = 9.1 s).
    # p1 [3.0, 12.0]:
    #   - run 1 [3.0, 4.0] (1.0 s >= 0.55): at pause start -> [3.12, 3.95] (WORD_PAD left, EDGE_PAD right)
    #   - run 2 [4.5, 4.9] (0.4 s < 0.55): skipped
    #   - run 3 [5.4, 6.8] (1.4 s >= 0.55): borders sound both sides -> [5.45, 6.75]
    #   - run 4 [7.4, 8.6] (1.2 s >= 0.55): borders sound both sides -> [7.45, 8.55]
    #   - loud tail [8.6, 12.0]
    # p2 [14.0, 18.5]:
    #   - run 1 [14.0, 14.8] (0.8 s >= 0.55): at pause start -> [14.12, 14.75]
    #   - loud [14.8, 16.0]
    #   - run 2 [16.0, 18.5] (2.5 s >= 0.55): at pause end -> [16.05, 18.38] (EDGE_PAD left, WORD_PAD right)
    words = _make_words([
        ("w0", 0.0, 3.0),
        ("w1", 12.0, 14.0),
        ("w2", 18.5, 26.0),
    ])
    curve = _make_curve(
        28.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (3.0, 4.0, 0.0),
            (4.5, 4.9, 0.0),
            (5.4, 6.8, 0.0),
            (7.4, 8.6, 0.0),
            (14.0, 14.8, 0.0),
            (16.0, 18.5, 0.0),
        ],
    )
    plan = t.plan_cuts(t.find_pauses(words, 0.0, 26.0), 0.0, 26.0, curve=curve)

    assert [_pf(p, "kept") for p in plan.pauses] == [False, False]
    assert [_pf(p, "why") for p in plan.pauses] == ["cut_partial", "cut_partial"]

    p1_j = plan.pauses[0].to_json()
    p2_j = plan.pauses[1].to_json()
    assert "cut" not in p1_j
    assert "cut" not in p2_j
    assert p1_j["cuts"] == [[3.12, 3.95], [5.45, 6.75], [7.45, 8.55]]
    assert p2_j["cuts"] == [[14.12, 14.75], [16.05, 18.38]]

    expected_all = [
        [3.12, 3.95],
        [5.45, 6.75],
        [7.45, 8.55],
        [14.12, 14.75],
        [16.05, 18.38],
    ]
    assert len(plan.cuts) == len(expected_all)
    for got, exp in zip(plan.cuts, expected_all):
        assert list(got) == pytest.approx(exp)

    expected_removed = sum(b - a for a, b in expected_all)
    assert plan.removed_s == pytest.approx(expected_removed)
    assert plan.duration == pytest.approx(26.0 - expected_removed)
    j = plan.to_json()
    assert j["cuts_n"] == 5
    assert j["cuts"] == expected_all
    assert j["keep_ranges"] == [
        [0.0, 3.12],
        [3.95, 5.45],
        [6.75, 7.45],
        [8.55, 14.12],
        [14.75, 16.05],
        [18.38, 26.0],
    ]


def test_plan_cuts_opening_mixed_gap_cuts_every_run_at_least_03s():
    t = _tighten()
    # Window [0.0, 12.0]:
    # p1 [0.2, 2.2] starts inside opening (< 2.0):
    #   - silent [0.4, 0.8] (0.4 s >= 0.3) -> [0.45, 0.75]
    #   - silent [1.3, 1.7] (0.4 s >= 0.3) -> [1.35, 1.65]
    # p2 [4.0, 7.0] starts after opening (>= 2.0):
    #   - silent [4.3, 4.7] (0.4 s < 0.55) and [5.4, 5.8] (0.4 s < 0.55) -> neither long enough -> not_silent!
    words = _make_words([
        ("open", 0.0, 0.2),
        ("mid", 2.2, 4.0),
        ("end", 7.0, 12.0),
    ])
    curve = _make_curve(
        14.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (0.4, 0.8, 0.0),
            (1.3, 1.7, 0.0),
            (4.3, 4.7, 0.0),
            (5.4, 5.8, 0.0),
        ],
    )
    plan = t.plan_cuts(t.find_pauses(words, 0.0, 12.0), 0.0, 12.0, curve=curve)

    assert [_pf(p, "why") for p in plan.pauses] == ["cut_partial", "not_silent"]
    assert [_pf(p, "kept") for p in plan.pauses] == [False, True]
    assert len(plan.cuts) == 2
    assert list(plan.cuts[0]) == pytest.approx([0.45, 0.75])
    assert list(plan.cuts[1]) == pytest.approx([1.35, 1.65])
    assert "cut" not in plan.pauses[0].to_json()
    assert plan.pauses[0].to_json().get("cuts") == [[0.45, 0.75], [1.35, 1.65]]
    assert "cuts" not in plan.pauses[1].to_json()
    assert "cut" not in plan.pauses[1].to_json()


def test_pause_to_json_cuts_format_and_rounding_all_outcomes():
    t = _tighten()
    words = _make_words([
        ("w0", 0.0, 2.1234),
        ("w1", 3.4567, 5.0),      # p1 [2.1234, 3.4567]: fully silent -> why="cut", 1 entry in "cuts"
        ("w2", 10.6543, 12.0),    # p2 [5.0, 10.6543]: 2 silent runs -> why="cut_partial", 2 entries in "cuts"
        ("w3", 13.5, 15.0),       # p3 [12.0, 13.5]: event -> no "cuts"
        ("w4", 17.0, 18.0),       # p4 [15.0, 17.0]: planned 2.0 s silent -> why="planned_trimmed", 1 entry in "cuts"
        ("w5", 18.9, 20.0),       # p5 [18.0, 18.9]: planned 0.9 s silent -> why="planned", no "cuts"
        ("w6", 21.5, 30.0),       # p6 [20.0, 21.5]: loud -> why="not_silent", no "cuts"
    ])
    curve = _make_curve(
        32.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (2.1, 3.5, 0.0),
            (5.5, 7.0, 0.0),
            (8.0, 10.7, 0.0),
            (12.0, 13.5, 0.0),
            (15.0, 17.0, 0.0),
            (18.0, 18.9, 0.0),
        ],
    )
    events = [{"type": "laugh", "start": 12.0, "end": 13.5}]
    plan = t.plan_cuts(
        t.find_pauses(words, 0.0, 30.0),
        0.0,
        30.0,
        events=events,
        keep_ids=("p4", "p5"),
        curve=curve,
    )
    j = plan.to_json()
    by_id = {p["id"]: p for p in j["pauses"]}

    for p in j["pauses"]:
        assert "cut" not in p

    assert by_id["p1"]["why"] == "cut"
    assert by_id["p1"]["cuts"] == [[round(2.1234 + 0.12, 3), round(3.4567 - 0.12, 3)]]

    assert by_id["p2"]["why"] == "cut_partial"
    assert by_id["p2"]["cuts"] == [[5.55, 6.95], [8.05, round(10.6543 - 0.12, 3)]]

    assert by_id["p4"]["kept"] is True
    assert by_id["p4"]["why"] == "planned_trimmed"
    assert by_id["p4"]["cuts"] == [[15.4, 16.6]]

    for pid, expected_why in [("p3", "event"), ("p5", "planned"), ("p6", "not_silent")]:
        assert by_id[pid]["kept"] is True
        assert by_id[pid]["why"] == expected_why
        assert "cuts" not in by_id[pid]

    expected_flat = by_id["p1"]["cuts"] + by_id["p2"]["cuts"] + by_id["p4"]["cuts"]
    assert j["cuts"] == expected_flat
    assert j["cuts_n"] == len(expected_flat)


def test_island_guard_treats_each_cut_independently_in_multi_cut_pause():
    t = _tighten()

    # Part A: Cross-pause island undoes the LONGER second cut of p1; the SHORTER first cut of p1 survives!
    # p1 [3.0, 6.2]: run 1a [3.0, 3.9] -> [3.12, 3.85] (0.73 s), loud [3.9, 4.8],
    #   run 1b [4.8, 6.2] -> [4.85, 6.08] (1.23 s).
    # word [6.2, 6.3] (0.10 s).
    # p2 [6.3, 8.3]: silent -> [6.42, 8.18] (1.76 s).
    # Island [6.08, 6.42] = 0.34 s < 0.40 s -> undoes cut 1b (1.23 < 1.76); cut 1a (0.73 s) stays!
    w_b = _make_words([("a", 0.0, 3.0), ("uh", 6.2, 6.3), ("b", 8.3, 16.0)])
    c_b = _make_curve(
        18.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(3.0, 3.9, 0.0), (4.8, 6.2, 0.0), (6.3, 8.3, 0.0)],
    )
    plan_b = t.plan_cuts(t.find_pauses(w_b, 0.0, 16.0), 0.0, 16.0, curve=c_b)
    assert [_pf(p, "kept") for p in plan_b.pauses] == [False, False]
    assert [_pf(p, "why") for p in plan_b.pauses] == ["cut_partial", "cut"]
    assert len(plan_b.cuts) == 2
    assert list(plan_b.cuts[0]) == pytest.approx([3.12, 3.85])
    assert list(plan_b.cuts[1]) == pytest.approx([6.42, 8.18])
    assert "cut" not in plan_b.pauses[0].to_json()
    assert plan_b.pauses[0].to_json().get("cuts") == [[3.12, 3.85]]
    assert plan_b.pauses[1].to_json().get("cuts") == [[6.42, 8.18]]

    # Part B: Two cuts inside ONE partial pause separated by a 0.25 s loud stretch (> BLIP_MAX_S = 0.2).
    # With grid_sec=0.05:
    # - run 1 [3.0, 4.0] -> cut 1 [3.12, 3.95] (len 0.83)
    # - loud [4.0, 4.25] (0.25 s)
    # - run 2 [4.25, 6.0] -> cut 2 [4.30, 5.88] (len 1.58)
    # Kept stretch [3.95, 4.30] is 0.35 s < SLIVER_MIN_S (0.6 s), so sliver merging runs BEFORE
    # the island guard and combines both cuts into a single cut [3.12, 5.88].
    w_a = _make_words([("a", 0.0, 3.0), ("b", 6.0, 12.0)])
    c_a = _make_curve(
        14.0,
        grid_sec=0.05,
        default_rms=0.1,
        spans=[(3.0, 4.0, 0.0), (4.25, 6.0, 0.0)],
    )
    plan_a = t.plan_cuts(t.find_pauses(w_a, 0.0, 12.0), 0.0, 12.0, curve=c_a)
    assert _pf(plan_a.pauses[0], "kept") is False
    assert _pf(plan_a.pauses[0], "why") == "cut_partial"
    assert len(plan_a.cuts) == 1
    assert list(plan_a.cuts[0]) == pytest.approx([3.12, 5.88])
    assert "cut" not in plan_a.pauses[0].to_json()
    assert plan_a.pauses[0].to_json().get("cuts") == [[3.12, 5.88]]

    # Part C: Island guard undoes BOTH cuts of p2 -> when its only remaining cut is undone,
    # p2 becomes kept=True with why="short_island" and omits "cuts".
    w_c = _make_words([
        ("a", 0.0, 2.0),
        ("x", 4.0, 4.1),
        ("y", 7.2, 7.3),
        ("b", 9.3, 16.0),
    ])
    c_c = _make_curve(
        18.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (2.0, 4.0, 0.0),   # p1: cut [2.12, 3.88] (1.76 s)
            (4.1, 5.0, 0.0),   # p2 run 1: cut [4.22, 4.95] (0.73 s), island [3.88, 4.22] = 0.34 s
            (6.3, 7.2, 0.0),   # p2 run 2: cut [6.35, 7.08] (0.73 s), island [7.08, 7.42] = 0.34 s
            (7.3, 9.3, 0.0),   # p3: cut [7.42, 9.18] (1.76 s)
        ],
    )
    plan_c = t.plan_cuts(t.find_pauses(w_c, 0.0, 16.0), 0.0, 16.0, curve=c_c)
    assert [_pf(p, "kept") for p in plan_c.pauses] == [False, True, False]
    assert [_pf(p, "why") for p in plan_c.pauses] == ["cut", "short_island", "cut"]
    assert "cuts" not in plan_c.pauses[1].to_json()
    assert "cut" not in plan_c.pauses[1].to_json()


def test_share_cap_treats_each_cut_independently_in_multi_cut_pause():
    t = _tighten()

    # Part A: Window [0.0, 10.0], cap = 3.50 s.
    # p1 [2.0, 7.0] has two cuts: [2.12, 3.35] (1.23 s) and [4.55, 6.15] (1.60 s), total 2.83 s.
    # p2 [7.6, 8.9] is fully silent -> cut [7.72, 8.78] (1.06 s, shortest overall).
    # Total = 3.89 s > 3.50 s -> undoes p2 (1.06 s); BOTH cuts of p1 (2.83 s <= 3.50 s) survive!
    w_c = _make_words([("a", 0.0, 2.0), ("mid", 7.0, 7.6), ("b", 8.9, 10.0)])
    c_c = _make_curve(
        12.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(2.0, 3.4, 0.0), (4.5, 6.2, 0.0), (7.6, 8.9, 0.0)],
    )
    plan_c = t.plan_cuts(t.find_pauses(w_c, 0.0, 10.0), 0.0, 10.0, curve=c_c)
    assert [_pf(p, "why") for p in plan_c.pauses] == ["cut_partial", "share_cap"]
    assert len(plan_c.cuts) == 2
    assert list(plan_c.cuts[0]) == pytest.approx([2.12, 3.35])
    assert list(plan_c.cuts[1]) == pytest.approx([4.55, 6.15])
    assert plan_c.pauses[0].to_json().get("cuts") == [[2.12, 3.35], [4.55, 6.15]]
    assert "cuts" not in plan_c.pauses[1].to_json()

    # Part B: Window [0.0, 10.0], cap = 3.50 s.
    # One pause [2.0, 8.0] with two cuts:
    # - run 1 [2.0, 3.0] -> cut 1 [2.12, 2.95] (0.83 s)
    # - loud [3.0, 4.0]
    # - run 2 [4.0, 7.1] -> cut 2 [4.05, 7.05] (3.00 s)
    # Total = 3.83 s > 3.50 s -> undoes shortest cut (cut 1, 0.83 s); cut 2 (3.00 s <= 3.50 s) survives!
    w_a = _make_words([("a", 0.0, 2.0), ("b", 8.0, 10.0)])
    c_a = _make_curve(
        12.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(2.0, 3.0, 0.0), (4.0, 7.1, 0.0)],
    )
    plan_a = t.plan_cuts(t.find_pauses(w_a, 0.0, 10.0), 0.0, 10.0, curve=c_a)
    assert _pf(plan_a.pauses[0], "kept") is False
    assert _pf(plan_a.pauses[0], "why") == "cut_partial"
    assert "cut" not in plan_a.pauses[0].to_json()
    assert plan_a.pauses[0].to_json().get("cuts") == [[4.05, 7.05]]
    assert plan_a.removed_s == pytest.approx(3.00)

    # Part C: Window [0.0, 8.0], cap = 2.80 s.
    # Same two cuts (0.83 s and 3.00 s): undoing cut 1 still leaves 3.00 > 2.80,
    # so cut 2 (the only remaining cut) is also undone -> pause becomes kept=True, why="share_cap", no "cuts".
    w_b = _make_words([("a", 0.0, 2.0), ("b", 7.5, 8.0)])
    c_b = _make_curve(
        10.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(2.0, 3.0, 0.0), (3.5, 6.6, 0.0)],
    )
    plan_b = t.plan_cuts(t.find_pauses(w_b, 0.0, 8.0), 0.0, 8.0, curve=c_b)
    assert _pf(plan_b.pauses[0], "kept") is True
    assert _pf(plan_b.pauses[0], "why") == "share_cap"
    assert plan_b.cuts == []
    assert plan_b.removed_s == pytest.approx(0.0)
    assert "cuts" not in plan_b.pauses[0].to_json()
    assert "cut" not in plan_b.pauses[0].to_json()


# ---------------------------------------------------------------------------
# Section 3: A planned pause keeps a beat, not dead air
# ---------------------------------------------------------------------------


def test_planned_pause_long_silence_trimmed_in_middle_leaving_08s_beat():
    t = _tighten()
    words = _make_words([("before", 0.0, 4.0), ("after", 6.5, 14.0)])
    curve = _make_curve(
        16.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(4.0, 6.5, 0.0)],
    )
    plan = t.plan_cuts(
        t.find_pauses(words, 0.0, 14.0),
        0.0,
        14.0,
        keep_ids=("p1",),
        curve=curve,
    )
    p0 = plan.pauses[0]
    assert _pf(p0, "kept") is True
    assert _pf(p0, "why") == "planned_trimmed"
    assert len(plan.cuts) == 1
    assert list(plan.cuts[0]) == pytest.approx([4.4, 6.1])
    assert p0.to_json()["cuts"] == [[4.4, 6.1]]
    assert "cut" not in p0.to_json()
    assert plan.removed_s == pytest.approx(1.7)
    assert plan.duration == pytest.approx(12.3)

    remapped = t.remap_words(words, plan)
    assert remapped[1]["start"] - remapped[0]["end"] == pytest.approx(0.8)


def test_planned_pause_exact_1_1s_vs_1_2s_boundary():
    t = _tighten()
    # p1 [2.0, 3.1]: exact 1.1 s (== PLANNED_KEEP_MAX_S + 0.3) -> NOT trimmed (why="planned").
    # p2 [5.0, 6.2]: 1.2 s (> PLANNED_KEEP_MAX_S + 0.3) -> trimmed to [5.4, 5.8] (why="planned_trimmed").
    words = _make_words([
        ("w0", 0.0, 2.0),
        ("w1", 3.1, 5.0),
        ("w2", 6.2, 12.0),
    ])
    curve = _make_curve(
        14.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(2.0, 3.1, 0.0), (5.0, 6.2, 0.0)],
    )
    plan = t.plan_cuts(
        t.find_pauses(words, 0.0, 12.0),
        0.0,
        12.0,
        keep_ids=("p1", "p2"),
        curve=curve,
    )
    p1, p2 = plan.pauses
    assert _pf(p1, "kept") is True
    assert _pf(p1, "why") == "planned"
    assert "cuts" not in p1.to_json()
    assert "cut" not in p1.to_json()

    assert _pf(p2, "kept") is True
    assert _pf(p2, "why") == "planned_trimmed"
    assert p2.to_json()["cuts"] == [[5.4, 5.8]]
    assert "cut" not in p2.to_json()
    assert len(plan.cuts) == 1
    assert list(plan.cuts[0]) == pytest.approx([5.4, 5.8])


def test_planned_pause_trims_each_long_silent_run_and_keeps_short_run():
    t = _tighten()
    # Planned pause [3.0, 7.9] (4.9 s total, 2.0 s cut -> 2.9 s remaining <= 3.0 s cap):
    # - loud [3.0, 3.1]
    # - silent run 1 [3.1, 4.6] (1.5 s > 1.1 s) -> cut [3.5, 4.2] (0.7 s)
    # - loud [4.6, 4.9]
    # - silent run 2 [4.9, 5.4] (0.5 s <= 1.1 s) -> stays whole
    # - loud [5.4, 5.7]
    # - silent run 3 [5.7, 7.8] (2.1 s > 1.1 s) -> cut [6.1, 7.4] (1.3 s)
    # - loud [7.8, 7.9]
    words = _make_words([("a", 0.0, 3.0), ("b", 7.9, 18.0)])
    curve = _make_curve(
        20.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(3.1, 4.6, 0.0), (4.9, 5.4, 0.0), (5.7, 7.8, 0.0)],
    )
    plan = t.plan_cuts(
        t.find_pauses(words, 0.0, 18.0),
        0.0,
        18.0,
        keep_ids=("p1",),
        curve=curve,
    )
    p0 = plan.pauses[0]
    assert _pf(p0, "kept") is True
    assert _pf(p0, "why") == "planned_trimmed"
    assert p0.to_json()["cuts"] == [[3.5, 4.2], [6.1, 7.4]]
    assert "cut" not in p0.to_json()
    assert len(plan.cuts) == 2
    assert list(plan.cuts[0]) == pytest.approx([3.5, 4.2])
    assert list(plan.cuts[1]) == pytest.approx([6.1, 7.4])
    assert plan.removed_s == pytest.approx(2.0)


def test_planned_trimmed_obeys_share_cap():
    t = _tighten()
    # Window [0.0, 10.0], cap = 3.50 s.
    # Planned pause [2.5, 8.5] (6.0 s silent) -> trim cut [2.9, 8.1] (5.2 s > 3.50 s) -> undone by share_cap.
    # Every cut undone: the pause is kept whole and its why goes back to planned (spec section 3).
    words = _make_words([("a", 0.0, 2.5), ("b", 8.5, 10.0)])
    curve = _make_curve(12.0, grid_sec=0.1, default_rms=0.1, spans=[(2.5, 8.5, 0.0)])
    plan = t.plan_cuts(
        t.find_pauses(words, 0.0, 10.0),
        0.0,
        10.0,
        keep_ids=("p1",),
        curve=curve,
    )
    p0 = plan.pauses[0]
    assert _pf(p0, "kept") is True
    assert _pf(p0, "why") == "planned"
    assert plan.cuts == []
    assert plan.removed_s == pytest.approx(0.0)
    assert "cuts" not in p0.to_json()
    assert "cut" not in p0.to_json()


# ---------------------------------------------------------------------------
# Expected on the real case (unit and stage)
# ---------------------------------------------------------------------------


def test_expected_real_case_seconds_word_and_two_run_partial_cut():
    t = _tighten()
    words = [
        {"word": "twenty", "start": 1043.0, "end": 1043.45, "speaker": 0, "_seg": 0},
        {"word": "seconds?", "start": 1043.517, "end": 1049.119, "speaker": 0, "_seg": 0},
        {"word": "Next", "start": 1049.119, "end": 1049.55, "speaker": 0, "_seg": 1},
        {"word": "line.", "start": 1049.60, "end": 1060.0, "speaker": 0, "_seg": 1},
    ]
    curve = _make_curve(
        1062.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (1044.0, 1046.5, 0.0),
            (1046.8, 1048.3, 0.0),
        ],
    )
    _assert_runs_approx(
        t.silent_runs(curve, 1043.517, 1049.119),
        [[1044.0, 1046.5], [1046.8, 1048.3]],
    )

    clamped = t.clamp_long_words(words, curve)
    assert clamped[1]["end"] == pytest.approx(1044.0)
    assert clamped[1]["clamped_from"] == pytest.approx(1049.119)

    pauses = t.find_pauses(clamped, 1038.0, 1060.0)
    assert len(pauses) == 1
    assert pauses[0].start == pytest.approx(1044.0)
    assert pauses[0].end == pytest.approx(1049.119)

    plan = t.plan_cuts(pauses, 1038.0, 1060.0, curve=curve)
    p0 = plan.pauses[0]
    assert _pf(p0, "kept") is False
    assert _pf(p0, "why") == "cut_partial"
    assert len(plan.cuts) == 1
    assert list(plan.cuts[0]) == pytest.approx([1044.12, 1048.25])
    assert p0.to_json()["cuts"] == [[1044.12, 1048.25]]
    assert "cut" not in p0.to_json()
    assert plan.removed_s == pytest.approx(1048.25 - 1044.12)
    assert plan.to_json()["cuts_n"] == 1

    remapped = t.remap_words(clamped, plan)
    by_w = {w["word"]: w for w in remapped}
    assert by_w["seconds?"]["end"] - by_w["seconds?"]["start"] == pytest.approx(
        1044.0 - 1043.517, abs=0.005
    )


def test_expected_real_case_planned_pause_trimmed():
    t = _tighten()
    words = _make_words([
        ("before", 1040.0, 1049.119),
        ("after", 1051.941, 1060.0),
    ])
    curve = _make_curve(
        1062.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(1049.6, 1051.9, 0.0)],
    )
    _assert_runs_approx(
        t.silent_runs(curve, 1049.119, 1051.941),
        [[1049.6, 1051.9]],
    )

    pauses = t.find_pauses(words, 1038.0, 1060.5)
    assert len(pauses) == 1
    assert pauses[0].start == pytest.approx(1049.119)
    assert pauses[0].end == pytest.approx(1051.941)

    plan = t.plan_cuts(pauses, 1038.0, 1060.5, keep_ids=("p1",), curve=curve)
    p0 = plan.pauses[0]
    assert _pf(p0, "kept") is True
    assert _pf(p0, "why") == "planned_trimmed"
    assert len(plan.cuts) == 1
    assert list(plan.cuts[0]) == pytest.approx([1050.0, 1051.5])
    assert p0.to_json()["cuts"] == [[1050.0, 1051.5]]
    assert "cut" not in p0.to_json()
    assert plan.removed_s == pytest.approx(1.5)
    assert plan.to_json()["cuts_n"] == 1


def test_stage_expected_real_case_seconds_word(tmp_path, monkeypatch):
    # Real case word "seconds?" 1043.517..1049.119 with loud tail after two silent runs.
    s1, t1 = make_sentence(CLEAN_HOOK, 1037.8)
    assert t1 < 1042.45
    pre = [
        {"word": "Give", "start": 1042.50, "end": 1042.75, "_seg": 0},
        {"word": "me", "start": 1042.80, "end": 1043.00, "_seg": 0},
        {"word": "twenty", "start": 1043.05, "end": 1043.45, "_seg": 0},
        {"word": "seconds?", "start": 1043.517, "end": 1049.119, "_seg": 0},
    ]
    s2, t2 = make_sentence(CLEAN_FOLLOW, 1049.119)
    s3, t3 = make_sentence(CLEAN_THIRD, round(t2 + 0.10, 4))
    s4, t4 = make_sentence(CLEAN_FOURTH, round(t3 + 0.10, 4))
    words_sec = s1 + pre + s2 + s3 + s4
    end_sec = round(t4 + 0.2, 4)
    curve_sec = _make_curve(
        end_sec + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(1044.0, 1046.5, 0.0), (1046.8, 1048.3, 0.0)],
    )
    curve_sec["arousal"] = list(curve_sec["rms"])
    curve_sec["arousal_grid_sec"] = curve_sec["grid_sec"]

    out_sec, _ = _run_stage_third_pass(
        tmp_path,
        monkeypatch,
        words_sec,
        [_score_clip(1037.8, end_sec)],
        curve_sec,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="real_seconds",
    )
    u_sec = out_sec["units"]["0"]
    sec_pauses = [p for p in u_sec["tightening"]["pauses"] if abs(p["start"] - 1044.0) < 0.05]
    assert len(sec_pauses) == 1
    assert sec_pauses[0]["kept"] is False
    assert sec_pauses[0]["why"] == "cut_partial"
    assert "cut" not in sec_pauses[0]
    assert sec_pauses[0].get("cuts") == [[1044.12, 1048.25]]
    assert u_sec["tightening"]["cuts_n"] == 1


def test_stage_expected_real_case_planned_pause(tmp_path, monkeypatch):
    # Real case planned pause 1049.119..1051.941 silent on 1049.6..1051.9.
    p_s1, p_t1 = make_sentence(CLEAN_HOOK, 1040.0)
    p_s2, _ = make_sentence(CLEAN_FOLLOW, round(p_t1 + 0.10, 4))
    assert p_s2[-1]["end"] < 1048.8
    p_s2.append({"word": "Wait.", "start": 1048.85, "end": 1049.119, "_seg": 0})
    p_s3, p_t3 = make_sentence(CLEAN_THIRD, 1051.941)
    p_s4, p_t4 = make_sentence(CLEAN_FOURTH, round(p_t3 + 0.10, 4))
    words_pl = p_s1 + p_s2 + p_s3 + p_s4
    end_pl = round(p_t4 + 0.2, 4)
    curve_pl = _make_curve(
        end_pl + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(1049.6, 1051.9, 0.0)],
    )
    curve_pl["arousal"] = list(curve_pl["rms"])
    curve_pl["arousal_grid_sec"] = curve_pl["grid_sec"]

    out_pl, _ = _run_stage_third_pass(
        tmp_path,
        monkeypatch,
        words_pl,
        [_score_clip(1040.0, end_pl)],
        curve_pl,
        keep_pauses=["p1"],
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="real_planned",
    )
    u_pl = out_pl["units"]["0"]
    pl_pauses = [p for p in u_pl["tightening"]["pauses"] if abs(p["start"] - 1049.119) < 0.05]
    assert len(pl_pauses) == 1
    assert pl_pauses[0]["kept"] is True
    assert pl_pauses[0]["why"] == "planned_trimmed"
    assert "cut" not in pl_pauses[0]
    assert pl_pauses[0].get("cuts") == [[1050.0, 1051.5]]
    assert u_pl["tightening"]["cuts_n"] == 1


# ---------------------------------------------------------------------------
# Controls (must pass before and after third pass implementation)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "curve",
    [
        None,
        {},
        {"grid_sec": 0.1, "rms": []},
        {"grid_sec": 0.0, "rms": [0.0] * 200},
    ],
    ids=["none", "empty_dict", "empty_rms", "zero_grid"],
)
def test_control_no_curve_behaves_as_before(curve):
    t = _tighten()
    # Long word is unchanged without a curve.
    long_words = [
        {"word": "seconds?", "start": 1043.517, "end": 1049.119, "speaker": 0},
        {"word": "Next", "start": 1049.119, "end": 1049.55, "speaker": 0},
    ]
    clamped = t.clamp_long_words(long_words, curve)
    assert clamped == long_words
    assert "clamped_from" not in clamped[0]

    # Long planned pause stays whole without a curve.
    words = _make_words([
        ("before", 1040.0, 1049.119),
        ("after", 1051.941, 1055.0),
        ("end", 1057.0, 1062.0),
    ])
    pauses = t.find_pauses(words, 1038.0, 1062.0)
    plan = t.plan_cuts(
        pauses,
        1038.0,
        1062.0,
        keep_ids=("p1",),
        loudness=lambda _a, _b: -50.0,
        curve=curve,
    )
    assert _pf(plan.pauses[0], "kept") is True
    assert _pf(plan.pauses[0], "why") == "planned"
    assert "cuts" not in plan.pauses[0].to_json()
    assert _pf(plan.pauses[1], "kept") is False
    assert _pf(plan.pauses[1], "why") == "cut"
    assert len(plan.cuts) == 1
    assert list(plan.cuts[0]) == pytest.approx([1055.12, 1056.88])


def test_control_planned_pause_with_short_silence_stays():
    t = _tighten()
    # Three planned pauses with a valid curve:
    # - p1 [2.0, 3.1]: exact 1.1 s silent run (<= PLANNED_KEEP_MAX_S + 0.3) -> stays whole.
    # - p2 [5.0, 5.8]: 0.8 s silent run -> stays whole.
    # - p3 [8.0, 10.5]: loud 1.6 s + short 0.9 s silent run [9.6, 10.5] -> stays whole.
    # - p4 [12.0, 14.5]: loud throughout -> stays whole.
    words = _make_words([
        ("w0", 0.0, 2.0),
        ("w1", 3.1, 5.0),
        ("w2", 5.8, 8.0),
        ("w3", 10.5, 12.0),
        ("w4", 14.5, 18.0),
    ])
    curve = _make_curve(
        20.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(2.0, 3.1, 0.0), (5.0, 5.8, 0.0), (9.6, 10.5, 0.0)],
    )
    plan = t.plan_cuts(
        t.find_pauses(words, 0.0, 18.0),
        0.0,
        18.0,
        keep_ids=("p1", "p2", "p3", "p4"),
        curve=curve,
    )
    assert [_pf(p, "kept") for p in plan.pauses] == [True, True, True, True]
    assert [_pf(p, "why") for p in plan.pauses] == ["planned", "planned", "planned", "planned"]
    assert plan.cuts == []
    assert plan.removed_s == pytest.approx(0.0)
    for p in plan.pauses:
        assert "cuts" not in p.to_json()


def test_control_event_pause_not_trimmed_even_when_long_and_silent():
    t = _tighten()
    words = _make_words([("a", 0.0, 3.0), ("b", 6.0, 12.0)])
    curve = _make_curve(14.0, grid_sec=0.1, default_rms=0.0)
    plan = t.plan_cuts(
        t.find_pauses(words, 0.0, 12.0),
        0.0,
        12.0,
        events=[{"type": "laugh", "start": 3.0, "end": 5.5}],
        keep_ids=("p1",),
        curve=curve,
    )
    assert _pf(plan.pauses[0], "kept") is True
    assert _pf(plan.pauses[0], "why") == "event"
    assert plan.cuts == []
    assert "cuts" not in plan.pauses[0].to_json()


def test_control_short_word_with_mid_word_silence_unchanged():
    t = _tighten()
    words = [{"word": "exact_1s", "start": 2.0, "end": 3.0}]
    curve = _make_curve(5.0, grid_sec=0.1, default_rms=0.1, spans=[(2.3, 2.7, 0.0)])
    out = t.clamp_long_words(words, curve)
    assert out[0]["end"] == pytest.approx(3.0)
    assert "clamped_from" not in out[0]


def test_control_stage_short_planned_pause_stays_planned_and_no_curve_keeps_long(tmp_path, monkeypatch):
    # Short planned pause (0.9 s silent) with curve stays whole as why="planned".
    s1, t1 = make_sentence(CLEAN_HOOK, 10.0)
    s2, t2 = make_sentence(CLEAN_FOLLOW, round(t1 + 0.90, 4))
    s3, t3 = make_sentence(CLEAN_THIRD, round(t2 + 0.10, 4))
    s4, t4 = make_sentence(CLEAN_FOURTH, round(t3 + 0.10, 4))
    words_short = s1 + s2 + s3 + s4
    end_short = round(t4 + 0.2, 4)
    curve_short = _make_curve(
        end_short + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(t1, round(t1 + 0.90, 4), 0.0)],
    )
    curve_short["arousal"] = list(curve_short["rms"])
    curve_short["arousal_grid_sec"] = curve_short["grid_sec"]

    out_short, _ = _run_stage_third_pass(
        tmp_path,
        monkeypatch,
        words_short,
        [_score_clip(10.0, end_short)],
        curve_short,
        keep_pauses=["p1"],
        autoclip_opts={"tighten": True, "min_length_s": 8.0},
        run_tag="ctrl_short_planned",
    )
    p_short = out_short["units"]["0"]["tightening"]["pauses"][0]
    assert p_short["kept"] is True
    assert p_short["why"] == "planned"
    assert "cuts" not in p_short
    assert out_short["units"]["0"]["tightening"]["cuts_n"] == 0

    # Long planned pause (2.5 s) without a curve stays whole as why="planned".
    l1, lt1 = make_sentence(CLEAN_HOOK, 10.0)
    l2, lt2 = make_sentence(CLEAN_FOLLOW, round(lt1 + 0.10, 4))
    l3, lt3 = make_sentence(CLEAN_THIRD, round(lt2 + 2.50, 4))
    l4, lt4 = make_sentence(CLEAN_FOURTH, round(lt3 + 0.10, 4))
    words_long = l1 + l2 + l3 + l4
    end_long = round(lt4 + 0.2, 4)

    out_noc, _ = _run_stage_third_pass(
        tmp_path,
        monkeypatch,
        words_long,
        [_score_clip(10.0, end_long)],
        {},
        keep_pauses=["p1"],
        autoclip_opts={"tighten": True, "min_length_s": 8.0},
        run_tag="ctrl_long_no_curve",
    )
    p_noc = out_noc["units"]["0"]["tightening"]["pauses"][0]
    assert p_noc["kept"] is True
    assert p_noc["why"] == "planned"
    assert "cuts" not in p_noc
    assert out_noc["units"]["0"]["tightening"]["cuts_n"] == 0
