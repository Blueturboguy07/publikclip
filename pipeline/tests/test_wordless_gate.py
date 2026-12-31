"""Spec tests for the single-unit wordless gate (ROUND-SPEC.md).

Covers:
- Section 1: tighten.longest_wordless(words, plan, events=()) -> tuple[float, float]
- Section 2: Single-unit wordless gate through AutoclipStage (shorten, re-plan and
  recompute length fields, captions and words stop at new end, reject with
  wordless_mid + wordless_s, reject when shortened window still holds a stretch
  above 3.0 s, and controls for laugh event, <= 3.0 s stretches, tightening off,
  and storyline units).

Written from ROUND-SPEC.md and existing test helpers only.
"""

from __future__ import annotations

import copy

import pytest

from tests import test_tighten_fourth_pass as fourth_pass_mod
from tests.test_mid_wordless import _run_stage_with_client
from tests.test_storyline_edits_record import (
    _clean_moment,
    _storyline_units,
)
from tests.test_tighten_fourth_pass import (
    _ass_caption_events,
    _run_stage,
    _run_stage_and_render_captions,
    _writer_fixed_tail_s,
)
from tests.test_tighten_partial import _make_curve, _make_words, _pf, _tighten
from tests.test_tighten_stage import (
    CLEAN_FOLLOW,
    CLEAN_HOOK,
    CLEAN_THIRD,
    _FakeSpokenClient,
    _clean_four_sentences,
    _score_clip,
    make_sentence,
)


AMP_MINUS_25 = 10.0 ** (-25.0 / 20.0)


class _NoPayoffSpokenClient(_FakeSpokenClient):
    """Fake planner with no payoff sentence recorded (-1) so Rule 2 does not block shortening."""

    def _plan_entry(self, idx: int, payoff_sentence: int) -> dict:
        return super()._plan_entry(idx, -1)


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _fill_continuous_speech(
    start: float,
    target_end: float,
    *,
    first_word: str | None = None,
    last_word: str | None = None,
    use_hook_first: bool = True,
) -> list[dict]:
    """Fill [start, target_end] with continuous short spoken words (no pause >= 0.25 s).

    Starts with CLEAN_HOOK when use_hook_first=True so hook evaluation always passes
    without re-anchoring, and ends cleanly at exact target_end.
    """
    assert target_end - start >= 0.45, (start, target_end)
    body_pool = [
        CLEAN_FOLLOW,
        CLEAN_THIRD,
        "She checked every wooden locker along the hallway before picking her answer.",
        "The audience watched quietly as the curtain lifted over the hidden table.",
        "Every contestant waited for the host to reveal what stayed behind the door.",
    ]
    words: list[dict] = []
    cur = start
    idx = 0
    while True:
        line = CLEAN_HOOK if (idx == 0 and use_hook_first) else body_pool[idx % len(body_pool)]
        cand, cand_end = make_sentence(line, cur, word_dur=0.25, word_gap=0.05)
        if cand_end + 0.35 <= target_end:
            words.extend(cand)
            cur = round(cand_end + 0.08, 4)
            idx += 1
        else:
            break

    rem = round(target_end - cur, 4)
    if rem >= 0.20:
        filler = [
            "Every", "single", "player", "watched", "the", "wooden", "locker",
            "on", "the", "quiet", "hallway", "table", "before", "the",
            "clock", "stopped", "tonight",
        ]
        n_words = max(1, int(rem / 0.30))
        gap = 0.05 if n_words > 1 else 0.0
        wdur = (rem - gap * (n_words - 1)) / n_words
        if wdur > 0.55:
            n_words = max(2, int(rem / 0.30) + 1)
            gap = 0.05
            wdur = (rem - gap * (n_words - 1)) / n_words
        t = cur
        for i in range(n_words):
            tok = filler[i % len(filler)]
            if i == n_words - 1:
                tok = f"{tok.rstrip('.!?')}."
            ws = round(cur if i == 0 else t, 4)
            we = round(target_end if i == n_words - 1 else t + wdur, 4)
            words.append({"word": tok, "start": ws, "end": we, "_seg": 0})
            t += wdur + gap
    else:
        assert words
        words[-1]["end"] = round(target_end, 4)

    if first_word is not None:
        words[0]["word"] = first_word
    if last_word is not None:
        words[-1]["word"] = last_word

    assert words[0]["start"] == pytest.approx(start, abs=1e-4)
    assert words[-1]["end"] == pytest.approx(target_end, abs=1e-4)
    for a, b in zip(words, words[1:]):
        assert b["start"] - a["end"] < 0.25, (a, b)
    for w in words:
        assert 0.05 <= (w["end"] - w["start"]) <= 0.70, w
    return words


def _expected_case1_fixture(
    *,
    last_before_gap: str | None = None,
    first_after_gap: str | None = None,
) -> tuple[list[dict], dict, list[dict]]:
    """Spec Expected #1 fixture:
    - Words continuous 1014.9..1044.0 (29.1 s)
    - Loud 7.94 s gap 1044.0..1051.94 (kept whole by share_cap because a later 12.5 s
      pause 1053.5..1066.0 takes 11.5 s and 11.5 + 6.94 = 18.44 > 0.35 * 52.1 = 18.235)
    - Speech 1051.94..1053.5 and 1066.0..1066.65 (+0.35 s tail -> window [1014.9, 1067.0], 52.1 s)
    """
    w_before = _fill_continuous_speech(1014.9, 1044.0, last_word=last_before_gap)
    w_mid = _fill_continuous_speech(
        1051.94,
        1053.5,
        first_word=first_after_gap,
        use_hook_first=False,
    )
    w_end = [
        {"word": "Game", "start": 1066.00, "end": 1066.30, "_seg": 0},
        {"word": "over.", "start": 1066.35, "end": 1066.65, "_seg": 0},
    ]
    words = w_before + w_mid + w_end
    curve = _make_curve(1072.0, grid_sec=0.1, default_rms=AMP_MINUS_25)
    clips = [_score_clip(1014.9, 1067.0, score=0.90)]
    return words, curve, clips


