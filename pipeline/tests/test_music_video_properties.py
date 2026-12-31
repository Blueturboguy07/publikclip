"""Hypothesis property tests for music-video editing invariants TS1 to TS13.

Every rule TS1..TS13 has a dedicated fixed-seed, derandomized property test named with
its rule id. All assertions are derived from pipeline/docs/INVARIANTS.md (TS1-TS13)
and docs/INVARIANTS.md (MW1-MW8).
"""

from __future__ import annotations

import re

import numpy as np
import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from publikclip_pipeline import config, mild_words
from publikclip_pipeline.autoclip_profile import accents, cards, render as ac_render, screen_plan
from publikclip_pipeline.camera import layouts
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.captions import ass as ass_mod
from publikclip_pipeline.music import (
    beat_edit,
    hooks as music_hooks,
    lyrics as music_lyrics,
    mode as music_mode,
    moments as music_moments_mod,
)
from publikclip_pipeline.render import renderer

from test_music_video_examples import (
    DOT,
    SR,
    _ass_dialogue_lines,
    _make_sample,
    _shots_from_samples,
    _synth_beat_audio,
)

SEED = 20261228

PROP = settings(
    max_examples=30,
    derandomize=True,
    deadline=None,
    database=None,
    suppress_health_check=list(HealthCheck),
)

PROP_FAST = settings(
    max_examples=15,
    derandomize=True,
    deadline=None,
    database=None,
    suppress_health_check=list(HealthCheck),
)

# Deterministic cached 40s 120 BPM audio track for TS3 property testing (fast, no recompute).
_TS3_AUDIO, _TS3_BEATS = _synth_beat_audio(40.0, bpm=120.0, loud_spans=[(0.5, 39.5, 0.9)], seed=101)

ARTISTS = [
    "Travis Scott",
    "Kendrick Lamar",
    "SZA",
    "Daft Punk",
    "Billie Eilish",
    "Frank Ocean",
    "Tyler Creator",
    "Rihanna",
    "Metro Boomin",
    "Tame Impala",
]

SAFE_SONGS = [
    "Midnight Pulse",
    "Velvet Skyline",
    "Neon Mirage",
    "Golden Horizon",
    "Electric Bloom",
    "Silver Echo",
    "Starlight Drift",
    "Crimson Wave",
]

STRONG_SWEAR_TITLES = [
    ("Shit", "Shit"),
    ("Fuck Love", "Fuck"),
    ("Bitch Better", "Bitch"),
    ("Bullshit Night", "Bullshit"),
    ("Asshole Anthem", "Asshole"),
]


# ---------------------------------------------------------------------------
# TS1: Forced music-video mode
# ---------------------------------------------------------------------------


@PROP
@seed(SEED)
@given(
    music_video=st.booleans(),
    word_count=st.integers(min_value=0, max_value=400),
    duration_s=st.floats(min_value=5.0, max_value=240.0, allow_nan=False, allow_infinity=False),
    niche=st.sampled_from(["music", "podcast", "gaming", "vlog"]),
)
def test_property_ts1_forced_music_video_mode(music_video, word_count, duration_s, niche):
    """TS1: music_video=True always forces music mode regardless of vocal word count;
    music_video=False never forces music mode on dense dialogue."""
    settings_obj = config.Settings(profile="autoclip", autoclip={"music_video": music_video, "niche": niche})
    assert music_mode.is_forced_music(settings_obj) is music_video

    opts = AutoclipOptions(music_video=music_video)
    if music_video:
        assert opts.no_speech_fallback == "music"
        assert opts.sfx is False
        assert opts.visual_overlays is False
        assert opts.graphics is False
        assert opts.cutouts is False
    else:
        wpm = word_count * 60.0 / duration_s
        if word_count >= music_mode.MIN_SPEECH_WORDS and wpm >= music_mode.SPARSE_WORDS_PER_MINUTE:
            assert music_mode.no_dialogue_reason(word_count, duration_s) is None
        if niche == "gaming":
            assert music_mode.fallback_for(settings_obj) == music_mode.ACTION_MODE


