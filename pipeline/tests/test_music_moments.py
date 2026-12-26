"""Spec tests for publikclip_pipeline.music.moments.music_moments.

Contract under test (written from the spec only, never from the implementation):

    music_moments(samples, sr, *, min_len=12.0, max_len=30.0, count=3)
        -> list[(start_s, end_s, score)]

* Up to `count` non-overlapping windows, sorted by score descending, score in [0, 1].
* Windows sit where the music is most intense and sustained, and prefer starting
  just before a sharp rise (a drop or chorus entry): the start is snapped to an
  onset within 0.5 s before the rise.
* Every window length is within [min_len, max_len] and inside [0, duration].
* Silence or near-silence (peak RMS below about -45 dBFS) returns [].
* Audio shorter than min_len returns at most one window covering the whole audio
  if it is not silent.
* Deterministic. Mono float input; 2-D input (channels) is averaged.

The audio is synthetic but music-like: soft sine chords with light noise as the
quiet bed, and loud sections made of a 120 BPM kick drum (decaying low-frequency
bursts every 0.5 s), hi-hat noise ticks and louder harmonics.
"""

import numpy as np
import pytest

from publikclip_pipeline.music.moments import music_moments

SR = 22050
EPS = 1e-3  # seconds of slack for frame rounding at the edges

CHORD_HZ = (220.0, 277.18, 329.63)
HARMONIC_HZ = (220.0, 440.0, 880.0, 1320.0)


# ---------------------------------------------------------------------------
# synthetic music
# ---------------------------------------------------------------------------


def _quiet_bed(total_s: float, rng: np.random.Generator) -> np.ndarray:
    """Soft sine chord plus light noise, about -40 dBFS RMS (audible, not silent)."""
    n = int(total_s * SR)
    t = np.arange(n) / SR
    bed = sum(0.008 * np.sin(2 * np.pi * f * t) for f in CHORD_HZ)
    return bed + 0.001 * rng.standard_normal(n)


def _loud_layer(length_s: float, intensity: float, rng: np.random.Generator) -> np.ndarray:
    """Kick every 0.5 s (first kick at sample 0, so the rise is sharp), hi-hat
    ticks on the off-beats, and a harmonic pad. `intensity` is in (0, 1]."""
    n = int(length_s * SR)
    out = np.zeros(n)
    t_kick = np.arange(int(0.3 * SR)) / SR
    # Kick: 60 Hz falling toward 45 Hz, exponential decay.
    freq = 45.0 + 15.0 * np.exp(-t_kick / 0.03)
    phase = 2 * np.pi * np.cumsum(freq) / SR
    kick = 0.5 * np.sin(phase) * np.exp(-t_kick / 0.08)
    t_hat = np.arange(int(0.08 * SR)) / SR
    step = int(0.5 * SR)
    k = 0
    while k * step < n:
        s = k * step
        e = min(n, s + kick.size)
        out[s:e] += kick[: e - s]
        h = s + step // 2
        if h < n:
            e = min(n, h + t_hat.size)
            hat = 0.1 * rng.standard_normal(t_hat.size) * np.exp(-t_hat / 0.02)
            out[h:e] += hat[: e - h]
        k += 1
    t = np.arange(n) / SR
    out += sum(0.08 * np.sin(2 * np.pi * f * t) for f in HARMONIC_HZ)
    return intensity * out


def make_track(total_s: float, sections, seed: int = 0) -> np.ndarray:
    """sections: iterable of (start_s, end_s, intensity). Returns mono float64."""
    rng = np.random.default_rng(seed)
    track = _quiet_bed(total_s, rng)
    for start, end, intensity in sections:
        s = int(round(start * SR))
        layer = _loud_layer(end - start, intensity, rng)
        e = min(track.size, s + layer.size)
        track[s:e] += layer[: e - s]
    assert np.max(np.abs(track)) <= 1.0
    return track


def peak_frame_rms_db(x: np.ndarray, frame_s: float = 0.05) -> float:
    n = int(frame_s * SR)
    usable = (x.size // n) * n
    frames = x[:usable].reshape(-1, n)
    rms = np.sqrt(np.mean(frames**2, axis=1))
    return 20 * np.log10(max(rms.max(), 1e-12))


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def overlap(a, b) -> float:
    """Seconds shared by windows a and b (first two tuple fields)."""
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0]))


def inside_fraction(win, lo: float, hi: float) -> float:
    """Fraction of window win that lies within [lo, hi]."""
    length = win[1] - win[0]
    return overlap(win, (lo, hi)) / length