def _expected_case2_8s_gap_fixture() -> tuple[list[dict], dict, list[dict]]:
    """Spec Expected #2 fixture:
    - Words continuous 1014.9..1022.9 (8.0 s, clean opening past 5.0 s)
    - Loud 7.94 s gap 1022.9..1030.84 (kept whole by share_cap against a later 10.0 s pause:
      9.0 + 6.94 = 15.94 > 0.35 * 40.0 = 14.0)
    - Speech 1030.84..1033.0, loud 10.0 s pause 1033.0..1043.0, speech 1043.0..1054.55
      (+0.35 s tail -> window [1014.9, 1054.9], 40.0 s)
    """
    w_before = _fill_continuous_speech(1014.9, 1022.9)
    w_mid = _fill_continuous_speech(1030.84, 1033.0, use_hook_first=False)
    w_after = _fill_continuous_speech(1043.0, 1054.55, use_hook_first=False)
    words = w_before + w_mid + w_after
    curve = _make_curve(1060.0, grid_sec=0.1, default_rms=AMP_MINUS_25)
    clips = [_score_clip(1014.9, 1054.9, score=0.80)]
    return words, curve, clips


def _real_footage_replan_bucket_fixture() -> tuple[list[dict], dict, list[dict]]:
    """Real-footage-style fixture where shortening re-plans over an earlier trimmed pause
    and moves the unit from bucket '25-45' (~34.7 s) into '15-25' (~19.8 s):
    - 1014.9..1021.0: continuous speech (6.1 s, clean opening)
    - 1021.0..1031.4: 10.4 s loud transition (trimmed to 1.0 s -> removes 9.4 s)
    - 1031.4..1044.0: continuous speech (12.6 s)
    - 1044.0..1051.94: 7.94 s loud pause (wants 6.94 s cut -> undone by share_cap!)
    - 1051.94..1055.0: speech (3.06 s)
    - 1055.0..1064.0: 9.0 s loud pause (trimmed to 1.0 s -> removes 8.0 s)
    - 1064.0..1066.65: closing speech (+0.35 s tail -> window [1014.9, 1067.0], 52.1 s)
    Full window 52.1 s (cap 18.235 s): 9.4 + 6.94 + 8.0 = 24.34 > 18.235 -> undoes 6.94 s,
    leaving 9.4 + 8.0 = 17.4 <= 18.235 (tightened duration 34.7 s -> bucket '25-45').
    Shortened window [1014.9, 1044.12] (29.22 s, cap 10.227 s): 9.4 <= 10.227 -> 10.4 s
    transition stays trimmed to 1.0 s, tightened duration 19.82 s -> bucket '15-25'!
    """
    w1 = _fill_continuous_speech(1014.9, 1021.0)
    w2 = _fill_continuous_speech(1031.4, 1044.0, use_hook_first=False)
    w3 = _fill_continuous_speech(1051.94, 1055.0, use_hook_first=False)
    w4 = _fill_continuous_speech(1064.0, 1066.65, use_hook_first=False)
    words = w1 + w2 + w3 + w4
    curve = _make_curve(1072.0, grid_sec=0.1, default_rms=AMP_MINUS_25)
    clips = [_score_clip(1014.9, 1067.0, score=0.90)]
    return words, curve, clips


def _shortening_leaves_another_stretch_fixture() -> tuple[list[dict], dict, list[dict]]:
    """Fixture where shortening to source_start + WORD_PAD_S meets min_length_s (29.22 >= 15)
    but re-planning over the shorter window pushes an earlier 11.5 s pause over the 35% share cap:
    - 1014.9..1021.0: speech (6.1 s, clean opening; < 15 s)
    - 1021.0..1032.5: 11.5 s loud pause (wants 10.5 s cut)
    - 1032.5..1044.0: speech (11.5 s)
    - 1044.0..1053.0: 9.0 s loud pause (wants 8.0 s cut)
    - 1053.0..1066.65: speech (+0.35 s tail -> window [1014.9, 1067.0], 52.1 s)
    Full window 52.1 s (cap 18.235 s): 10.5 + 8.0 = 18.5 > 18.235 -> undoes 8.0 s (9.0 s kept),
    keeps 10.5 s cut (11.5 s trimmed to 1.0 s). longest_wordless = (9.0, 1044.0).
    Shortened [1014.9, 1044.12] (29.22 s, cap 10.227 s): 10.5 > 10.227 -> share_cap undoes
    the 11.5 s pause, leaving an 11.5 s (> 3.0 s) stretch in the shortened unit!
    """
    w1 = _fill_continuous_speech(1014.9, 1021.0)
    w2 = _fill_continuous_speech(1032.5, 1044.0, use_hook_first=False)
    w3 = _fill_continuous_speech(1053.0, 1066.65, use_hook_first=False)
    words = w1 + w2 + w3
    curve = _make_curve(1072.0, grid_sec=0.1, default_rms=AMP_MINUS_25)
    clips = [_score_clip(1014.9, 1067.0, score=0.80)]
    return words, curve, clips


def _silent_pauses_before_long_stretch_fixture(
    pre_stretch_s: float,
    *,
    start: float = 100.0,
    gap_s: float = 1.5,
    stretch_s: float = 14.0,
    score: float = 0.85,
) -> tuple[list[dict], dict, list[dict], float]:
    """Single unit with two fully silent gaps inside the part before a late wordless stretch.

    Layout on a completely silent curve (default_rms=0.0):
    - [start, start + 6.0]: clean opening speech (6.0 s, past 5.0 s hook window)
    - [start + 6.0, start + 6.0 + gap_s]: fully silent pause #1 (1.5 s)
    - [start + 6.0 + gap_s, start + 10.0 + gap_s]: speech (4.0 s)
    - [start + 10.0 + gap_s, start + 10.0 + 2*gap_s]: fully silent pause #2 (1.5 s)
    - [start + 10.0 + 2*gap_s, gap_start]: speech up to start + pre_stretch_s
    - [gap_start, gap_start + stretch_s]: late wordless stretch (14.0 s > 3.0 s;
      cut alone is 13.76 s > 0.35 * window_len so share_cap keeps it whole)
    - [gap_start + stretch_s, gap_start + stretch_s + 1.65]: closing speech (+0.35 s tail)
    """
    g1_s = round(start + 6.0, 4)
    g1_e = round(g1_s + gap_s, 4)
    g2_s = round(g1_e + 4.0, 4)
    g2_e = round(g2_s + gap_s, 4)
    gap_start = round(start + pre_stretch_s, 4)
    gap_end = round(gap_start + stretch_s, 4)
    close_end = round(gap_end + 1.65, 4)
    clip_end = round(gap_end + 2.0, 4)

    w1 = _fill_continuous_speech(start, g1_s)
    w2 = _fill_continuous_speech(g1_e, g2_s, use_hook_first=False)
    w3 = _fill_continuous_speech(g2_e, gap_start, use_hook_first=False)
    w4 = _fill_continuous_speech(gap_end, close_end, use_hook_first=False)
    words = w1 + w2 + w3 + w4
    curve = _make_curve(clip_end + 5.0, grid_sec=0.1, default_rms=0.0)
    clips = [_score_clip(start, clip_end, score=score)]
    return words, curve, clips, gap_start