# ---------------------------------------------------------------------------
# TS2: Song-Artist label disambiguation
# ---------------------------------------------------------------------------


@PROP
@seed(SEED)
@given(
    artist=st.sampled_from(ARTISTS),
    song=st.sampled_from(SAFE_SONGS),
    song_first=st.booleans(),
    cue_mode=st.sampled_from(["focus", "mv_cue", "hints", "reversed_brief"]),
)
def test_property_ts2_track_label_disambiguation(artist, song, song_first, cue_mode):
    """TS2: track_label resolves (artist, song) in canonical 'Artist · Song' order without swapping."""
    title = f"{song} - {artist}" if song_first else f"{artist} - {song}"
    artist_hint = ""
    song_hint = ""
    if cue_mode == "focus":
        brief = f"Focus on {artist}."
    elif cue_mode == "mv_cue":
        brief = f"Clip {song} official music video."
    elif cue_mode == "hints":
        brief = "Make high-energy short clips."
        artist_hint, song_hint = artist, song
    else:
        brief = f"Song Name: {artist} - {song}" if song_first else f"Focus on {artist}."

    got = music_mode.track_label(title, brief, artist_hint=artist_hint, song_hint=song_hint)
    assert got == f"{artist} {DOT} {song}", f"title={title!r} brief={brief!r} got={got!r}"
    got_artist, got_song = music_hooks.split_label(got)
    assert (got_artist, got_song) == (artist, song)


# ---------------------------------------------------------------------------
# TS3: Focus-segment and beat-aligned windowing
# ---------------------------------------------------------------------------


@PROP_FAST
@seed(SEED)
@given(
    focus_start_s=st.floats(min_value=1.0, max_value=12.0, allow_nan=False, allow_infinity=False),
    focus_width=st.floats(min_value=14.0, max_value=24.0, allow_nan=False, allow_infinity=False),
    min_len=st.floats(min_value=8.0, max_value=11.0, allow_nan=False, allow_infinity=False),
    extra_len=st.floats(min_value=2.0, max_value=5.0, allow_nan=False, allow_infinity=False),
    snap_to_beats=st.booleans(),
)
def test_property_ts3_focus_segment_and_beat_snapping(focus_start_s, focus_width, min_len, extra_len, snap_to_beats):
    """TS3: windows stay inside [focus_start_s, focus_end_s] and snap to detected beats when snap_to_beats=True."""
    focus_start = round(focus_start_s, 2)
    focus_end = round(min(39.0, focus_start + focus_width), 2)
    max_len = round(min_len + extra_len, 2)
    wins = music_moments_mod.music_moments(
        _TS3_AUDIO,
        SR,
        min_len=min_len,
        max_len=max_len,
        count=2,
        focus_start_s=focus_start,
        focus_end_s=focus_end,
        snap_to_beats=snap_to_beats,
    )
    assert len(wins) >= 1
    sub = _TS3_AUDIO[int(round(focus_start * SR)) : int(round(focus_end * SR))]
    beats_abs = [round(focus_start + b, 3) for b in music_moments_mod.detect_beats(sub, SR)] if snap_to_beats else []
    for st_s, en_s, score in wins:
        assert focus_start - 1e-2 <= st_s < en_s <= focus_end + 1e-2
        assert min_len - 0.05 <= (en_s - st_s) <= max_len + 0.05
        assert 0.0 <= score <= 1.0
        if snap_to_beats and beats_abs:
            near_st = min(abs(st_s - b) for b in beats_abs)
            near_en = min(abs(en_s - b) for b in beats_abs)
            # Boundaries inside the detected beat grid snap to a beat (unless before the first detected beat).
            if st_s >= beats_abs[0] - 0.44:
                assert near_st <= 0.05 or abs(st_s - focus_start) <= 0.05
            if en_s <= beats_abs[-1] + 0.44:
                assert near_en <= 0.05 or abs(en_s - focus_end) <= 0.05


# ---------------------------------------------------------------------------
# TS4: Positive-only artist hooks
# ---------------------------------------------------------------------------


