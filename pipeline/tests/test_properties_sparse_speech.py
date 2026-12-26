"""Property and exhaustive checks for the sparse-speech rules (SP1 to SP3, SP7).

Rule catalogue, written as mathematics (w = word count, d = duration in
seconds, r(w, d) = 60 w / d the rate in words per minute, M = 10 the word
floor, S = 20 the sparse line, N(w, d) = no_dialogue_reason(w, d)):

SP1 (decision half)  N(w, d) is not None  <=>  w < M  or  (d > 0 and d finite and r(w, d) < S).
SP2a  for fixed d > 0:  N(w, d) not None and w' <= w  =>  N(w', d) not None.
SP2b  for fixed w:      N(w, d) not None and d' >= d (both finite)  =>  N(w, d') not None.
SP3   w = 9 -> "no_speech" for every d;  w >= M, 3 w = d (rate exactly S) -> None;
      w >= M, d > 3 w -> "sparse_speech";  w >= M, 0 < d < 3 w -> None.
SP7   w >= M and r(w, d) >= S -> None (normal speech never changes).

Derandomized; the integer grid checks are exhaustive, not sampled.
"""

from __future__ import annotations

import math

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from publikclip_pipeline.music import mode

PROFILE = settings(
    derandomize=True,
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

WORDS = st.integers(min_value=0, max_value=2000)
FINITE_DURATION = st.floats(min_value=-1e4, max_value=1e6, allow_nan=False, allow_infinity=False)
POSITIVE_DURATION = st.floats(min_value=1e-3, max_value=1e6, allow_nan=False, allow_infinity=False)
ANY_DURATION = st.one_of(
    FINITE_DURATION, st.sampled_from([float("inf"), float("-inf"), float("nan"), 0.0, -0.0])
)


def _oracle(words: int, duration: float):
    """The contract restated on exact rationals (integer-valued durations only
    reach this through the grid tests; the property tests compare structure)."""
    if words < 10:
        return "no_speech"
    if duration > 0 and math.isfinite(duration) and 60.0 * words / duration < 20.0:
        return "sparse_speech"
    return None


@PROFILE
@given(words=WORDS, duration=ANY_DURATION)
def test_SP1_decision_matches_the_contract(words, duration):
    got = mode.no_dialogue_reason(words, duration)
    assert got in (None, "no_speech", "sparse_speech")
    if words < mode.MIN_SPEECH_WORDS:
        assert got == "no_speech"
    elif not (duration > 0 and math.isfinite(duration)):
        assert got is None
    else:
        # sparse_speech exactly when the published rate is under the line
        sparse = mode.speech_rate(words, duration) < mode.SPARSE_WORDS_PER_MINUTE
        assert got == ("sparse_speech" if sparse else None)


@PROFILE
@given(words=WORDS, duration=ANY_DURATION)
def test_SP1_degenerate_duration_never_gives_sparse_speech(words, duration):
    if not (duration > 0 and math.isfinite(duration)):
        assert mode.no_dialogue_reason(words, duration) != "sparse_speech"


@PROFILE
@given(duration=POSITIVE_DURATION, high=WORDS, low=WORDS)
def test_SP2_monotone_in_words(duration, high, low):
    low, high = min(low, high), max(low, high)
    if mode.no_dialogue_reason(high, duration) is not None:
        assert mode.no_dialogue_reason(low, duration) is not None


@PROFILE
@given(words=WORDS, short=FINITE_DURATION, long=FINITE_DURATION)
def test_SP2_monotone_in_duration(words, short, long):
    short, long = min(short, long), max(short, long)
    if mode.no_dialogue_reason(words, short) is not None:
        assert mode.no_dialogue_reason(words, long) is not None


@PROFILE
@given(words=WORDS, duration=POSITIVE_DURATION)
def test_SP2_speech_rate_is_monotone_the_same_way(words, duration):
    assert mode.speech_rate(words + 1, duration) >= mode.speech_rate(words, duration)
    assert mode.speech_rate(words, duration * 2) <= mode.speech_rate(words, duration)


@PROFILE
@given(words=st.integers(min_value=10, max_value=2000), duration=POSITIVE_DURATION)
def test_SP7_normal_rate_speech_is_never_diverted(words, duration):
    # keep clear of the line itself so float rounding of the rate cannot matter
    if 60.0 * words / duration >= 20.0 * (1 + 1e-9):
        assert mode.no_dialogue_reason(words, duration) is None


# ------------------------------------------------------------- exhaustive grids


def test_SP3_every_word_count_under_the_floor_is_no_speech_on_a_duration_grid():
    durations = [0.0, -1.0, 0.25, 1.0, 7.0, 30.0, 59.999, 240.0, 3600.0, 1e9, float("inf"), float("nan")]
    for words in range(0, mode.MIN_SPEECH_WORDS):
        for d in durations:
            assert mode.no_dialogue_reason(words, d) == "no_speech", (words, d)


def test_SP3_exhaustive_grid_w_0_to_60_d_0_to_400_whole_seconds():
    """3 w < d  <=>  rate < 20 exactly, for whole-second durations."""
    wrong = []
    for words in range(0, 61):
        for d in range(0, 401):
            if words < 10:
                want = "no_speech"
            elif d > 0 and 3 * words < d:
                want = "sparse_speech"
            else:
                want = None
            if mode.no_dialogue_reason(words, float(d)) != want:
                wrong.append((words, d, want))
    assert not wrong, wrong[:10]


def test_SP3_the_tie_rate_exactly_20_is_never_sparse_for_every_count():
    """d = 3 w gives a rate of exactly 20 words per minute; ties are speech."""
    wrong = [w for w in range(10, 2001) if mode.no_dialogue_reason(w, 3.0 * w) is not None]
    assert not wrong, wrong[:10]


def test_SP3_one_second_either_side_of_the_line_for_every_count():
    for w in range(10, 2001):
        assert mode.no_dialogue_reason(w, 3.0 * w + 1.0) == "sparse_speech", w
        assert mode.no_dialogue_reason(w, 3.0 * w - 1.0) is None, w


def test_SP2_exhaustive_monotone_in_both_arguments_on_the_grid():
    for d in range(1, 301):
        previous = False  # was the smaller word count flagged?
        flagged = [mode.no_dialogue_reason(w, float(d)) is not None for w in range(0, 80)]
        # flagged must be a prefix: True... then False...
        assert flagged == sorted(flagged, reverse=True), d
    for w in range(0, 80):
        flagged = [mode.no_dialogue_reason(w, float(d)) is not None for d in range(1, 301)]
        # flagged must be a suffix: False... then True... (or all True under the floor)
        assert flagged == sorted(flagged), w


def test_SP3_speech_rate_matches_sixty_w_over_d_on_the_grid():
    for words in range(0, 61):
        for d in range(1, 301):
            want = 60.0 * words / d
            assert mode.speech_rate(words, float(d)) == pytest.approx(want, rel=1e-12, abs=1e-12), (words, d)