# ---------------------------------------------------------------------------
# Section 1: tighten.longest_wordless(words, plan, events=()) -> tuple[float, float]
# ---------------------------------------------------------------------------


def test_sec1_export_signature_and_return_type():
    t = _tighten()
    assert callable(getattr(t, "longest_wordless", None))

    words = _make_words([("a", 10.0, 12.0), ("b", 15.5, 18.0)])
    plan = t.plan_from_keep_ranges([[10.0, 18.0]])
    res = t.longest_wordless(words, plan)
    assert isinstance(res, tuple)
    assert len(res) == 2
    length, src_start = res
    assert isinstance(length, float)
    assert isinstance(src_start, float)
    assert length == pytest.approx(3.5)
    assert src_start == pytest.approx(12.0)


def test_sec1_fewer_than_two_words_returns_zero_and_window_start():
    t = _tighten()
    uncut = t.plan_from_keep_ranges([[10.0, 25.0]])
    cut = t.plan_from_keep_ranges([[10.0, 13.0], [16.0, 25.0]])

    # Zero words
    for plan in (uncut, cut):
        length, src_start = t.longest_wordless([], plan)
        assert length == pytest.approx(0.0)
        assert src_start == pytest.approx(10.0)

    # Single word (even with long leading and trailing silence)
    solo = _make_words([("only", 17.0, 17.5)])
    for plan in (uncut, cut):
        length, src_start = t.longest_wordless(solo, plan)
        assert length == pytest.approx(0.0)
        assert src_start == pytest.approx(10.0)


def test_sec1_leading_and_trailing_stretches_not_included():
    t = _tighten()
    plan = t.plan_from_keep_ranges([[10.0, 35.0]])

    # 6.0 s before first word, 1.5 s between words, 11.0 s after last word -> only 1.5 s counts.
    words = _make_words([
        ("first", 16.0, 17.0),
        ("second", 18.5, 20.0),
        ("third", 20.5, 24.0),
    ])
    length, src_start = t.longest_wordless(words, plan)
    assert length == pytest.approx(1.5)
    assert src_start == pytest.approx(17.0)

    # Contiguous words with huge leading (7.0 s) and trailing (9.0 s) silence -> 0.0.
    contig = _make_words([
        ("one", 17.0, 21.0),
        ("two", 21.0, 26.0),
    ])
    length_c, _src_c = t.longest_wordless(contig, plan)
    assert length_c == pytest.approx(0.0)


def test_sec1_picks_longest_anywhere_in_unit_and_returns_source_start():
    t = _tighten()
    plan = t.plan_from_keep_ranges([[10.0, 60.0]])

    # Gaps at early (1.2 s), mid (2.4 s), and late well past 5 s (6.8 s at source 42.0).
    words = _make_words([
        ("w0", 10.0, 11.0),
        ("w1", 12.2, 20.0),
        ("w2", 22.4, 42.0),
        ("w3", 48.8, 55.0),
        ("w4", 56.5, 60.0),
    ])
    length, src_start = t.longest_wordless(words, plan)
    assert length == pytest.approx(6.8)
    assert src_start == pytest.approx(42.0)


def test_sec1_uses_output_time_with_cuts_and_preserves_source_start():
    t = _tighten()

    # A) Single cut inside a gap shrinks output length; source_start stays preceding word end.
    words_a = _make_words([("a", 10.0, 12.0), ("b", 20.0, 25.0)])
    plan_a = t.plan_from_keep_ranges([[10.0, 13.0], [18.0, 25.0]])  # 5.0 s cut inside 8.0 s gap
    length_a, src_a = t.longest_wordless(words_a, plan_a)
    assert length_a == pytest.approx(3.0)
    assert src_a == pytest.approx(12.0)

    # B) Multiple cuts inside one gap shrink output length by sum of cuts.
    words_b = _make_words([("a", 10.0, 12.0), ("b", 22.0, 26.0)])
    plan_b = t.plan_from_keep_ranges([[10.0, 12.5], [15.0, 17.0], [20.5, 26.0]])  # 2.5 + 3.5 = 6.0 cut
    length_b, src_b = t.longest_wordless(words_b, plan_b)
    assert length_b == pytest.approx(4.0)
    assert src_b == pytest.approx(12.0)

    # C) Longer raw gap shrunk by a cut loses to a shorter uncut gap; earlier cut shifts output
    # time of the winning gap without changing its source_start!
    words_c = _make_words([
        ("a", 10.0, 12.0),
        ("b", 22.0, 25.0),   # raw gap 10.0 s, cut [12.5, 20.5] (8.0 s) -> output 2.0 s
        ("c", 29.5, 34.0),   # raw gap 4.5 s uncut (output 4.5 s, starts at source 25.0, output 7.0)
    ])
    plan_c = t.plan_from_keep_ranges([[10.0, 12.5], [20.5, 34.0]])
    assert t.to_output_time(25.0, plan_c) == pytest.approx(7.0)
    assert t.to_output_time(29.5, plan_c) == pytest.approx(11.5)
    length_c, src_c = t.longest_wordless(words_c, plan_c)
    assert length_c == pytest.approx(4.5)
    assert src_c == pytest.approx(25.0)

    # D) Already-shortened words (with clamped_from) use word["end"], not clamped_from.
    words_d = [
        {"word": "seconds?", "start": 1043.5, "end": 1044.0, "clamped_from": 1049.1},
        {"word": "Guys,", "start": 1051.94, "end": 1052.4},
    ]
    plan_d = t.plan_from_keep_ranges([[1014.9, 1067.0]])
    length_d, src_d = t.longest_wordless(words_d, plan_d)
    assert length_d == pytest.approx(7.94)
    assert src_d == pytest.approx(1044.0)