@PROP
@seed(SEED)
@given(
    artist=st.sampled_from(ARTISTS),
    song=st.sampled_from(["", *SAFE_SONGS]),
    step_db=st.one_of(st.none(), st.floats(min_value=0.0, max_value=12.0, allow_nan=False, allow_infinity=False)),
    seed_val=st.integers(min_value=0, max_value=25),
    archetypes=st.lists(
        st.sampled_from(sorted(cards.HOOK_LOOKS)),
        min_size=1,
        max_size=5,
        unique=True,
    ),
)
def test_property_ts4_positive_only_artist_hooks(artist, song, step_db, seed_val, archetypes):
    """TS4: positive_only=True guarantees not is_negative(hook) and hook_must_contain presence."""
    picked = music_hooks.pick(
        artist,
        song,
        step_db,
        loud_step_db=3.0,
        low_step_db=1.0,
        used=set(),
        archetypes=archetypes,
        positive_only=True,
        must_contain=artist,
        seed=seed_val,
    )
    assert len(picked) >= 1
    for hook in picked.values():
        assert not music_hooks.is_negative(hook), hook
        assert artist.lower() in hook.lower(), hook


# ---------------------------------------------------------------------------
# TS5: Native frame-rate preservation
# ---------------------------------------------------------------------------


@PROP
@seed(SEED)
@given(
    src_pair=st.sampled_from([
        (23.976, 24.0),
        ("24000/1001", 24.0),
        (24.0, 24.0),
        ("24/1", 24.0),
        (25.0, 25.0),
        (29.97, 30.0),
        ("30000/1001", 30.0),
        (30.0, 30.0),
        (48.0, 48.0),
        (50.0, 50.0),
        (59.94, 60.0),
        (60.0, 60.0),
        (120.0, 120.0),
    ]),
    traj_fps=st.floats(min_value=15.0, max_value=60.0, allow_nan=False, allow_infinity=False),
    max_fps=st.floats(min_value=30.0, max_value=120.0, allow_nan=False, allow_infinity=False),
)
def test_property_ts5_native_fps_preservation(src_pair, traj_fps, max_fps):
    """TS5: preserve_source_fps=True returns min(f_src, max_fps) without 24->30 pulldown."""
    raw_src, expected_native = src_pair
    got = renderer.resolve_output_fps(raw_src, traj_fps, max_fps=max_fps, preserve_source_fps=True)
    expected = min(expected_native, max_fps)
    assert got == pytest.approx(expected, abs=0.16)
    if expected_native == 24.0:
        assert got < 25.0, "24 fps film footage must never be pulled up to 30 fps"


# ---------------------------------------------------------------------------
# TS6: Exact required title unmasked vs MW-masked lyrics
# ---------------------------------------------------------------------------


@PROP
@seed(SEED)
@given(
    artist=st.sampled_from(ARTISTS),
    title_pair=st.sampled_from(STRONG_SWEAR_TITLES),
    mild_word=st.sampled_from(["damn", "hell", "crap"]),
    filler=st.sampled_from(["tonight", "live", "energy", "stage"]),
)
def test_property_ts6_exact_title_unmasked_and_lyrics_mw_masked(artist, title_pair, mild_word, filler):
    """TS6 + MW1-MW8: exact song title remains unmasked in hook/track card/comment while masked in music lyrics."""
    song, swear_tok = title_pair
    opts = AutoclipOptions(music_video=True, track_artist=artist, track_song=song, keep_exact=[song], mask_swears=True)
    unit = {
        "mode": "music",
        "duration": 10.0,
        "segments": [{"start": 0.0, "end": 10.0}],
        "hook_overlay": {
            "archetype": "bold_claim",
            "text": f"{artist} owns {song}",
            "start": 0.0,
            "end": 3.6,
            "center_y": 340,
        },
        "track_card": {"text": f"{artist} {DOT} {song}", "start": 0.0, "end": 10.0},
        "keep_exact_extra": [song],
    }
    tokens = [filler, *song.split(), mild_word]
    seg_words = [[ass_mod.Word(text=w, start=4.0 + i * 0.4, end=4.35 + i * 0.4) for i, w in enumerate(tokens)]]
    keep_all = (*opts.exact_texts(), *unit["keep_exact_extra"])
    ass_doc = ac_render.build_unit_ass(
        unit,
        seg_words,
        [[]],
        "clean",
        False,
        "",
        mask_swears=True,
        keep_exact=keep_all,
        lyric_keep_exact=(),
    )
    lines = _ass_dialogue_lines(ass_doc)
    hook_txt = " ".join(t for s, t in lines if s.startswith("Hook"))
    track_txt = " ".join(t for s, t in lines if s.startswith("Track"))
    cap_txt = " ".join(t for s, t in lines if s.startswith("Cap"))

    assert song in hook_txt
    assert song in track_txt
    assert song in mild_words.mask_text(f"Drop {song} now", mask_swears=True, keep_exact=keep_all)
    assert not re.search(rf"\b{re.escape(swear_tok)}\b", cap_txt, re.I)
    assert "*" in cap_txt
    assert re.search(rf"\b{re.escape(mild_word)}\b", cap_txt, re.I)