def check_basic_invariants(wins, duration_s, *, min_len, max_len, count):
    assert isinstance(wins, list)
    assert len(wins) <= count
    for w in wins:
        assert len(w) == 3
        start, end, score = (float(v) for v in w)
        assert np.isfinite([start, end, score]).all()
        assert start >= -EPS
        assert end <= duration_s + EPS
        assert end > start
        assert min_len - EPS <= end - start <= max_len + EPS
        assert 0.0 <= score <= 1.0
    scores = [float(w[2]) for w in wins]
    assert scores == sorted(scores, reverse=True)
    for i in range(len(wins)):
        for j in range(i + 1, len(wins)):
            assert overlap(wins[i], wins[j]) <= EPS, (wins[i], wins[j])


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

TOTAL = 90.0
DROP = 40.0


@pytest.fixture(scope="module")
def drop_to_end():
    """90 s clip: quiet bed, then a drop at 40.0 s that stays loud to the end."""
    return make_track(TOTAL, [(DROP, TOTAL, 1.0)], seed=1)


@pytest.fixture(scope="module")
def drop_then_break():
    """90 s clip: quiet bed, loud 40 s to 70 s, then back to the quiet bed."""
    return make_track(TOTAL, [(40.0, 70.0, 1.0)], seed=2)


@pytest.fixture(scope="module")
def two_sections():
    """90 s clip: medium section 10 s to 30 s, LOUDER section 50 s to 70 s."""
    return make_track(TOTAL, [(10.0, 30.0, 0.3), (50.0, 70.0, 1.0)], seed=3)


# ---------------------------------------------------------------------------
# where the top window lands
# ---------------------------------------------------------------------------


def test_top_window_sits_in_loud_section_and_starts_at_the_drop(drop_to_end):
    wins = music_moments(drop_to_end, SR)
    assert wins, "loud music must produce at least one moment"
    start, end, _ = wins[0]
    assert inside_fraction(wins[0], DROP, TOTAL) >= 0.75
    # Starts just before the rise (up to 1.5 s early) or just after it (0.5 s).
    assert DROP - 1.5 <= start <= DROP + 0.5, wins[0]
    assert end <= TOTAL + EPS


@pytest.mark.parametrize("drop", [25.0, 55.3])
def test_start_follows_the_drop_wherever_it_is(drop):
    track = make_track(TOTAL, [(drop, TOTAL, 1.0)], seed=11)
    wins = music_moments(track, SR)
    assert wins
    assert inside_fraction(wins[0], drop, TOTAL) >= 0.75
    assert drop - 1.5 <= wins[0][0] <= drop + 0.5, wins[0]


def test_loud_block_with_break_is_covered_by_top_window(drop_then_break):
    wins = music_moments(drop_then_break, SR)
    assert wins
    top = wins[0]
    # Loud block is exactly 30 s = max_len, so a good window nearly equals it.
    assert inside_fraction(top, 40.0, 70.0) >= 0.75
    assert 40.0 - 1.5 <= top[0] <= 40.0 + 0.5, top


def test_top_window_ignores_leading_silence_and_finds_music():
    track = make_track(80.0, [(30.0, 60.0, 1.0)], seed=4)
    track[: int(20 * SR)] = 0.0  # dead air first, no bed
    wins = music_moments(track, SR)
    assert wins
    assert inside_fraction(wins[0], 30.0, 60.0) >= 0.75


def test_quiet_but_audible_music_is_not_dropped():
    """A track mastered very low (loud section at -30 dBFS RMS) is still music,
    well above the -45 dBFS silence floor, and must still be located."""
    track = make_track(TOTAL, [(DROP, TOTAL, 1.0)], seed=1)
    gain = 10 ** ((-30.0 - peak_frame_rms_db(track)) / 20)
    wins = music_moments(track * gain, SR)
    assert wins
    assert inside_fraction(wins[0], DROP, TOTAL) >= 0.75
    assert DROP - 1.5 <= wins[0][0] <= DROP + 0.5, wins[0]


def test_float32_input_is_accepted(drop_to_end):
    wins = music_moments(drop_to_end.astype(np.float32), SR)
    assert wins
    assert DROP - 1.5 <= wins[0][0] <= DROP + 0.5, wins[0]


# ---------------------------------------------------------------------------
# ranking of two sections
# ---------------------------------------------------------------------------


def test_louder_section_ranks_first(two_sections):
    wins = music_moments(two_sections, SR, min_len=10.0, max_len=20.0, count=2)
    assert len(wins) == 2
    loud_in_top = overlap(wins[0], (50.0, 70.0))
    loud_in_second = overlap(wins[1], (50.0, 70.0))
    assert loud_in_top > loud_in_second
    assert inside_fraction(wins[0], 50.0, 70.0) >= 0.6
    assert float(wins[0][2]) > float(wins[1][2])