def test_sec1_real_footage_case_numbers():
    t = _tighten()
    # Continuous 1014.9..1044.0 with an earlier 10.4 s transition trimmed to 1.0 s,
    # then 7.94 s gap 1044.0..1051.94 kept whole, then continuous to 1067.0.
    words = (
        _fill_continuous_speech(1014.9, 1020.0)
        + _fill_continuous_speech(1030.4, 1044.0, use_hook_first=False)
        + _fill_continuous_speech(1051.94, 1067.0, use_hook_first=False)
    )
    plan = t.plan_from_keep_ranges([[1014.9, 1020.5], [1029.9, 1067.0]])
    length, src_start = t.longest_wordless(words, plan)
    assert length == pytest.approx(7.94, abs=1e-4)
    assert src_start == pytest.approx(1044.0, abs=1e-4)


def test_sec1_event_overlap_rules_and_pause_type_ignored():
    t = _tighten()
    plan = t.plan_from_keep_ranges([[10.0, 40.0]])
    # Gap 1: [12.0, 18.0] (6.0 s), Gap 2: [22.0, 24.5] (2.5 s).
    words = _make_words([
        ("w0", 10.0, 12.0),
        ("w1", 18.0, 22.0),
        ("w2", 24.5, 40.0),
    ])

    # Exact 0.5 s overlap inside Gap 1 -> Gap 1 excused, returns Gap 2 (2.5, 22.0).
    assert t.longest_wordless(
        words, plan, events=[{"type": "laugh", "start": 14.0, "end": 14.5}]
    ) == pytest.approx((2.5, 22.0))

    # 0.49 s overlap (< 0.5 s) inside Gap 1 -> Gap 1 STILL counted (6.0, 12.0).
    assert t.longest_wordless(
        words, plan, events=[{"type": "laugh", "start": 14.0, "end": 14.49}]
    ) == pytest.approx((6.0, 12.0))

    # Boundary straddling overlap >= 0.5 s (left and right) excuses Gap 1; < 0.5 s does not.
    assert t.longest_wordless(
        words, plan, events=[{"type": "laugh", "start": 11.0, "end": 12.5}]
    ) == pytest.approx((2.5, 22.0))
    assert t.longest_wordless(
        words, plan, events=[{"type": "laugh", "start": 17.5, "end": 19.0}]
    ) == pytest.approx((2.5, 22.0))
    assert t.longest_wordless(
        words, plan, events=[{"type": "laugh", "start": 11.0, "end": 12.49}]
    ) == pytest.approx((6.0, 12.0))
    assert t.longest_wordless(
        words, plan, events=[{"type": "laugh", "start": 17.51, "end": 19.0}]
    ) == pytest.approx((6.0, 12.0))

    # Other non-speech event types also excuse the stretch.
    for ev_type in ("applause", "cheer", "music"):
        assert t.longest_wordless(
            words, plan, events=[{"type": ev_type, "start": 14.0, "end": 15.0}]
        ) == pytest.approx((2.5, 22.0))

    # Event of type "pause" is NOT a non-speech event -> Gap 1 still counted even when fully covered.
    assert t.longest_wordless(
        words, plan, events=[{"type": "pause", "start": 12.0, "end": 18.0}]
    ) == pytest.approx((6.0, 12.0))

    # Event overlap is measured in SOURCE time even after an earlier cut shifts output time.
    words_shifted = _make_words([
        ("w0", 10.0, 11.0),
        ("w1", 15.0, 16.0),  # gap 11.0..15.0 cut [11.5, 14.5] (3.0 s) -> output 1.0 s
        ("w2", 22.0, 30.0),  # gap 16.0..22.0 (6.0 s), output [2.0, 8.0]
    ])
    plan_shifted = t.plan_from_keep_ranges([[10.0, 11.5], [14.5, 30.0]])
    # Laugh at source [17.0, 18.0] overlaps source gap [16.0, 22.0] by 1.0 s -> excused!
    assert t.longest_wordless(
        words_shifted, plan_shifted, events=[{"type": "laugh", "start": 17.0, "end": 18.0}]
    ) == pytest.approx((1.0, 11.0))

    # All stretches excused -> length 0.0.
    all_excused = [
        {"type": "laugh", "start": 13.0, "end": 14.0},
        {"type": "music", "start": 22.5, "end": 23.5},
    ]
    len_zero, _src_zero = t.longest_wordless(words, plan, events=all_excused)
    assert len_zero == pytest.approx(0.0)


def test_sec1_does_not_mutate_inputs():
    t = _tighten()
    words = _make_words([("a", 10.0, 12.0), ("b", 17.0, 20.0)])
    events = [{"type": "laugh", "start": 13.0, "end": 14.0}]
    words_before = copy.deepcopy(words)
    events_before = copy.deepcopy(events)
    plan = t.plan_from_keep_ranges([[10.0, 20.0]])

    t.longest_wordless(words, plan, events=events)
    assert words == words_before
    assert events == events_before


# ---------------------------------------------------------------------------
# Section 2: The gate for single units (through AutoclipStage)
# ---------------------------------------------------------------------------


def test_sec2_expected1_share_cap_794s_gap_shortens_unit_to_1044_12(tmp_path, monkeypatch):
    t = _tighten()
    words, curve, clips = _expected_case1_fixture()

    # Fixture precondition: without the gate, plan_cuts keeps 1044.0..1051.94 whole via share_cap.
    pre_plan = t.plan_cuts(t.find_pauses(words, 1014.9, 1067.0), 1014.9, 1067.0, curve=curve)
    assert [_pf(p, "why") for p in pre_plan.pauses] == ["share_cap", "wordless_trimmed"]
    assert pre_plan.pauses[0].start == pytest.approx(1044.0)
    assert pre_plan.pauses[0].end == pytest.approx(1051.94)

    out = _run_stage_with_client(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NoPayoffSpokenClient(),
        autoclip_opts={
            "tighten": True,
            "min_length_s": 15.0,
            "max_length_s": 70.0,
            "length_bucket": "25-45",
        },
        run_tag="sec2_exp1_shorten",
    )

    assert "0" not in out["rejected"]
    assert out["order"] == [0]
    unit = out["units"]["0"]

    expected_end = round(1044.0 + t.WORD_PAD_S, 4)  # 1044.12
    assert expected_end == pytest.approx(1044.12)
    assert unit["start"] == pytest.approx(1014.9, abs=0.05)
    assert unit["end"] == pytest.approx(1044.12, abs=0.02)
    assert unit["wordless_cut_end"] == pytest.approx(1044.12, abs=0.02)
    assert unit["segments"][0]["end"] == pytest.approx(1044.12, abs=0.02)
    assert unit["keep_ranges"][-1][1] == pytest.approx(1044.12, abs=0.02)
    assert unit["tightening"]["keep_ranges"][-1][1] == pytest.approx(1044.12, abs=0.02)
    assert unit["end"] - unit["start"] == pytest.approx(29.22, abs=0.05)
    assert unit["duration"] == pytest.approx(unit["tightening"]["duration"], abs=0.02)
    assert unit["duration"] >= 15.0

    # Length fields worked out again for the shortened duration.
    assert unit["length"]["duration"] == pytest.approx(unit["duration"], abs=0.02)
    assert unit["length"]["bucket"] == "25-45"
    assert unit["length"]["bucket_met"] is True

    # Final plan has no wordless stretch above MID_WORDLESS_MAX_S (3.0 s).
    final_plan = t.plan_from_keep_ranges(unit["keep_ranges"])
    kept_words = [w for w in words if w["start"] >= unit["start"] - 0.05 and w["end"] <= unit["end"] + 0.05]
    final_len, _ = t.longest_wordless(kept_words, final_plan)
    assert final_len <= t.MID_WORDLESS_MAX_S