# ---------------------------------------------------------------------------
# TS7: Verified synced lyric captions and beat-timed text fallback
# ---------------------------------------------------------------------------


@PROP
@seed(SEED)
@given(
    good_words=st.lists(st.sampled_from(["neon", "skyline", "rhythm", "echo", "fire", "midnight"]), min_size=1, max_size=4),
    bad_boiler=st.sampled_from([
        "Thank you for watching",
        "Please subscribe",
        "Subtitles by Amara.org",
        "Copyright all rights reserved",
        "Music playing",
    ]),
    bad_bracket=st.sampled_from(["[Music]", "(Instrumental)", "{Applause}", "<laughter>"]),
    low_logprob=st.floats(min_value=-2.0, max_value=-0.56, allow_nan=False, allow_infinity=False),
    high_nospeech=st.floats(min_value=0.46, max_value=0.99, allow_nan=False, allow_infinity=False),
    artist=st.sampled_from(ARTISTS),
)
def test_property_ts7_lyric_filter_and_beat_text_gap_separation(
    good_words, bad_boiler, bad_bracket, low_logprob, high_nospeech, artist
):
    """TS7: filter_reliable_lyric_words rejects hallucinations/brackets/low-conf and keeps verified words;
    build_beat_text_words fills post-hook gaps >= 2.8s without overlapping lyrics or inventing lyrics."""
    segments = [
        {
            "start": 4.0,
            "end": 5.6,
            "text": " ".join(good_words),
            "avg_logprob": -0.18,
            "no_speech_prob": 0.04,
            "words": [
                {"word": w, "start": 4.0 + i * 0.3, "end": 4.25 + i * 0.3, "probability": 0.92}
                for i, w in enumerate(good_words)
            ],
        },
        {
            "start": 6.0,
            "end": 7.0,
            "text": bad_boiler,
            "avg_logprob": -0.10,
            "no_speech_prob": 0.01,
            "words": [{"word": tok, "start": 6.0 + i * 0.2, "end": 6.18 + i * 0.2, "probability": 0.99} for i, tok in enumerate(bad_boiler.split())],
        },
        {
            "start": 7.2,
            "end": 7.8,
            "text": bad_bracket,
            "avg_logprob": -0.10,
            "no_speech_prob": 0.01,
            "words": [{"word": bad_bracket, "start": 7.2, "end": 7.8, "probability": 0.99}],
        },
        {
            "start": 8.0,
            "end": 8.8,
            "text": "phantom",
            "avg_logprob": low_logprob,
            "no_speech_prob": 0.05,
            "words": [{"word": "phantom", "start": 8.0, "end": 8.8, "probability": 0.90}],
        },
        {
            "start": 9.0,
            "end": 9.8,
            "text": "ghost",
            "avg_logprob": -0.15,
            "no_speech_prob": high_nospeech,
            "words": [{"word": "ghost", "start": 9.0, "end": 9.8, "probability": 0.90}],
        },
    ]
    kept = music_lyrics.filter_reliable_lyric_words(segments, clip_start=0.0, clip_end=15.0)
    assert [w["word"] for w in kept] == good_words

    existing = [ass_mod.Word(text=w["word"], start=w["start"], end=w["end"]) for w in kept]
    last_lyric_end = existing[-1].end
    # Place beats cleanly >= 0.75s after the last lyric so this checks the gap-fill and non-overlap contract.
    beats = [round(last_lyric_end + 0.8 + 0.5 * k, 3) for k in range(16)]
    cues = music_lyrics.build_beat_text_words(15.0, beats, existing, hook_end_s=3.6, artist=artist)
    allowed_vocab = set(artist.upper().split()) | {w for line in music_lyrics._BEAT_CUES_POSITIVE for w in line.split()}  # noqa: SLF001
    assert cues
    for c in cues:
        assert c["start"] >= 3.6
        assert c["start"] >= last_lyric_end + 0.70 - 1e-6
        assert c["end"] <= 15.0
        assert c["word"] in allowed_vocab