def test_two_sections_both_found_without_overlap(two_sections):
    wins = music_moments(two_sections, SR, min_len=10.0, max_len=20.0, count=2)
    assert len(wins) == 2
    assert overlap(wins[0], wins[1]) <= EPS
    medium = max(wins, key=lambda w: overlap(w, (10.0, 30.0)))
    loud = max(wins, key=lambda w: overlap(w, (50.0, 70.0)))
    assert medium is not loud
    assert inside_fraction(medium, 10.0, 30.0) >= 0.6
    assert inside_fraction(loud, 50.0, 70.0) >= 0.6
    check_basic_invariants(wins, TOTAL, min_len=10.0, max_len=20.0, count=2)


# ---------------------------------------------------------------------------
# bounds, counts, scores
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "min_len,max_len,count",
    [(12.0, 30.0, 3), (8.0, 15.0, 2), (15.0, 20.0, 4), (5.0, 10.0, 3), (20.0, 20.0, 2)],
)
def test_lengths_bounds_and_ordering_hold_for_settings(two_sections, min_len, max_len, count):
    wins = music_moments(two_sections, SR, min_len=min_len, max_len=max_len, count=count)
    assert wins
    check_basic_invariants(wins, TOTAL, min_len=min_len, max_len=max_len, count=count)


def test_default_settings_respect_defaults(drop_to_end):
    wins = music_moments(drop_to_end, SR)
    check_basic_invariants(wins, TOTAL, min_len=12.0, max_len=30.0, count=3)


def test_return_shape_is_list_of_numeric_triples(drop_to_end):
    wins = music_moments(drop_to_end, SR)
    assert isinstance(wins, list)
    for w in wins:
        assert len(w) == 3
        for v in w:
            assert isinstance(float(v), float)


@pytest.mark.parametrize("count", [1, 2, 3, 5])
def test_count_is_respected(two_sections, count):
    wins = music_moments(two_sections, SR, min_len=8.0, max_len=15.0, count=count)
    assert 1 <= len(wins) <= count
    check_basic_invariants(wins, TOTAL, min_len=8.0, max_len=15.0, count=count)


def test_count_one_returns_exactly_the_best_window(two_sections):
    one = music_moments(two_sections, SR, min_len=10.0, max_len=20.0, count=1)
    many = music_moments(two_sections, SR, min_len=10.0, max_len=20.0, count=3)
    assert len(one) == 1
    assert one[0][0] == pytest.approx(many[0][0], abs=0.25)
    assert one[0][1] == pytest.approx(many[0][1], abs=0.25)


def test_windows_never_exceed_clip_end_when_music_runs_to_the_end(drop_to_end):
    for max_len in (10.0, 30.0, 45.0):
        wins = music_moments(drop_to_end, SR, min_len=5.0, max_len=max_len, count=5)
        assert wins
        check_basic_invariants(wins, TOTAL, min_len=5.0, max_len=max_len, count=5)


def test_many_windows_do_not_overlap_in_steady_music():
    track = make_track(120.0, [(0.0, 120.0, 0.8)], seed=5)
    wins = music_moments(track, SR, min_len=12.0, max_len=15.0, count=6)
    assert wins
    check_basic_invariants(wins, 120.0, min_len=12.0, max_len=15.0, count=6)


# ---------------------------------------------------------------------------
# silence and short audio
# ---------------------------------------------------------------------------


def test_pure_silence_returns_empty():
    assert music_moments(np.zeros(int(60 * SR)), SR) == []


def test_near_silence_noise_at_minus_60_dbfs_returns_empty():
    rng = np.random.default_rng(6)
    noise = 10 ** (-60 / 20) * rng.standard_normal(int(60 * SR))
    assert peak_frame_rms_db(noise) < -50
    assert music_moments(noise, SR) == []


def test_very_quiet_tone_at_minus_60_dbfs_returns_empty():
    t = np.arange(int(45 * SR)) / SR
    tone = 10 ** (-60 / 20) * np.sin(2 * np.pi * 330.0 * t)
    assert music_moments(tone, SR) == []


def test_silent_short_audio_returns_empty():
    assert music_moments(np.zeros(int(5 * SR)), SR) == []


def test_short_loud_audio_returns_one_window_covering_it():
    track = make_track(8.0, [(0.0, 8.0, 1.0)], seed=7)
    wins = music_moments(track, SR, min_len=12.0)
    assert len(wins) == 1
    start, end, score = wins[0]
    assert start == pytest.approx(0.0, abs=0.5)
    assert end == pytest.approx(8.0, abs=0.5)
    assert 0.0 <= float(score) <= 1.0
    assert end <= 8.0 + EPS