def test_sec2_shortened_unit_replans_and_recomputes_length_bucket(tmp_path, monkeypatch):
    t = _tighten()
    words, curve, clips = _real_footage_replan_bucket_fixture()

    # Fixture precondition: full window keeps 1044.0..1051.94 as share_cap (tightened ~34.7 s);
    # shorter window [1014.9, 1044.12] trims 1021.0..1031.4 to 1.0 s (tightened ~19.82 s -> '15-25').
    full_plan = t.plan_cuts(t.find_pauses(words, 1014.9, 1067.0), 1014.9, 1067.0, curve=curve)
    assert [_pf(p, "why") for p in full_plan.pauses] == [
        "wordless_trimmed",
        "share_cap",
        "wordless_trimmed",
    ]
    assert full_plan.duration == pytest.approx(34.7, abs=0.1)

    out = _run_stage_with_client(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=_NoPayoffSpokenClient(),
        autoclip_opts={
            "tighten": True,
            "min_length_s": 15.0,
            "max_length_s": 70.0,
            "length_bucket": "15-25",
        },
        run_tag="sec2_replan_bucket",
    )

    assert "0" not in out["rejected"]
    unit = out["units"]["0"]
    assert unit["start"] == pytest.approx(1014.9, abs=0.05)
    assert unit["end"] == pytest.approx(1044.12, abs=0.02)
    assert unit["wordless_cut_end"] == pytest.approx(1044.12, abs=0.02)

    # Re-planned over [1014.9, 1044.12]: earlier 10.4 s transition stays trimmed to 1.0 s.
    assert unit["tightening"]["cuts_n"] == 1
    assert unit["tightening"]["removed_s"] == pytest.approx(9.4, abs=0.1)
    assert unit["duration"] == pytest.approx(19.82, abs=0.15)
    assert 15.0 <= unit["duration"] <= 25.0

    # Length bucket and length fields recomputed from '25-45' (bucket_met=False) to '15-25' (True).
    assert unit["length"]["duration"] == pytest.approx(unit["duration"], abs=0.02)
    assert unit["length"]["requested_bucket"] == "15-25"
    assert unit["length"]["bucket"] == "15-25"
    assert unit["length"]["bucket_met"] is True

    final_plan = t.plan_from_keep_ranges(unit["keep_ranges"])
    kept_words = [w for w in words if w["start"] >= unit["start"] - 0.05 and w["end"] <= unit["end"] + 0.05]
    final_len, _ = t.longest_wordless(kept_words, final_plan)
    assert final_len <= t.MID_WORDLESS_MAX_S


def test_sec2_shortened_unit_captions_and_words_stop_at_new_end(tmp_path, monkeypatch):
    words, curve, clips = _expected_case1_fixture(
        last_before_gap="BEFOREGAP.",
        first_after_gap="AFTERGAP",
    )

    monkeypatch.setattr(fourth_pass_mod, "_FakeSpokenClient", _NoPayoffSpokenClient)
    res = _run_stage_and_render_captions(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        autoclip_opts={
            "tighten": True,
            "min_length_s": 15.0,
            "max_length_s": 70.0,
            "length_bucket": "25-45",
        },
        run_tag="sec2_captions_words_stop",
    )
    unit = res["unit"]
    assert unit["start"] == pytest.approx(1014.9, abs=0.05)
    assert unit["end"] == pytest.approx(1044.12, abs=0.02)
    assert unit["wordless_cut_end"] == pytest.approx(1044.12, abs=0.02)

    # Rendered .ass captions include pre-gap words, exclude post-gap words, and end at new end.
    cap_events = _ass_caption_events(res["ass"])
    assert cap_events
    all_cap_text = " ".join(text.upper() for _s, _e, text in cap_events)
    assert "BEFOREGAP" in all_cap_text
    assert "AFTERGAP" not in all_cap_text

    fixed_tail = _writer_fixed_tail_s(res["preset"])
    max_cap_end = max(end for _s, end, _text in cap_events)
    assert max_cap_end <= unit["duration"] + fixed_tail + 0.05, (
        f"caption stayed on screen until {max_cap_end:.3f}s; "
        f"expected <= {unit['duration'] + fixed_tail:.3f}s"
    )

    # If unit or segment carries a words list, those words also stop at the new end.
    for word_list in (unit.get("words"), unit["segments"][0].get("words")):
        if not word_list:
            continue
        texts = [str(w.get("word", "")).upper() for w in word_list]
        assert any("BEFOREGAP" in tok for tok in texts)
        assert all("AFTERGAP" not in tok for tok in texts)
        in_source_time = float(word_list[0]["start"]) >= unit["start"] - 1.0
        bound = unit["end"] if in_source_time else unit["duration"]
        assert max(float(w["end"]) for w in word_list) <= bound + 0.05