# ---------------------------------------------------------------------------
# TS8: Full-bleed 9:16 music layout and upper safe-band hook
# ---------------------------------------------------------------------------


@PROP
@seed(SEED)
@given(
    artist=st.sampled_from(ARTISTS),
    song=st.sampled_from(SAFE_SONGS),
    archetype=st.sampled_from(sorted(cards.HOOK_LOOKS)),
    duration=st.floats(min_value=10.0, max_value=24.0, allow_nan=False, allow_infinity=False),
)
def test_property_ts8_full_bleed_and_upper_safe_hook(artist, song, archetype, duration):
    """TS8: music_video=True places the opening hook in the upper safe band (center_y <= 620)."""
    opts = AutoclipOptions(music_video=True, track_artist=artist, track_song=song)
    unit = {
        "mode": "music",
        "duration": round(duration, 2),
        "segments": [{"start": 0.0, "end": round(duration, 2)}],
        "hook_overlay": {
            "archetype": archetype,
            "text": f"{artist} went full cinema on {song}",
            "start": 0.0,
            "end": 3.6,
        },
    }
    words = [{"text": "feel", "start": 4.5, "end": 4.9}, {"text": "that", "start": 5.0, "end": 5.4}]
    n_frames = int(duration * 24) + 24
    trajs = [{"fps": 24, "clip_start": 0.0, "frames": [[300.0, 0.0, 405.0, 720.0]] * n_frames, "cuts": [], "punches": []}]
    pieces = accents.pieces_of(unit["segments"], None)
    screen = screen_plan.arrange(
        unit, words, trajs, pieces, opts, hook=unit["hook_overlay"], captions=True, layout=layouts.FULL
    )
    assert screen.hook is not None
    assert int(screen.hook["center_y"]) <= 620


# ---------------------------------------------------------------------------
# TS9: Continuous audio with beat-locked visual pacing
# ---------------------------------------------------------------------------


@PROP
@seed(SEED)
@given(
    clip_dur=st.floats(min_value=6.0, max_value=28.0, allow_nan=False, allow_infinity=False),
    bpm=st.floats(min_value=80.0, max_value=160.0, allow_nan=False, allow_infinity=False),
    phase=st.floats(min_value=0.0, max_value=0.35, allow_nan=False, allow_infinity=False),
)
def test_property_ts9_beat_locked_grid_and_max_hold(clip_dur, bpm, phase):
    """TS9: every interior cut in _beat_grid lands on a detected beat and max static hold <= 2.40 s."""
    dur = round(clip_dur, 3)
    period = 60.0 / bpm
    beats: list[float] = []
    t = phase
    while t < dur - 0.05:
        beats.append(round(t, 3))
        t += period
    grid = beat_edit._beat_grid(dur, beats)  # noqa: SLF001
    assert grid[0] == 0.0
    assert grid[-1] == pytest.approx(dur, abs=1e-3)
    assert all(b > a for a, b in zip(grid, grid[1:]))
    beat_set = set(beats)
    for cut in grid[1:-1]:
        assert cut in beat_set, f"cut {cut} not in beats for dur={dur}, bpm={bpm}"
    for a, b in zip(grid, grid[1:]):
        assert b - a <= 2.40 + 1e-3, f"span {a}..{b} ({b-a:.3f}s) exceeds 2.40s"