def test_short_audio_with_late_music_still_covers_whole_audio():
    track = make_track(9.0, [(3.0, 9.0, 1.0)], seed=8)
    wins = music_moments(track, SR, min_len=12.0)
    assert len(wins) == 1
    assert wins[0][0] == pytest.approx(0.0, abs=0.5)
    assert wins[0][1] == pytest.approx(9.0, abs=0.5)


def test_short_audio_count_many_still_one_window():
    track = make_track(10.0, [(0.0, 10.0, 1.0)], seed=9)
    wins = music_moments(track, SR, min_len=12.0, max_len=30.0, count=5)
    assert len(wins) == 1


# ---------------------------------------------------------------------------
# stereo, determinism, degenerate music
# ---------------------------------------------------------------------------


def _stereo_pair(mono: np.ndarray, seed: int = 10):
    """Two channels whose average is exactly the mono signal."""
    side = 0.05 * np.random.default_rng(seed).standard_normal(mono.size)
    left, right = mono + side, mono - side
    return left, right


def _assert_same_windows(a, b):
    assert len(a) == len(b)
    for wa, wb in zip(a, b):
        assert wa[0] == pytest.approx(wb[0], abs=0.05)
        assert wa[1] == pytest.approx(wb[1], abs=0.05)
        assert float(wa[2]) == pytest.approx(float(wb[2]), abs=1e-3)


def test_stereo_channels_first_matches_mono_average(drop_to_end):
    left, right = _stereo_pair(drop_to_end)
    stereo = np.stack([left, right])  # (2, N)
    assert stereo.shape[0] == 2
    mono = (left + right) / 2.0
    _assert_same_windows(music_moments(stereo, SR), music_moments(mono, SR))


def test_stereo_samples_first_matches_mono_average(drop_to_end):
    left, right = _stereo_pair(drop_to_end)
    stereo = np.stack([left, right], axis=1)  # (N, 2)
    assert stereo.shape[1] == 2
    mono = (left + right) / 2.0
    _assert_same_windows(music_moments(stereo, SR), music_moments(mono, SR))


def test_stereo_with_opposite_phase_channels_averages_to_silence():
    """L = -R cancels to silence when averaged, so there are no moments."""
    track = make_track(30.0, [(5.0, 30.0, 1.0)], seed=12)
    stereo = np.stack([track, -track])
    assert music_moments(stereo, SR) == []


def test_deterministic_for_identical_input(drop_to_end):
    first = music_moments(drop_to_end, SR)
    second = music_moments(drop_to_end.copy(), SR)
    assert first == second


def test_deterministic_with_noisy_two_section_input(two_sections):
    a = music_moments(two_sections, SR, min_len=10.0, max_len=20.0, count=3)
    b = music_moments(two_sections, SR, min_len=10.0, max_len=20.0, count=3)
    assert a == b


def test_input_array_is_not_modified(drop_to_end):
    before = drop_to_end.copy()
    music_moments(drop_to_end, SR)
    assert np.array_equal(before, drop_to_end)


def test_constant_loud_tone_without_a_rise_returns_bounded_windows():
    t = np.arange(int(60 * SR)) / SR
    tone = 0.5 * np.sin(2 * np.pi * 440.0 * t)
    wins = music_moments(tone, SR)
    assert wins, "a loud steady tone is not silence"
    check_basic_invariants(wins, 60.0, min_len=12.0, max_len=30.0, count=3)


def test_constant_loud_noise_without_a_rise_returns_bounded_windows():
    rng = np.random.default_rng(13)
    noise = 0.3 * rng.standard_normal(int(45 * SR))
    wins = music_moments(noise, SR, min_len=10.0, max_len=20.0, count=2)
    assert wins
    check_basic_invariants(wins, 45.0, min_len=10.0, max_len=20.0, count=2)


def test_different_sample_rate_gives_windows_in_seconds():
    """Window times are seconds, not samples, at any sample rate."""
    sr = 16000
    rng = np.random.default_rng(14)
    n = int(60 * sr)
    t = np.arange(n) / sr
    track = 0.008 * np.sin(2 * np.pi * 220 * t) + 0.001 * rng.standard_normal(n)
    s = int(30 * sr)
    tl = np.arange(n - s) / sr
    burst = 0.5 * np.sin(2 * np.pi * 55 * tl) * np.exp(-(tl % 0.5) / 0.08)
    burst += 0.25 * np.sin(2 * np.pi * 440 * tl)
    track[s:] += burst
    wins = music_moments(track, sr)
    assert wins
    assert inside_fraction(wins[0], 30.0, 60.0) >= 0.75
    check_basic_invariants(wins, 60.0, min_len=12.0, max_len=30.0, count=3)