def test_sec2_expected2_gap_at_8s_rejected_with_wordless_mid(tmp_path, monkeypatch):
    t = _tighten()
    clean_w, clean_end = _clean_four_sentences(2.0)
    words_c1, curve_c1, clips_c1 = _expected_case2_8s_gap_fixture()

    # Precondition: 1022.9..1030.84 (7.94 s) is kept whole via share_cap.
    pre_plan = t.plan_cuts(t.find_pauses(words_c1, 1014.9, 1054.9), 1014.9, 1054.9, curve=curve_c1)
    assert [_pf(p, "why") for p in pre_plan.pauses] == ["share_cap", "wordless_trimmed"]

    clips = [_score_clip(2.0, round(clean_end + 0.2, 4), score=0.95), clips_c1[0]]
    out = _run_stage_with_client(
        tmp_path,
        monkeypatch,
        clean_w + words_c1,
        clips,
        curve_c1,
        client=_NoPayoffSpokenClient(),
        autoclip_opts={
            "tighten": True,
            "min_length_s": 15.0,
            "max_length_s": 70.0,
            "length_bucket": "25-45",
        },
        run_tag="sec2_exp2_reject_8s",
    )

    assert "1" in out["rejected"]
    assert "1" not in out["units"]
    assert 1 not in out["order"]
    rec = out["rejected"]["1"]
    assert "wordless_mid" in rec["reasons"]
    assert "wordless_s" in rec
    val = rec["wordless_s"]
    assert isinstance(val, float)
    assert val == round(val, 3)
    assert val == pytest.approx(7.94, abs=0.05)


def test_sec2_shortening_leaving_another_stretch_above_3s_is_rejected(tmp_path, monkeypatch):
    t = _tighten()
    clean_w, clean_end = _clean_four_sentences(2.0)
    words_c1, curve_c1, clips_c1 = _shortening_leaves_another_stretch_fixture()

    # Precondition: full window keeps 9.0 s pause (share_cap), and shortened window [1014.9, 1044.12]
    # has duration 29.22 >= 15.0 but share_cap undoes the 11.5 s pause (> 3.0 s)!
    full_plan = t.plan_cuts(t.find_pauses(words_c1, 1014.9, 1067.0), 1014.9, 1067.0, curve=curve_c1)
    assert [_pf(p, "why") for p in full_plan.pauses] == ["wordless_trimmed", "share_cap"]
    short_end = round(1044.0 + t.WORD_PAD_S, 4)
    short_plan = t.plan_cuts(t.find_pauses(words_c1, 1014.9, short_end), 1014.9, short_end, curve=curve_c1)
    assert [_pf(p, "why") for p in short_plan.pauses] == ["share_cap"]
    assert short_plan.duration >= 15.0

    clips = [_score_clip(2.0, round(clean_end + 0.2, 4), score=0.95), clips_c1[0]]
    out = _run_stage_with_client(
        tmp_path,
        monkeypatch,
        clean_w + words_c1,
        clips,
        curve_c1,
        client=_NoPayoffSpokenClient(),
        autoclip_opts={
            "tighten": True,
            "min_length_s": 15.0,
            "max_length_s": 70.0,
            "length_bucket": "25-45",
        },
        run_tag="sec2_reject_second_stretch",
    )

    assert "1" in out["rejected"]
    assert "1" not in out["units"]
    assert 1 not in out["order"]
    rec = out["rejected"]["1"]
    assert "wordless_mid" in rec["reasons"]
    assert "wordless_s" in rec
    val = rec["wordless_s"]
    assert isinstance(val, float)
    assert val == round(val, 3)
    assert val == pytest.approx(9.0, abs=0.05)


def test_sec2_shortened_tightened_duration_under_min_length_rejected_with_wordless_mid(
    tmp_path, monkeypatch
):
    t = _tighten()
    assert t.MIN_CUT_GAP_S == pytest.approx(0.55)
    assert t.WORD_PAD_S == pytest.approx(0.12)

    min_length_s = 15.0
    start = 100.0
    pre_stretch_s = 16.5
    gap_s = 1.5
    stretch_s = 14.0
    assert gap_s >= t.MIN_CUT_GAP_S

    clean_w, clean_end = _clean_four_sentences(2.0)
    words_c1, curve_c1, clips_c1, gap_start = _silent_pauses_before_long_stretch_fixture(
        pre_stretch_s,
        start=start,
        gap_s=gap_s,
        stretch_s=stretch_s,
        score=0.80,
    )
    clip_end = clips_c1[0]["end"]

    per_gap_cut = gap_s - 2.0 * t.WORD_PAD_S  # 1.5 - 0.24 = 1.26 s
    expected_removed = 2.0 * per_gap_cut  # 2.52 s
    expected_short_end = round(gap_start + t.WORD_PAD_S, 4)  # 116.62
    expected_short_raw = expected_short_end - start  # 16.62 s (> min_length_s)
    expected_short_dur = expected_short_raw - expected_removed  # 14.10 s (< min_length_s)
    assert per_gap_cut == pytest.approx(1.26)
    assert expected_removed == pytest.approx(2.52)
    assert expected_short_raw == pytest.approx(16.62)
    assert expected_short_raw >= min_length_s
    assert expected_short_dur == pytest.approx(14.10)
    assert expected_short_dur < min_length_s

    # Precondition: full window keeps the 14.0 s stretch whole via share_cap, while
    # re-planning over [100.0, 116.62] cuts both 1.5 s silent gaps to 14.10 s (< 15.0 s).
    full_plan = t.plan_cuts(
        t.find_pauses(words_c1, start, clip_end), start, clip_end, curve=curve_c1
    )
    assert full_plan.duration >= min_length_s
    assert _pf(full_plan.pauses[-1], "why") == "share_cap"
    full_len, full_src = t.longest_wordless(words_c1, full_plan)
    assert full_len == pytest.approx(stretch_s, abs=0.05)
    assert full_src == pytest.approx(gap_start, abs=0.02)
    assert full_len > t.MID_WORDLESS_MAX_S

    short_plan = t.plan_cuts(
        t.find_pauses(words_c1, start, expected_short_end),
        start,
        expected_short_end,
        curve=curve_c1,
    )
    assert len(short_plan.pauses) == 2
    assert all(not _pf(p, "kept") for p in short_plan.pauses)
    assert short_plan.removed_s == pytest.approx(expected_removed, abs=0.02)
    assert short_plan.duration == pytest.approx(expected_short_dur, abs=0.02)
    assert short_plan.duration < min_length_s

    clips = [_score_clip(2.0, round(clean_end + 0.2, 4), score=0.95), clips_c1[0]]
    out = _run_stage_with_client(
        tmp_path,
        monkeypatch,
        clean_w + words_c1,
        clips,
        curve_c1,
        client=_NoPayoffSpokenClient(),
        autoclip_opts={
            "tighten": True,
            "min_length_s": min_length_s,
            "max_length_s": 70.0,
            "length_bucket": "25-45",
        },
        run_tag="sec2_shortened_tightened_under_min",
    )

    assert "1" in out["rejected"]
    assert "1" not in out["units"]
    assert 1 not in out["order"]
    rec = out["rejected"]["1"]
    assert rec["reasons"] == ["wordless_mid"]
    assert "wordless_s" in rec
    val = rec["wordless_s"]
    assert isinstance(val, float)
    assert val == round(val, 3)
    assert val == pytest.approx(stretch_s, abs=0.05)