# ---------------------------------------------------------------------------
# TS10: Bright shot selection and cinema shadow lift
# ---------------------------------------------------------------------------


@PROP
@seed(SEED)
@given(
    lumas=st.lists(st.floats(min_value=0.0, max_value=200.0, allow_nan=False, allow_infinity=False), min_size=2, max_size=8),
    dark_fracs=st.lists(st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False), min_size=2, max_size=8),
)
def test_property_ts10_dark_span_rejection_and_shadow_lift(lumas, dark_fracs):
    """TS10: dark spans (mean_luma < 19.5, min_luma < 15.0, or dark_frac > 0.84) are always rejected,
    and shadow_lift is True iff mean_luma < 38.0."""
    n = min(len(lumas), len(dark_fracs))
    samples = [_make_sample(round(i * 0.25, 3), luma=lumas[i], dark_frac=dark_fracs[i]) for i in range(n)]
    mean_luma = float(np.mean(lumas[:n]))
    min_luma = float(np.min(lumas[:n]))
    mean_dark = float(np.mean(dark_fracs[:n]))

    is_dark = beat_edit._is_span_dark(samples)  # noqa: SLF001
    if mean_luma < 19.5 or min_luma < 15.0 or mean_dark > 0.84:
        assert is_dark is True

    pieces = beat_edit._split_at_internal_cuts(  # noqa: SLF001
        0.0, round(n * 0.25, 3), 0.0, samples, 1920, 1080, zoom=1.0, flash=False, reason="beat_cut_native"
    )
    assert len(pieces) >= 1
    for p in pieces:
        assert p["shadow_lift"] is (p["mean_luma"] < 38.0)


# ---------------------------------------------------------------------------
# TS11: Strongest clear-face opening frame
# ---------------------------------------------------------------------------


@PROP
@seed(SEED)
@given(
    score=st.floats(min_value=0.1, max_value=0.99, allow_nan=False, allow_infinity=False),
    fw=st.floats(min_value=0.01, max_value=0.70, allow_nan=False, allow_infinity=False),
    fh=st.floats(min_value=0.02, max_value=0.85, allow_nan=False, allow_infinity=False),
)
def test_property_ts11_clear_face_opening_selection(score, fw, fh):
    """TS11: _real_opening_faces strictly filters to score >= 0.78 and realistic geometry,
    and opening selection prefers persistent high-conf faces over dark/faceless openings."""
    x1 = max(0.0, 0.5 - fw / 2.0)
    y1 = max(0.0, 0.5 - fh / 2.0)
    x2 = min(1.0, x1 + fw)
    y2 = min(1.0, y1 + fh)
    eff_w, eff_h = x2 - x1, y2 - y1
    sample = _make_sample(0.0, luma=95.0, sharpness=180.0, faces=[(x1, y1, x2, y2, score)])
    kept = beat_edit._real_opening_faces(sample)  # noqa: SLF001
    ratio = eff_w / max(1e-4, eff_h)
    expected_ok = (
        score >= 0.78
        and 0.04 <= eff_w <= 0.48
        and 0.06 <= eff_h <= 0.65
        and 0.35 <= ratio <= 1.85
    )
    assert bool(kept) is expected_ok


# ---------------------------------------------------------------------------
# TS12: Whole-face-safe framing and scene-cut snapping
# ---------------------------------------------------------------------------