def test_sec2_shortened_tightened_duration_at_least_min_length_shortened_control(
    tmp_path, monkeypatch
):
    t = _tighten()
    assert t.MIN_CUT_GAP_S == pytest.approx(0.55)
    assert t.WORD_PAD_S == pytest.approx(0.12)

    min_length_s = 15.0
    start = 100.0
    pre_stretch_s = 18.5
    gap_s = 1.5
    stretch_s = 14.0
    assert gap_s >= t.MIN_CUT_GAP_S

    clean_w, clean_end = _clean_four_sentences(2.0)
    words_c1, curve_c1, clips_c1, gap_start = _silent_pauses_before_long_stretch_fixture(
        pre_stretch_s,
        start=start,
        gap_s=gap_s,
        stretch_s=stretch_s,
        score=0.80,
    )
    clip_end = clips_c1[0]["end"]

    per_gap_cut = gap_s - 2.0 * t.WORD_PAD_S  # 1.26 s
    expected_removed = 2.0 * per_gap_cut  # 2.52 s
    expected_short_end = round(gap_start + t.WORD_PAD_S, 4)  # 118.62
    expected_short_raw = expected_short_end - start  # 18.62 s
    expected_short_dur = expected_short_raw - expected_removed  # 16.10 s (>= min_length_s)
    assert per_gap_cut == pytest.approx(1.26)
    assert expected_removed == pytest.approx(2.52)
    assert expected_short_raw == pytest.approx(18.62)
    assert expected_short_dur == pytest.approx(16.10)
    assert expected_short_dur >= min_length_s

    # Precondition: full window keeps the 14.0 s stretch whole via share_cap, while
    # re-planning over [100.0, 118.62] cuts both 1.5 s silent gaps to 16.10 s (>= 15.0 s).
    full_plan = t.plan_cuts(
        t.find_pauses(words_c1, start, clip_end), start, clip_end, curve=curve_c1
    )
    assert full_plan.duration >= min_length_s
    assert _pf(full_plan.pauses[-1], "why") == "share_cap"
    full_len, full_src = t.longest_wordless(words_c1, full_plan)
    assert full_len == pytest.approx(stretch_s, abs=0.05)
    assert full_src == pytest.approx(gap_start, abs=0.02)
    assert full_len > t.MID_WORDLESS_MAX_S

    short_plan = t.plan_cuts(
        t.find_pauses(words_c1, start, expected_short_end),
        start,
        expected_short_end,
        curve=curve_c1,
    )
    assert len(short_plan.pauses) == 2
    assert all(not _pf(p, "kept") for p in short_plan.pauses)
    assert short_plan.removed_s == pytest.approx(expected_removed, abs=0.02)
    assert short_plan.duration == pytest.approx(expected_short_dur, abs=0.02)
    assert short_plan.duration >= min_length_s

    clips = [_score_clip(2.0, round(clean_end + 0.2, 4), score=0.95), clips_c1[0]]
    out = _run_stage_with_client(
        tmp_path,
        monkeypatch,
        clean_w + words_c1,
        clips,
        curve_c1,
        client=_NoPayoffSpokenClient(),
        autoclip_opts={
            "tighten": True,
            "min_length_s": min_length_s,
            "max_length_s": 70.0,
            "length_bucket": "25-45",
        },
        run_tag="sec2_shortened_tightened_meets_min",
    )

    assert "1" not in out["rejected"]
    assert "1" in out["units"]
    assert 1 in out["order"]
    unit = out["units"]["1"]

    assert unit["start"] == pytest.approx(start, abs=0.05)
    assert unit["end"] == pytest.approx(expected_short_end, abs=0.02)
    assert unit["end"] - unit["start"] == pytest.approx(expected_short_raw, abs=0.05)
    assert unit["wordless_cut_end"] == pytest.approx(expected_short_end, abs=0.02)
    assert unit["segments"][0]["end"] == pytest.approx(expected_short_end, abs=0.02)
    assert unit["keep_ranges"][-1][1] == pytest.approx(expected_short_end, abs=0.02)
    assert unit["tightening"]["keep_ranges"][-1][1] == pytest.approx(expected_short_end, abs=0.02)
    assert unit["tightening"]["cuts_n"] == 2
    assert len(unit["tightening"]["pauses"]) == 2
    assert all(p["kept"] is False for p in unit["tightening"]["pauses"])
    assert unit["tightening"]["removed_s"] == pytest.approx(expected_removed, abs=0.05)
    assert unit["duration"] == pytest.approx(expected_short_dur, abs=0.05)
    assert unit["duration"] >= min_length_s
    assert unit["tightening"]["duration"] == pytest.approx(expected_short_dur, abs=0.05)
    assert unit["length"]["duration"] == pytest.approx(unit["duration"], abs=0.02)
    assert unit["length"]["bucket"] == "15-25"

    final_plan = t.plan_from_keep_ranges(unit["keep_ranges"])
    kept_words = [
        w
        for w in words_c1
        if w["start"] >= unit["start"] - 0.05 and w["end"] <= unit["end"] + 0.05
    ]
    final_len, _ = t.longest_wordless(kept_words, final_plan)
    assert final_len <= t.MID_WORDLESS_MAX_S


# ---------------------------------------------------------------------------
# Controls (must pass both before and after implementation)
# ---------------------------------------------------------------------------


def test_sec2_expected3_control_laugh_event_leaves_unit_unchanged(tmp_path, monkeypatch):
    # A) Long unit (Expected #1 fixture) with a laugh covering 1044.0..1051.94 -> not shortened.
    words_a, curve_a, clips_a = _expected_case1_fixture()
    laugh_a = [{"type": "laugh", "start": 1046.0, "end": 1048.5}]

    out_a, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words_a,
        clips_a,
        curve_a,
        events=laugh_a,
        autoclip_opts={
            "tighten": True,
            "min_length_s": 15.0,
            "max_length_s": 70.0,
            "length_bucket": "25-45",
        },
        run_tag="sec2_ctrl_laugh_long",
    )
    assert "0" not in out_a["rejected"]
    unit_a = out_a["units"]["0"]
    assert "wordless_cut_end" not in unit_a
    assert unit_a["start"] == pytest.approx(1014.9, abs=0.05)
    assert unit_a["end"] == pytest.approx(1067.0, abs=0.1)

    # B) 8 s gap unit (Expected #2 fixture) with a laugh covering 1022.9..1030.84 -> not rejected.
    words_b, curve_b, clips_b = _expected_case2_8s_gap_fixture()
    laugh_b = [{"type": "laugh", "start": 1025.0, "end": 1027.0}]

    out_b, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words_b,
        clips_b,
        curve_b,
        events=laugh_b,
        autoclip_opts={
            "tighten": True,
            "min_length_s": 15.0,
            "max_length_s": 70.0,
            "length_bucket": "25-45",
        },
        run_tag="sec2_ctrl_laugh_8s",
    )
    assert "0" not in out_b["rejected"]
    unit_b = out_b["units"]["0"]
    assert "wordless_cut_end" not in unit_b
    assert unit_b["start"] == pytest.approx(1014.9, abs=0.05)
    assert unit_b["end"] == pytest.approx(1054.9, abs=0.45)


@pytest.mark.parametrize("gap_s", [2.9, 3.0], ids=["2_9s", "exact_3_0s"])
def test_sec2_expected4_control_stretch_up_to_3s_unchanged(tmp_path, monkeypatch, gap_s):
    w1 = _fill_continuous_speech(1014.9, 1028.0)
    w2 = _fill_continuous_speech(round(1028.0 + gap_s, 4), 1044.65, use_hook_first=False)
    words = w1 + w2
    curve = _make_curve(1050.0, grid_sec=0.1, default_rms=AMP_MINUS_25)
    clips = [_score_clip(1014.9, 1045.0, score=0.90)]

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        autoclip_opts={
            "tighten": True,
            "min_length_s": 15.0,
            "max_length_s": 70.0,
            "length_bucket": "25-45",
        },
        run_tag=f"sec2_ctrl_{str(gap_s).replace('.', '_')}",
    )
    assert "0" not in out["rejected"]
    unit = out["units"]["0"]
    assert "wordless_cut_end" not in unit
    assert unit["start"] == pytest.approx(1014.9, abs=0.05)
    assert unit["end"] == pytest.approx(1045.0, abs=0.1)
    assert unit["tightening"]["cuts_n"] == 0
    assert unit["tightening"]["pauses"][0]["why"] == "not_silent"


def test_sec2_control_tightening_off_unchanged(tmp_path, monkeypatch):
    # Both Expected #1 (long) and Expected #2 (8 s gap) are unchanged with tighten=False.
    for tag, (words, curve, clips), exp_end in (
        ("off_long", _expected_case1_fixture(), 1067.0),
        ("off_8s", _expected_case2_8s_gap_fixture(), 1054.9),
    ):
        out, _ = _run_stage(
            tmp_path,
            monkeypatch,
            words,
            clips,
            curve,
            autoclip_opts={
                "tighten": False,
                "min_length_s": 15.0,
                "max_length_s": 70.0,
                "length_bucket": "25-45",
            },
            run_tag=f"sec2_ctrl_{tag}",
        )
        assert "0" not in out["rejected"]
        unit = out["units"]["0"]
        assert "tightening" not in unit
        assert "wordless_cut_end" not in unit
        assert unit["start"] == pytest.approx(1014.9, abs=0.05)
        assert unit["end"] == pytest.approx(exp_end, abs=0.45)


def test_sec2_control_storyline_unit_unchanged(tmp_path, monkeypatch):
    # Moment 0 has clean speech past 5 s (2.0..8.5) then a 7.94 s loud gap (8.5..16.44)
    # then clean speech (16.44..22.0); joined with clean Moment 1 as a storyline unit.
    m0_pre = _fill_continuous_speech(2.0, 8.5)
    m0_post = _fill_continuous_speech(16.44, 21.65, use_hook_first=False)
    m0_words = m0_pre + m0_post
    c0 = _score_clip(2.0, 22.0, score=0.92, summary="box seven setup")

    m1_words, c1 = _clean_moment(35.0, score=0.85, summary="mystery key reveal")
    last_s0 = sum(1 for w in m0_words if w["word"][-1:] in ".!?") - 1
    last_s1 = sum(1 for w in m1_words if w["word"][-1:] in ".!?") - 1

    edits = [{
        "relation": "setup_payoff",
        "reason": "Box seven setup connects directly to the mystery key reveal.",
        "segments": [
            {"moment": 0, "first_sentence": 0, "last_sentence": last_s0},
            {"moment": 1, "first_sentence": 0, "last_sentence": last_s1},
        ],
    }]
    words = m0_words + m1_words
    clips = [c0, c1]
    curve = _make_curve(c1["end"] + 5.0, grid_sec=0.1, default_rms=AMP_MINUS_25)

    out_off, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        curve,
        edits=copy.deepcopy(edits),
        autoclip_opts={"tighten": False, "min_length_s": 15.0, "max_length_s": 70.0, "max_clips": 3},
        run_tag="sec2_ctrl_story_off",
    )
    out_on, _ = _run_stage(
        tmp_path,
        monkeypatch,
        copy.deepcopy(words),
        copy.deepcopy(clips),
        curve,
        edits=copy.deepcopy(edits),
        autoclip_opts={"tighten": True, "min_length_s": 15.0, "max_length_s": 70.0, "max_clips": 3},
        run_tag="sec2_ctrl_story_on",
    )

    story_off = _storyline_units(out_off)
    story_on = _storyline_units(out_on)
    assert len(story_off) == 1
    assert len(story_on) == 1
    assert out_on["storyline_edits"][0]["kept"] is True
    assert "wordless_cut_end" not in story_on[0]
    assert "tightening" not in story_on[0]
    assert story_on[0]["segments"] == story_off[0]["segments"]
    assert story_on[0]["duration"] == pytest.approx(story_off[0]["duration"], abs=0.01)
    assert story_on[0]["segments"][0]["end"] == pytest.approx(22.0, abs=0.2)