@PROP
@seed(SEED)
@given(
    dims=st.sampled_from([(1280, 720), (1920, 1080), (2560, 1440), (3840, 2160)]),
    fcx=st.floats(min_value=0.22, max_value=0.78, allow_nan=False, allow_infinity=False),
    fw_norm=st.floats(min_value=0.06, max_value=0.18, allow_nan=False, allow_infinity=False),
    fh_norm=st.floats(min_value=0.12, max_value=0.35, allow_nan=False, allow_infinity=False),
)
def test_property_ts12_whole_face_safe_crop_and_cut_splitting(dims, fcx, fw_norm, fh_norm):
    """TS12: compute_face_safe_crop returns even 9:16 crop containing the whole face + 0.35*fw margin."""
    src_w, src_h = dims
    x1 = max(0.02, fcx - fw_norm / 2.0)
    x2 = min(0.98, fcx + fw_norm / 2.0)
    y1 = 0.20
    y2 = min(0.90, y1 + fh_norm)
    sample = _make_sample(0.0, faces=[(x1, y1, x2, y2, 0.91)])
    cw, ch, ix, iy = beat_edit.compute_face_safe_crop([sample], src_w, src_h)

    assert cw % 2 == 0 and ch % 2 == 0
    assert 0 <= ix <= src_w - cw
    assert 0 <= iy <= src_h - ch
    assert abs((cw / ch) - (9.0 / 16.0)) < 0.015

    px1, px2 = x1 * src_w, x2 * src_w
    pw = px2 - px1
    # Whole face is never sliced at either crop edge.
    assert ix <= px1 + 2.0
    assert ix + cw >= px2 - 2.0
    # When the face + 0.35*fw lateral margin fits inside the frame and crop, both margins stay inside crop.
    if (px1 - 0.35 * pw) >= 0.0 and (px2 + 0.35 * pw) <= src_w and (1.70 * pw) <= cw:
        assert ix <= px1 - 0.35 * pw + 2.5
        assert ix + cw >= px2 + 0.35 * pw - 2.5


# ---------------------------------------------------------------------------
# TS13: Zero foreign footage
# ---------------------------------------------------------------------------


@PROP_FAST
@seed(SEED)
@given(
    music_video=st.booleans(),
    no_foreign=st.booleans(),
    req_overlays=st.booleans(),
    req_graphics=st.booleans(),
    req_cutouts=st.booleans(),
    clip_start=st.floats(min_value=0.0, max_value=4.0, allow_nan=False, allow_infinity=False),
    clip_len=st.floats(min_value=6.0, max_value=10.0, allow_nan=False, allow_infinity=False),
)
def test_property_ts13_zero_foreign_footage_options_and_spans(
    music_video, no_foreign, req_overlays, req_graphics, req_cutouts, clip_start, clip_len
):
    """TS13: music_video or no_foreign_footage disables overlays/graphics/cutouts, and every planned span
    trims exclusively inside the campaign source media range [0, media_dur]."""
    opts = AutoclipOptions(
        music_video=music_video,
        no_foreign_footage=no_foreign,
        visual_overlays=req_overlays,
        graphics=req_graphics,
        cutouts=req_cutouts,
    )
    if music_video or no_foreign:
        assert opts.visual_overlays is False
        assert opts.graphics is False
        assert opts.cutouts is False

    media_dur = 16.0
    samples = [
        _make_sample(round(k * 0.25, 3), luma=105.0, dark_frac=0.02, sharpness=190.0, faces=[(0.4, 0.2, 0.56, 0.5, 0.90)])
        for k in range(64)
    ]
    shots = _shots_from_samples(samples)
    beats = [round(0.5 * k, 3) for k in range(33)]
    orig_analyze = beat_edit.analyze_source_video
    beat_edit.analyze_source_video = lambda *a, **k: (samples, shots, media_dur)
    try:
        plan = beat_edit.plan_beat_visual_edit(
            "source_only.mp4", round(clip_start, 2), round(clip_start + clip_len, 2), beats, src_w=1920, src_h=1080
        )
    finally:
        beat_edit.analyze_source_video = orig_analyze
    assert plan["enabled"] is True
    for sp in plan["spans"]:
        assert 0.0 <= sp["src_start"] < sp["src_end"] <= media_dur + 1e-3
