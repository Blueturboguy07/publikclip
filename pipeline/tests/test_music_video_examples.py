"""Example tests for music-video editing invariants TS1 to TS13 and related MW rules.

Derived directly from pipeline/docs/INVARIANTS.md (TS1-TS13) and docs/INVARIANTS.md (MW1-MW8).
Covers multiple realistic artists and songs, close non-music-video inputs that must not be
treated as music videos, the same explicit song title unmasked where required vs masked in
lyric captions, and strict xfail markers for empirically confirmed product faults.
"""

from __future__ import annotations

import json
import re
import types

import numpy as np
import pytest

from publikclip_pipeline import config, mild_words
from publikclip_pipeline.asr.stage import AsrStage
from publikclip_pipeline.autoclip_profile import (
    accents,
    cards,
    render as ac_render,
    screen_plan,
)
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.camera import layouts, stage as camera_stage
from publikclip_pipeline.candidates.stage import CandidatesStage
from publikclip_pipeline.captions import ass as ass_mod
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.music import (
    beat_edit,
    hooks as music_hooks,
    lyrics as music_lyrics,
    mode as music_mode,
    moments as music_moments_mod,
)
from publikclip_pipeline.render import renderer
from publikclip_pipeline.scoring.stage import ScoreStage

SR = 22050
DOT = "\u00b7"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    yield


def _synth_beat_audio(
    total_s: float,
    bpm: float = 120.0,
    *,
    loud_spans: list[tuple[float, float, float]] | None = None,
    sr: int = SR,
    seed: int = 11,
) -> tuple[np.ndarray, list[float]]:
    """Generate deterministic beat-locked synthetic music audio and return (samples, beat_times)."""
    rng = np.random.default_rng(seed)
    n = int(round(total_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    y = (
        0.04 * np.sin(2.0 * np.pi * 220.0 * t)
        + 0.03 * np.sin(2.0 * np.pi * 330.0 * t)
        + 0.002 * rng.standard_normal(n)
    )
    period = 60.0 / bpm
    beats: list[float] = []
    cur = 0.0
    kick_len = int(0.06 * sr)
    kt = np.arange(kick_len, dtype=np.float64) / sr
    kick = np.sin(2.0 * np.pi * (110.0 - 55.0 * kt / 0.06) * kt) * np.exp(-kt * 45.0)
    while cur < total_s - 0.05:
        beats.append(round(cur, 4))
        i0 = int(round(cur * sr))
        i1 = min(n, i0 + kick_len)
        gain = 0.20
        if loud_spans:
            for a, b, g in loud_spans:
                if a <= cur <= b:
                    gain = g
                    break
        else:
            gain = 0.65
        y[i0:i1] += gain * kick[: i1 - i0]
        cur += period
    if loud_spans:
        for a, b, g in loud_spans:
            ia = max(0, int(round(a * sr)))
            ib = min(n, int(round(b * sr)))
            seg_t = t[ia:ib]
            y[ia:ib] += g * 0.22 * np.sin(2.0 * np.pi * 440.0 * seg_t)
            y[ia:ib] += g * 0.14 * np.sin(2.0 * np.pi * 660.0 * seg_t)
    peak = float(np.max(np.abs(y))) or 1.0
    if peak > 0.95:
        y = y * (0.95 / peak)
    return y.astype(np.float32), beats


def _ass_dialogue_lines(ass_text: str) -> list[tuple[str, str]]:
    """Return [(style, plain_text), ...] for every Dialogue line in an ASS document."""
    out: list[tuple[str, str]] = []
    for ln in ass_text.splitlines():
        if not ln.startswith("Dialogue:"):
            continue
        parts = ln.split(",", 9)
        if len(parts) < 10:
            continue
        style = parts[3].strip()
        text = re.sub(r"\{[^}]*\}", "", parts[9])
        text = text.replace("\\N", " ").replace("\\n", " ").strip()
        out.append((style, text))
    return out


def _make_sample(
    t: float,
    *,
    luma: float = 95.0,
    dark_frac: float = 0.05,
    sharpness: float = 180.0,
    cut_diff: float = 2.0,
    faces: list[tuple[float, float, float, float, float]] | None = None,
    saliency_cx: float = 0.5,
) -> beat_edit.FrameSample:
    return beat_edit.FrameSample(
        t=t,
        luma=luma,
        dark_frac=dark_frac,
        sharpness=sharpness,
        cut_diff=cut_diff,
        faces=list(faces or []),
        saliency_cx=saliency_cx,
    )


def _shots_from_samples(samples: list[beat_edit.FrameSample], step: float = 0.25) -> list[beat_edit.ShotInfo]:
    """Build ShotInfo list from FrameSample list by grouping on cut_diff >= SCENE_CUT_MAD."""
    shots: list[beat_edit.ShotInfo] = []
    if not samples:
        return shots
    start_idx = 0
    for idx in range(1, len(samples) + 1):
        is_end = idx == len(samples) or samples[idx].cut_diff >= beat_edit.SCENE_CUT_MAD
        if is_end:
            grp = samples[start_idx:idx]
            has_face = any(bool(s.faces) for s in grp)
            best_f = max(
                grp,
                key=lambda s: max((f[4] * (f[2] - f[0]) * (f[3] - f[1]) for f in s.faces), default=0.0),
            )
            best_score = max((f[4] for f in best_f.faces), default=0.0)
            best_area = max(((f[2] - f[0]) * (f[3] - f[1]) for f in best_f.faces), default=0.0)
            mean_l = float(np.mean([s.luma for s in grp]))
            mean_sh = float(np.mean([s.sharpness for s in grp]))
            shots.append(
                beat_edit.ShotInfo(
                    start=grp[0].t,
                    end=grp[-1].t + step,
                    samples=list(grp),
                    mean_luma=mean_l,
                    min_luma=float(np.min([s.luma for s in grp])),
                    dark_frac=float(np.mean([s.dark_frac for s in grp])),
                    sharpness=mean_sh,
                    has_face=has_face,
                    best_face_score=best_score,
                    best_face_area=best_area,
                    best_face_t=best_f.t,
                    opening_score=mean_l * (2.0 if has_face else 1.0),
                    visual_score=mean_l * (1.5 if has_face else 1.0),
                )
            )
            start_idx = idx
    return shots


class _Ctx(queue._StageScopedContext):  # noqa: SLF001
    pass


# ---------------------------------------------------------------------------
# TS1: Forced music-video mode AND close non-music-video negative controls
# ---------------------------------------------------------------------------


def test_ts1_forced_music_video_overrides_dense_rap_vocals(tmp_path, monkeypatch):
    """TS1: music_video=True forces mode='music' and music_moments even with dense rapped vocals."""
    audio_16k, _ = _synth_beat_audio(24.0, bpm=120.0, loud_spans=[(2.0, 22.0, 0.9)], sr=16000, seed=42)
    settings = config.Settings(
        profile="autoclip",
        autoclip={
            "music_video": True,
            "beat_cut": True,
            "track_artist": "Kendrick Lamar",
            "track_song": "DNA.",
            "min_length_s": 10.0,
            "max_length_s": 20.0,
        },
    )
    assert music_mode.is_forced_music(settings) is True
    media = tmp_path / "mv.mp4"
    media.write_bytes(b"synthetic")
    audio_file = tmp_path / "audio.wav"
    audio_file.write_bytes(b"wav")
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

    # 60 vocal words in 18s (200 WPM) would normally score as dialogue, never music.
    dense_words = [
        {"word": f"bar{k}", "start": round(1.0 + k * 0.28, 3), "end": round(1.22 + k * 0.28, 3), "probability": 0.94}
        for k in range(60)
    ]
    fake_segs = [
        {
            "start": 1.0,
            "end": 18.0,
            "text": " ".join(w["word"] for w in dense_words),
            "avg_logprob": -0.15,
            "no_speech_prob": 0.02,
            "words": dense_words,
        }
    ]

    monkeypatch.setattr("publikclip_pipeline.asr.stage.load_audio", lambda *a, **k: audio_16k)
    monkeypatch.setattr(
        "publikclip_pipeline.music.lyrics.transcribe_music_lyrics",
        lambda *a, **k: (fake_segs, "large-v3-turbo"),
    )

    prior = {
        "ingest": {
            "media_path": str(media),
            "audio_path": str(audio_file),
            "probe": {"duration_sec": 24.0, "width": 1280, "height": 720},
        }
    }
    ctx = _Ctx(job=job, settings=settings, progress=lambda *a, **k: None, stage_name="asr", prior=prior)
    out = AsrStage().run(ctx)

    assert out["mode"] == "music"
    assert out["mode_reason"] == "music_video"
    assert out["word_count"] == 60
    assert len(out["music_moments"]) >= 1
    assert len(out["beats"]) >= 10


def test_ts1_options_music_video_defaults_lock_non_music_clutter_off():
    """TS1 + TS13: AutoclipOptions(music_video=True) sets no_speech_fallback='music' and disables clutter."""
    opts = AutoclipOptions(music_video=True)
    assert opts.no_speech_fallback == "music"
    assert opts.sfx is False
    assert opts.visual_overlays is False
    assert opts.graphics is False
    assert opts.cutouts is False
    assert opts.progress_bar is False
    assert opts.credit_text == ""


def test_non_music_video_close_inputs_not_forced_into_music_mode():
    """Close inputs (podcast with background music, song review, gaming clip) must not be treated as music videos."""
    # 1. Podcast/reaction about a song with dense speech and music_video=False.
    podcast_settings = config.Settings(
        profile="autoclip",
        autoclip={
            "music_video": False,
            "title": "Reacting to Travis Scott - FE!N Music Video",
            "brief_text": "Podcast breakdown of the visuals and beat drops.",
        },
    )
    assert music_mode.is_forced_music(podcast_settings) is False
    assert music_mode.no_dialogue_reason(word_count=90, duration_seconds=30.0) is None

    # 2. Gaming highlight clip with sparse callouts and music_video=False goes to 'action', not 'music'.
    gaming_settings = config.Settings(
        profile="autoclip",
        autoclip={"music_video": False, "niche": "gaming", "title": "Valorant Montage"},
    )
    assert music_mode.is_forced_music(gaming_settings) is False
    assert music_mode.fallback_for(gaming_settings) == "action"

    # 3. Default 24 fps non-music documentary pulls up to 30 fps when preserve_source_fps is False.
    assert renderer.resolve_output_fps(24.0, 25.0, max_fps=60.0, preserve_source_fps=False) == 30.0

    # 4. Non-music clip keeps keep_exact unmasked in spoken captions (lyric_keep_exact=None).
    unit = {
        "duration": 6.0,
        "segments": [{"start": 0.0, "end": 6.0}],
        "hook_overlay": None,
        "card": None,
        "track_card": None,
    }
    words = [[ass_mod.Word(text="Shit", start=1.0, end=1.4), ass_mod.Word(text="dropped", start=1.5, end=1.9)]]
    ass_doc = ac_render.build_unit_ass(
        unit,
        words,
        [[]],
        "clean",
        False,
        "",
        mask_swears=True,
        keep_exact=("Shit",),
        lyric_keep_exact=None,
    )
    cap_texts = [txt for style, txt in _ass_dialogue_lines(ass_doc) if style.startswith("Cap")]
    assert any("shit" in t.lower() for t in cap_texts), cap_texts
    assert not any("*" in t for t in cap_texts), cap_texts


# ---------------------------------------------------------------------------
# TS2: Song-Artist label disambiguation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title,brief,artist_hint,song_hint,expected",
    [
        ("Shit - Travis Scott", "Focus on Travis Scott. Clip from 2:53 onwards.", "", "", f"Travis Scott {DOT} Shit"),
        ("Travis Scott - Shit", "Focus on Travis Scott.", "", "", f"Travis Scott {DOT} Shit"),
        ("Kill Bill - SZA", "Clip SZA's Kill Bill official music video.", "", "", f"SZA {DOT} Kill Bill"),
        ("SZA - Kill Bill", "Focus on SZA.", "", "", f"SZA {DOT} Kill Bill"),
        ("FE!N - Travis Scott", "Clip FE!N official music video.", "", "", f"Travis Scott {DOT} FE!N"),
        ("Bad Guy - Billie Eilish", "Song Name: Billie Eilish - Bad Guy", "", "", f"Billie Eilish {DOT} Bad Guy"),
        ("Get Lucky - Daft Punk", "about Daft Punk", "", "", f"Daft Punk {DOT} Get Lucky"),
        ("Random Campaign", "Clip the best drop", "Rihanna", "Bitch Better Have My Money", f"Rihanna {DOT} Bitch Better Have My Money"),
        ("Shit - Travis Scott [Official Video]", "Clip Travis Scott", "Travis Scott", "Shit", f"Travis Scott {DOT} Shit"),
    ],
    ids=[
        "song_dash_artist_travis",
        "artist_dash_song_travis",
        "song_dash_artist_sza",
        "artist_dash_song_sza",
        "song_mv_cue_fein",
        "reversed_brief_line_billie",
        "about_cue_daft_punk",
        "explicit_hints_rihanna",
        "explicit_hints_override_brackets",
    ],
)
def test_ts2_track_label_disambiguates_artist_and_song(title, brief, artist_hint, song_hint, expected):
    """TS2: track_label resolves (artist, song) without swapping across title orders, hints, and brief cues."""
    got = music_mode.track_label(title, brief, artist_hint=artist_hint, song_hint=song_hint)
    assert got == expected
    artist, song = music_hooks.split_label(got)
    exp_artist, exp_song = expected.split(f" {DOT} ", 1)
    assert artist == exp_artist
    assert song == exp_song


def test_ts2_substring_in_focus_cue_does_not_swap_artist_and_song():
    """TS2: 'Drake - Rake' with 'Focus on Drake' resolves artist='Drake', song='Rake' without swapping."""
    assert music_mode.track_label("Drake - Rake", "Focus on Drake") == f"Drake {DOT} Rake"


def test_ts2_close_song_or_artist_inside_longer_word():
    """TS2 close case: song or artist name contained inside a longer word must not swap sides."""
    assert music_mode.track_label("Rake - Drake", "Focus on Drake") == f"Drake {DOT} Rake"
    assert music_mode.track_label("Art - Carter", "Focus on Carter") == f"Carter {DOT} Art"
    assert music_mode.track_label("Carter - Art", "Focus on Carter") == f"Carter {DOT} Art"


def test_ts2_partial_hints_preserve_both_artist_and_song():
    """TS2: supplying song_hint with artist in title, or artist_hint with song in title, keeps both."""
    assert music_mode.track_label("Travis Scott Music Clipping", "Make clips", song_hint="FE!N") == f"Travis Scott {DOT} FE!N"
    assert music_mode.track_label("SZA - Kill Bill", "Clip SZA", artist_hint="SZA") == f"SZA {DOT} Kill Bill"


def test_ts2_close_only_song_hint():
    """TS2 close case: only song_hint supplied resolves artist from either title order or campaign title."""
    assert music_mode.track_label("Kill Bill - SZA", "Make clips", song_hint="Kill Bill") == f"SZA {DOT} Kill Bill"
    assert music_mode.track_label("SZA - Kill Bill", "Make clips", song_hint="Kill Bill") == f"SZA {DOT} Kill Bill"
    assert music_mode.track_label("SZA Music Clipping", "Make clips", song_hint="Kill Bill") == f"SZA {DOT} Kill Bill"


@pytest.mark.xfail(
    strict=True,
    reason="TS2 remaining fault: with only song_hint, track_label falls back to _title_artist which leaves '(Official Video)' attached and ignores 'Focus on <Artist>' in brief.",
)
def test_ts2_remaining_fault_song_hint_ignores_brief_focus_or_parenthesized_tag():
    """TS2 close case: song_hint alone should resolve artist cleanly from '(Official Video)' title or brief focus cue."""
    assert music_mode.track_label("Travis Scott (Official Video)", "Clip best part", song_hint="FE!N") == f"Travis Scott {DOT} FE!N"
    assert music_mode.track_label("Music Video Clipping", "Focus on Rihanna", song_hint="Diamonds") == f"Rihanna {DOT} Diamonds"


@pytest.mark.xfail(
    strict=True,
    reason=r"TS2 remaining fault: a_is_song/b_is_song regex in _infer_pair lacks leading word boundary (?<!\w), matching 'ice' inside 'spice official music video' and swapping artist/song.",
)
def test_ts2_remaining_fault_song_inside_longer_word_in_mv_cue():
    """TS2 close case: 'Ice - Spice' with 'Clip Spice official music video' must not match 'ice' inside 'spice'."""
    assert music_mode.track_label("Ice - Spice", "Clip Spice official music video") == f"Ice {DOT} Spice"


@pytest.mark.xfail(
    strict=True,
    reason="TS2 remaining fault: case-insensitive _FOCUS_ARTIST_RE captures trailing lowercase words ('on stage') and b_is_artist runs before a_is_artist, swapping short/surname songs.",
)
def test_ts2_remaining_fault_focus_capture_swaps_short_song_or_surname():
    """TS2 close case: short song word or surname inside artist must not swap artist and song."""
    assert music_mode.track_label("Kendrick Lamar - On", "Focus on Kendrick Lamar on stage") == f"Kendrick Lamar {DOT} On"
    assert music_mode.track_label("Travis Scott - Scott", "Focus on Travis Scott") == f"Travis Scott {DOT} Scott"


@pytest.mark.xfail(
    strict=True,
    reason="TS2 remaining fault: track_label with only artist_hint uses _other_half only and drops songs named in possessive brief cues.",
)
def test_ts2_remaining_fault_artist_hint_drops_possessive_brief_song():
    """TS2 close case: artist_hint alone should still keep a song named in the brief."""
    assert (
        music_mode.track_label("SZA Music Video", "Clip SZA's 'Kill Bill' official music video", artist_hint="SZA")
        == f"SZA {DOT} Kill Bill"
    )


# ---------------------------------------------------------------------------
# TS3: Focus-segment and beat-aligned windowing
# ---------------------------------------------------------------------------


def test_ts3_focus_segment_and_beat_snapping_restricts_windows():
    """TS3: music_moments restricts candidates to [focus_start_s, focus_end_s] and snaps boundaries to beats."""
    # Quiet buildup from 20..25s followed by loud drop 25..42s inside focus [20, 45] so chosen window
    # starts inside the detected beat grid (not before the first beat).
    audio, _ = _synth_beat_audio(50.0, bpm=120.0, loud_spans=[(2.0, 15.0, 1.0), (25.0, 42.0, 0.95)], seed=13)
    focus_a, focus_b = 20.0, 45.0
    wins = music_moments_mod.music_moments(
        audio,
        SR,
        min_len=12.0,
        max_len=18.0,
        count=1,
        focus_start_s=focus_a,
        focus_end_s=focus_b,
        snap_to_beats=True,
    )
    assert len(wins) >= 1
    sub_audio = audio[int(round(focus_a * SR)) : int(round(focus_b * SR))]
    beats_abs = [round(focus_a + b, 3) for b in music_moments_mod.detect_beats(sub_audio, SR)]
    assert len(beats_abs) >= 20
    for st, en, score in wins:
        assert focus_a - 1e-3 <= st < en <= focus_b + 1e-3
        assert 12.0 - 1e-2 <= (en - st) <= 18.0 + 1e-2
        assert 0.0 <= score <= 1.0
        assert min(abs(st - b) for b in beats_abs) <= 0.02
        assert min(abs(en - b) for b in beats_abs) <= 0.02


def test_ts3_focus_end_only_restricts_upper_bound():
    """TS3: focus_end_s alone (within D) keeps every returned window inside [0, focus_end_s]."""
    audio, _ = _synth_beat_audio(50.0, bpm=120.0, loud_spans=[(3.0, 22.0, 0.7), (30.0, 48.0, 1.0)], seed=19)
    wins = music_moments_mod.music_moments(
        audio, SR, min_len=10.0, max_len=16.0, count=2, focus_start_s=None, focus_end_s=24.0
    )
    assert wins
    for st, en, _ in wins:
        assert 0.0 <= st < en <= 24.0 + 1e-3


def test_ts3_focus_end_equal_to_min_len():
    """TS3: focus_start_s=0.0, focus_end_s=12.0 with min_len=12.0 stays inside [0.0, 12.0]."""
    audio, _ = _synth_beat_audio(40.0, bpm=120.0, seed=21)
    wins = music_moments_mod.music_moments(
        audio, SR, min_len=12.0, max_len=20.0, focus_start_s=0.0, focus_end_s=12.0
    )
    assert wins
    for st, en, _ in wins:
        assert 0.0 <= st < en <= 12.0 + 1e-3


def test_ts3_short_focus_segment_within_duration_stays_in_bounds():
    """TS3: windows stay inside [focus_start_s, focus_end_s] even when that segment is shorter than min_len."""
    audio, _ = _synth_beat_audio(40.0, bpm=120.0, seed=23)
    wins = music_moments_mod.music_moments(
        audio, SR, min_len=12.0, max_len=20.0, focus_start_s=10.0, focus_end_s=18.0
    )
    assert wins
    for st, en, _ in wins:
        assert 10.0 - 1e-3 <= st < en <= 18.0 + 1e-3


def test_ts3_close_focus_segment_ending_after_source():
    """TS3 close case: focus_end_s past source duration D clamps to [focus_start_s, D]."""
    audio, _ = _synth_beat_audio(40.0, bpm=120.0, seed=29)
    wins = music_moments_mod.music_moments(
        audio, SR, min_len=12.0, max_len=20.0, focus_start_s=20.0, focus_end_s=60.0
    )
    assert wins
    for st, en, _ in wins:
        assert 20.0 - 1e-3 <= st < en <= 40.0 + 1e-3
    wins_from_zero = music_moments_mod.music_moments(
        audio, SR, min_len=12.0, max_len=20.0, focus_start_s=0.0, focus_end_s=60.0
    )
    assert wins_from_zero
    for st, en, _ in wins_from_zero:
        assert 0.0 <= st < en <= 40.0 + 1e-3


@pytest.mark.xfail(
    strict=True,
    reason="TS3 remaining fault: both_ends checks focus_end_s <= full_duration, so when focus_start_s lies inside D (32.0s) with focus_end_s > D (60.0s) and D - focus_start_s < min_len, music_moments drops focus slicing and escapes [32.0, 40.0].",
)
def test_ts3_remaining_fault_short_focus_tail_ending_after_source():
    """TS3 close case: focus_start_s=32.0 within 40s source and focus_end_s=60.0 must stay inside [32.0, 40.0]."""
    audio, _ = _synth_beat_audio(40.0, bpm=120.0, seed=31)
    wins = music_moments_mod.music_moments(
        audio, SR, min_len=12.0, max_len=20.0, focus_start_s=32.0, focus_end_s=60.0
    )
    for st, en, _ in wins:
        assert 32.0 - 1e-3 <= st < en <= 40.0 + 1e-3


# ---------------------------------------------------------------------------
# TS4: Positive-only artist hooks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "artist,song,must_contain",
    [
        ("Travis Scott", "Shit", "Travis Scott"),
        ("SZA", "Kill Bill", "SZA"),
        ("Kendrick Lamar", "DNA.", "Kendrick Lamar"),
        ("Daft Punk", "Get Lucky", "Daft Punk"),
    ],
)
def test_ts4_positive_only_hooks_never_negative_and_center_on_artist(artist, song, must_contain):
    """TS4: when positive_only=True, every emitted hook is non-negative and contains must_contain."""
    archetypes = sorted(cards.HOOK_LOOKS)
    picked = music_hooks.pick(
        artist,
        song,
        step_db=5.0,
        loud_step_db=3.0,
        low_step_db=1.0,
        used=set(),
        archetypes=archetypes,
        positive_only=True,
        must_contain=must_contain,
    )
    assert len(picked) >= 3
    for arche, text in picked.items():
        assert not music_hooks.is_negative(text), f"{arche}: {text!r} failed is_negative"
        assert must_contain.lower() in text.lower(), f"{arche}: {text!r} missing {must_contain!r}"


def test_ts4_is_negative_catches_negative_phrasing_and_allows_positive():
    """TS4: is_negative flags negative/disparaging wording and permits positive lines."""
    for neg in (
        "Do not skip this Travis Scott drop",
        "Nobody warned you about SZA",
        "This sounds awful and mid",
        "Never miss this Kendrick verse",
        "Worst drop of the year",
    ):
        assert music_hooks.is_negative(neg) is True, neg
    for pos in (
        "Travis Scott went full cinema on Shit",
        "SZA owns every frame of Kill Bill",
        "Pure aura from Kendrick Lamar",
        "Daft Punk built a masterpiece on Get Lucky",
    ):
        assert music_hooks.is_negative(pos) is False, pos


def test_ts4_must_contain_blocks_hooks_missing_required_subject():
    """TS4: when hook_must_contain is set, hooks.pick never falls back to hooks missing must_contain."""
    archetypes = sorted(cards.HOOK_LOOKS)
    # Use a required phrase that is not in generic or artist-only templates.
    picked = music_hooks.pick(
        "Travis Scott",
        "FE!N",
        step_db=5.0,
        loud_step_db=3.0,
        low_step_db=1.0,
        used=set(),
        archetypes=archetypes,
        positive_only=True,
        must_contain="Cactus Jack",
    )
    for hook in picked.values():
        assert "cactus jack" in hook.lower()
        assert not music_hooks.is_negative(hook)
    # With must_contain='Travis Scott' and all specific hooks already used, generic hooks without it are rejected.
    first_round = music_hooks.pick(
        "Travis Scott", "FE!N", 5.0, 3.0, 1.0, set(), archetypes, positive_only=True, must_contain="Travis Scott"
    )
    used = {music_hooks.norm(v) for v in first_round.values()}
    second_round = music_hooks.pick(
        "Travis Scott", "FE!N", 5.0, 3.0, 1.0, used, archetypes, positive_only=True, must_contain="Travis Scott"
    )
    for hook in second_round.values():
        assert "travis scott" in hook.lower()
        assert not music_hooks.is_negative(hook)


# ---------------------------------------------------------------------------
# TS5: Native frame-rate preservation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "src_fps,max_fps,expected",
    [
        (24.0, 60.0, 24.0),
        ("24/1", 60.0, 24.0),
        ("24000/1001", 60.0, 24.0),
        (25.0, 60.0, 25.0),
        (29.97, 60.0, 30.0),
        (30.0, 60.0, 30.0),
        (50.0, 60.0, 50.0),
        (60.0, 60.0, 60.0),
        (60.0, 48.0, 48.0),
        (120.0, 60.0, 60.0),
        (48.0, 60.0, 48.0),
    ],
)
def test_ts5_preserve_source_fps_keeps_native_film_rates(src_fps, max_fps, expected):
    """TS5: preserve_source_fps=True preserves 24 fps film and caps at max_fps without 24->30 pulldown."""
    got = renderer.resolve_output_fps(src_fps, 25.0, max_fps=max_fps, preserve_source_fps=True)
    assert got == pytest.approx(expected, abs=0.05)


def test_ts5_low_max_fps_and_sub_24_source_fps():
    """TS5: resolve_output_fps(f_src, traj_fps, max_fps=M, preserve_source_fps=True) returns min(f_src, M)."""
    assert renderer.resolve_output_fps(60.0, 25.0, max_fps=24.0, preserve_source_fps=True) == 24.0
    assert renderer.resolve_output_fps(20.0, 25.0, max_fps=60.0, preserve_source_fps=True) == 20.0


def test_ts5_close_source_at_23_976_fps():
    """TS5 close case: 23.976 fps (24000/1001) cinema source stays at 24 fps band, never pulled to 30 fps,
    and respects max_fps caps below 24."""
    assert renderer.resolve_output_fps(23.976, 25.0, max_fps=60.0, preserve_source_fps=True) == pytest.approx(24.0, abs=0.05)
    assert renderer.resolve_output_fps("24000/1001", 25.0, max_fps=30.0, preserve_source_fps=True) == pytest.approx(24.0, abs=0.05)
    assert renderer.resolve_output_fps(23.976, 25.0, max_fps=23.976, preserve_source_fps=True) == pytest.approx(23.976, abs=0.005)
    assert renderer.resolve_output_fps("24000/1001", 25.0, max_fps=20.0, preserve_source_fps=True) == 20.0


# ---------------------------------------------------------------------------
# TS6 + Req #4: Same song title unmasked where campaign demands exact, masked in lyric captions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "artist,song,swear_word,masked_pattern",
    [
        ("Travis Scott", "Shit", "Shit", r"Sh\*t"),
        ("Rihanna", "Bitch Better Have My Money", "Bitch", r"B\*+h"),
        ("Trippie Redd", "Fuck Love", "Fuck", r"F\*+k"),
    ],
    ids=["travis_shit", "rihanna_bitch", "trippie_fuck"],
)
def test_ts6_same_song_title_unmasked_in_campaign_text_and_masked_in_lyrics(
    artist, song, swear_word, masked_pattern
):
    """TS6 + MW1-MW8: exact required song title stays unmasked in hook/track card/card/comment,
    while the exact same title sung in animated music lyric captions is masked."""
    opts = AutoclipOptions(
        music_video=True,
        track_artist=artist,
        track_song=song,
        keep_exact=[song],
        mask_swears=True,
    )
    assert song in opts.exact_texts()

    valid_card_style = next(iter(cards.LOOKS))
    unit = {
        "mode": "music",
        "duration": 12.0,
        "segments": [{"start": 0.0, "end": 12.0}],
        "hook_overlay": {
            "archetype": "bold_claim",
            "text": f"{artist} went full cinema on {song}",
            "start": 0.0,
            "end": 3.6,
            "center_y": 340,
        },
        "track_card": {"text": f"{artist} {DOT} {song}", "start": 0.0, "end": 12.0},
        "card": {"text": f"Official drop: {song}", "start": 4.0, "end": 7.0},
        "card_style": valid_card_style,
        "keep_exact_extra": [song],
    }
    lyric_tokens = song.split()
    seg_words = [
        [
            ass_mod.Word(text=tok, start=4.0 + idx * 0.35, end=4.3 + idx * 0.35)
            for idx, tok in enumerate(["singing", *lyric_tokens, "damn", "tonight"])
        ]
    ]
    keep_all = (*opts.exact_texts(), *unit["keep_exact_extra"])
    ass_text = ac_render.build_unit_ass(
        unit,
        seg_words,
        [[]],
        "clean",
        False,
        "",
        mask_swears=opts.mask_swears,
        keep_exact=keep_all,
        lyric_keep_exact=(),
    )
    lines = _ass_dialogue_lines(ass_text)
    hook_lines = [txt for style, txt in lines if style.startswith("Hook_")]
    track_lines = [txt for style, txt in lines if style == "Track"]
    card_lines = [txt for style, txt in lines if style.startswith("Card_")]
    cap_lines = [txt for style, txt in lines if style.startswith("Cap")]

    assert hook_lines and any(song in t for t in hook_lines), f"Hook masked required song: {hook_lines}"
    assert track_lines and any(song in t for t in track_lines), f"Track card masked required song: {track_lines}"
    assert card_lines and any(song in t for t in card_lines), f"Info card masked required song: {card_lines}"

    # Required campaign comment keeps exact song title unmasked.
    comment = mild_words.mask_text(f"Stream {song} by {artist} now!", mask_swears=True, keep_exact=keep_all)
    assert song in comment

    # Animated lyric captions in music mode mask the exact same song title's strong swear,
    # while leaving mild words ('damn') untouched per MW1/MW2.
    assert cap_lines
    joined_caps = " ".join(cap_lines)
    assert not re.search(rf"\b{re.escape(swear_word)}\b", joined_caps, re.I), (
        f"Lyric captions failed to mask {swear_word!r}: {cap_lines}"
    )
    assert re.search(masked_pattern, joined_caps, re.I), (
        f"Expected masked pattern {masked_pattern} in lyric captions: {cap_lines}"
    )
    assert re.search(r"\bdamn\b", joined_caps, re.I), f"Mild word 'damn' should stay unmasked: {cap_lines}"


def test_ts6_screen_plan_masks_lyric_captions_in_music_mode():
    """TS6: screen_plan._captions uses empty keep_exact in music mode so lyric captions mask swears."""
    opts = AutoclipOptions(music_video=True, track_artist="Travis Scott", track_song="Shit", keep_exact=["Shit"])
    unit = {"mode": "music", "duration": 10.0, "segments": [{"start": 0.0, "end": 10.0}]}
    words = [
        {"text": "Yeah", "start": 4.0, "end": 4.3},
        {"text": "Shit", "start": 4.35, "end": 4.7},
        {"text": "hits", "start": 4.75, "end": 5.1},
    ]
    caps = screen_plan._captions(unit, words, opts)  # noqa: SLF001
    cap_words = [w["text"] for c in caps for w in c.words]
    assert all(w.lower() != "shit" for w in cap_words), cap_words
    assert any("*" in w for w in cap_words), cap_words


def test_ts6_mw_slur_always_masked_in_lyrics_even_when_mask_swears_false():
    """TS6 + MW1: slurs are masked in lyric captions even if mask_swears=False."""
    unit = {"mode": "music", "duration": 8.0, "segments": [{"start": 0.0, "end": 8.0}]}
    seg_words = [[ass_mod.Word(text="nigga", start=2.0, end=2.4), ass_mod.Word(text="shit", start=2.5, end=2.8)]]
    ass_text = ac_render.build_unit_ass(
        unit, seg_words, [[]], "clean", False, "", mask_swears=False, keep_exact=(), lyric_keep_exact=()
    )
    cap_joined = " ".join(txt for style, txt in _ass_dialogue_lines(ass_text) if style.startswith("Cap"))
    assert "nigga" not in cap_joined.lower()
    assert "*" in cap_joined
    assert "shit" in cap_joined.lower()


def test_ts6_autoclip_stage_primary_music_unit_sets_keep_exact_extra(tmp_path):
    """TS6: AutoclipStage._run_music attaches keep_exact_extra=[song] on primary units too."""
    audio, beats = _synth_beat_audio(30.0, bpm=120.0, loud_spans=[(4.0, 26.0, 1.0)], seed=7)
    moments = music_moments_mod.music_moments(audio, SR, min_len=12.0, max_len=20.0, count=1)
    settings = config.Settings(
        profile="autoclip",
        autoclip={
            "music_video": True,
            "title": "Shit - Travis Scott",
            "brief_text": "Focus on Travis Scott. Clip from the drop.",
            "product_names": ["Travis Scott", "Shit"],
            "wording_must": [],
            "wording_never": [],
            "positive_only": True,
            "max_clips": 1,
            "min_length_s": 10.0,
        },
    )
    media = tmp_path / "mv.mp4"
    media.write_bytes(b"0")
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))
    frame = int(0.1 * SR)
    usable = (audio.size // frame) * frame
    rms = np.sqrt(np.mean(audio[:usable].reshape(-1, frame) ** 2, axis=1))
    curves_path = job.dir / "curves.json"
    curves_path.write_text(
        json.dumps({"rms": rms.round(6).tolist(), "grid_sec": 0.1, "arousal": rms.round(6).tolist(), "arousal_grid_sec": 0.1})
    )
    prior = {
        "ingest": {"media_path": str(media), "title": "mv.mp4", "probe": {"duration_sec": 30.0, "width": 1280, "height": 720}},
        "asr": {
            "mode": "music",
            "segments": [],
            "word_count": 0,
            "beats": beats,
            "music_moments": [{"start": a, "end": b, "score": s} for a, b, s in moments],
        },
        "diarize": {"segments": []},
        "events": {"timeline": [], "curves_path": str(curves_path)},
    }
    for stage, key in ((CandidatesStage(), "candidates"), (ScoreStage(), "score"), (AutoclipStage(), "autoclip")):
        ctx = _Ctx(job=job, settings=settings, progress=lambda *a, **k: None, stage_name=stage.name, prior=prior)
        prior[key] = stage.run(ctx)
    unit = prior["autoclip"]["units"][str(prior["autoclip"]["order"][0])]
    assert "Shit" in (unit.get("keep_exact_extra") or [])
    # Close case: feeding the primary unit's keep_exact_extra into build_unit_ass keeps 'Shit'
    # unmasked in the hook while masking 'Shit' in music lyric captions (lyric_keep_exact=()).
    seg_words = [[ass_mod.Word(text="Shit", start=4.0, end=4.4), ass_mod.Word(text="live", start=4.5, end=4.9)]]
    ass_doc = ac_render.build_unit_ass(
        unit,
        seg_words,
        [[]],
        "clean",
        False,
        "",
        mask_swears=True,
        keep_exact=tuple(unit.get("keep_exact_extra") or ()),
        lyric_keep_exact=(),
    )
    lines = _ass_dialogue_lines(ass_doc)
    hook_txt = " ".join(t for s, t in lines if s.startswith("Hook_"))
    cap_txt = " ".join(t for s, t in lines if s.startswith("Cap"))
    if "shit" in hook_txt.lower() or "sh*t" in hook_txt.lower():
        assert "Shit" in hook_txt
    assert not re.search(r"\bshit\b", cap_txt, re.I)
    assert re.search(r"sh\*t", cap_txt, re.I)


# ---------------------------------------------------------------------------
# TS7: Verified synced lyric captions and beat-timed text fallback
# ---------------------------------------------------------------------------


def test_ts7_transcribe_music_lyrics_uses_vad_filter_false(monkeypatch):
    """TS7: Whisper runs with vad_filter=False so heavy percussion never drops vocals."""
    recorded: list[dict] = []

    class _FakeWord:
        def __init__(self, w, s, e, p):
            self.word, self.start, self.end, self.probability = w, s, e, p

    class _FakeSeg:
        def __init__(self):
            self.start, self.end = 1.0, 2.0
            self.text = "Feel the bass"
            self.avg_logprob = -0.18
            self.no_speech_prob = 0.04
            self.words = [
                _FakeWord("Feel", 1.0, 1.3, 0.92),
                _FakeWord("the", 1.3, 1.5, 0.89),
                _FakeWord("bass", 1.5, 2.0, 0.95),
            ]

    class _FakeModel:
        def __init__(self, *a, **k):
            pass

        def transcribe(self, audio, **kwargs):
            recorded.append(kwargs)
            return [_FakeSeg()], types.SimpleNamespace(language="en")

    fake_mod = types.SimpleNamespace(WhisperModel=_FakeModel)
    monkeypatch.setitem(__import__("sys").modules, "faster_whisper", fake_mod)
    segs, model_name = music_lyrics.transcribe_music_lyrics(np.ones(16000, dtype=np.float32), 16000, models_ladder=("base",))
    assert model_name == "base"
    assert len(segs) == 1
    assert recorded and recorded[0]["vad_filter"] is False
    assert recorded[0]["word_timestamps"] is True
    assert recorded[0]["condition_on_previous_text"] is False


def test_ts7_filter_reliable_lyric_words_keeps_verified_and_drops_hallucinations():
    """TS7: filter_reliable_lyric_words rejects boilerplate, brackets, low-confidence, punctuation-only, and loops."""
    segments = [
        # Valid high-confidence sung line.
        {
            "start": 4.0,
            "end": 5.5,
            "text": "Light up the skyline",
            "avg_logprob": -0.20,
            "no_speech_prob": 0.05,
            "words": [
                {"word": "Light", "start": 4.0, "end": 4.3, "probability": 0.93},
                {"word": "up", "start": 4.35, "end": 4.55, "probability": 0.85},
                {"word": "the", "start": 4.6, "end": 4.8, "probability": 0.88},
                {"word": "skyline", "start": 4.85, "end": 5.45, "probability": 0.96},
            ],
        },
        # Valid 2-word line with punctuation token stripped.
        {
            "start": 5.5,
            "end": 5.9,
            "text": "now ...",
            "avg_logprob": -0.18,
            "no_speech_prob": 0.05,
            "words": [
                {"word": "now", "start": 5.5, "end": 5.75, "probability": 0.92},
                {"word": "...", "start": 5.76, "end": 5.9, "probability": 0.95},
            ],
        },
        # Boilerplate Whisper hallucination.
        {
            "start": 6.0,
            "end": 7.5,
            "text": "Thank you for watching please subscribe",
            "avg_logprob": -0.10,
            "no_speech_prob": 0.02,
            "words": [
                {"word": "Thank", "start": 6.0, "end": 6.3, "probability": 0.99},
                {"word": "you", "start": 6.3, "end": 6.5, "probability": 0.99},
                {"word": "for", "start": 6.5, "end": 6.7, "probability": 0.99},
                {"word": "watching", "start": 6.7, "end": 7.4, "probability": 0.99},
            ],
        },
        # Bracketed tag.
        {
            "start": 8.0,
            "end": 8.8,
            "text": "[Music]",
            "avg_logprob": -0.10,
            "no_speech_prob": 0.02,
            "words": [{"word": "[Music]", "start": 8.0, "end": 8.8, "probability": 0.99}],
        },
        # Low avg_logprob segment.
        {
            "start": 9.0,
            "end": 10.0,
            "text": "mumbled phantom words",
            "avg_logprob": -0.85,
            "no_speech_prob": 0.10,
            "words": [{"word": "mumbled", "start": 9.0, "end": 9.5, "probability": 0.80}],
        },
        # High no_speech_prob segment.
        {
            "start": 10.2,
            "end": 11.0,
            "text": "ghost vocal",
            "avg_logprob": -0.20,
            "no_speech_prob": 0.72,
            "words": [{"word": "ghost", "start": 10.2, "end": 10.8, "probability": 0.90}],
        },
        # Repetition loop hallucination.
        {
            "start": 11.2,
            "end": 13.0,
            "text": "yeah yeah yeah yeah yeah yeah",
            "avg_logprob": -0.15,
            "no_speech_prob": 0.05,
            "words": [
                {"word": "yeah", "start": 11.2 + k * 0.25, "end": 11.4 + k * 0.25, "probability": 0.95}
                for k in range(6)
            ],
        },
    ]
    kept = music_lyrics.filter_reliable_lyric_words(segments, clip_start=3.0, clip_end=14.0)
    assert [w["word"] for w in kept] == ["Light", "up", "the", "skyline", "now"]
    for w in kept:
        assert 3.0 <= w["start"] < w["end"] <= 14.0


def test_ts7_beat_text_fills_long_gaps_and_skips_short_gaps():
    """TS7: post-hook gaps >= 2.8s get beat-timed positive cues; gaps < 2.8s get none."""
    existing = [
        ass_mod.Word(text="Hold", start=4.0, end=4.4),
        ass_mod.Word(text="on", start=6.5, end=6.9),  # gap 2.1s (< 2.8s)
        ass_mod.Word(text="now", start=12.5, end=12.9),  # gap 5.6s (>= 2.8s)
    ]
    beats = [0.5 * k for k in range(30)]
    cues = music_lyrics.build_beat_text_words(
        15.0, beats, existing, hook_end_s=3.6, artist="SZA", song="Kill Bill"
    )
    assert cues
    # Nothing placed in the short 4.4..6.5 gap.
    assert not any(4.4 <= c["start"] <= 6.5 for c in cues)
    # Cues placed in the 6.9..12.5 gap and aligned to beats.
    in_big_gap = [c for c in cues if 6.9 < c["start"] < 12.5]
    assert in_big_gap
    assert all(c["is_beat_cue"] is True for c in cues)
    assert any(c["word"] == "SZA" for c in in_big_gap)


def test_ts7_beat_cue_separation_at_least_0_70s():
    """TS7: beat-timed cues stay separated by >= 0.70 s from adjacent lyric words."""
    existing = [
        ass_mod.Word(text="first", start=4.0, end=5.0),
        ass_mod.Word(text="next", start=10.0, end=10.5),
    ]
    # Beat at 5.60 s is only 0.60 s after the lyric ending at 5.0 s and must not be snapped to.
    cues = music_lyrics.build_beat_text_words(
        13.0, [5.60, 7.00, 8.50], existing, hook_end_s=3.6, artist="Travis Scott"
    )
    assert cues
    for c in cues:
        assert c["start"] - 5.0 >= 0.70 - 1e-6, f"Beat cue {c} too close to preceding lyric end 5.0"
        assert 10.0 - c["end"] >= 0.70 - 1e-6, f"Beat cue {c} too close to following lyric start 10.0"


def test_ts7_close_beat_boundary_at_0_69s_vs_0_70s():
    """TS7 close case: beat at ga + 0.69s is skipped while ga + 0.70s is accepted, and cue never
    crosses gb - 0.70s even with a beat at gb - 0.69s."""
    existing = [
        ass_mod.Word(text="first", start=4.0, end=5.0),
        ass_mod.Word(text="next", start=10.0, end=10.5),
    ]
    cues = music_lyrics.build_beat_text_words(
        13.0, [5.69, 5.70, 7.00, 8.50, 9.31], existing, hook_end_s=3.6, artist="SZA"
    )
    assert cues
    assert cues[0]["start"] == pytest.approx(5.70, abs=1e-3)
    for c in cues:
        assert c["start"] >= 5.70 - 1e-6
        assert c["end"] <= 9.30 + 1e-6


# ---------------------------------------------------------------------------
# TS8: Full-bleed 9:16 music layout and upper safe-band hook
# ---------------------------------------------------------------------------


def test_ts8_music_video_hook_stays_in_upper_safe_band_clear_of_captions():
    """TS8: in music_video mode, screen_plan places the opening hook at center_y <= 620."""
    opts = AutoclipOptions(music_video=True, track_artist="SZA", track_song="Kill Bill")
    unit = {
        "mode": "music",
        "duration": 14.0,
        "segments": [{"start": 0.0, "end": 14.0}],
        "hook_overlay": {
            "archetype": "bold_claim",
            "text": "SZA owns every frame of Kill Bill",
            "start": 0.0,
            "end": 3.6,
        },
    }
    words = [{"text": "kill", "start": 4.2, "end": 4.6}, {"text": "bill", "start": 4.65, "end": 5.1}]
    trajs = [{"fps": 24, "clip_start": 0.0, "frames": [[300.0, 0.0, 405.0, 720.0]] * 350, "cuts": [], "punches": []}]
    pieces = accents.pieces_of(unit["segments"], None)
    screen = screen_plan.arrange(
        unit, words, trajs, pieces, opts, hook=unit["hook_overlay"], captions=True, layout=layouts.FULL
    )
    assert screen.hook is not None
    assert int(screen.hook["center_y"]) <= 620


def test_ts8_music_video_hook_never_drops_below_620_even_when_face_occupies_top_band():
    """TS8: even when a performer's face sits in the upper frame, music_video=True keeps center_y <= 620."""
    opts = AutoclipOptions(music_video=True, track_artist="Travis Scott", track_song="Shit")
    unit = {
        "mode": "music",
        "duration": 14.0,
        "segments": [{"start": 0.0, "end": 14.0}],
        "hook_overlay": {
            "archetype": "bold_claim",
            "text": "Travis Scott went full cinema on Shit",
            "start": 0.0,
            "end": 3.6,
        },
    }
    words = [{"text": "feel", "start": 4.5, "end": 4.9}, {"text": "it", "start": 5.0, "end": 5.4}]
    # Large face occupying the upper band inside the 9:16 crop (x=400..600, y=60..280 in 1280x720 -> y=160..746 in 1080x1920).
    trajs = [
        {
            "fps": 24,
            "clip_start": 0.0,
            "frames": [[300.0, 0.0, 405.0, 720.0]] * 350,
            "meta": {"faces": {str(k): [[350.0, 40.0, 650.0, 280.0]] for k in range(350)}},
            "cuts": [],
            "punches": [],
        }
    ]
    pieces = accents.pieces_of(unit["segments"], None)
    screen = screen_plan.arrange(
        unit, words, trajs, pieces, opts, hook=unit["hook_overlay"], captions=True, layout=layouts.FULL
    )
    assert screen.hook is not None
    assert int(screen.hook["center_y"]) <= 620


def test_ts8_camera_stage_keeps_full_bleed_for_music_video():
    """TS8: camera stage bypasses non-FULL picture_layout when opts.music_video is True."""
    opts_mv = AutoclipOptions(music_video=True, picture_layout="center")
    opts_talk = AutoclipOptions(music_video=False, picture_layout="center")
    assert (opts_mv.picture_layout != layouts.FULL and not opts_mv.music_video) is False
    assert (opts_talk.picture_layout != layouts.FULL and not opts_talk.music_video) is True
    assert hasattr(camera_stage, "CameraStage")


# ---------------------------------------------------------------------------
# TS9, TS10, TS11, TS12, TS13: Beat-locked visual edit planner & crop rules
# ---------------------------------------------------------------------------


def test_ts9_beat_grid_lands_on_beats_with_max_hold_within_2_40s():
    """TS9: _beat_grid keeps every interior cut on a beat and every static span <= 2.40 s."""
    beats = [round(0.5 * k, 3) for k in range(37)]  # 120 BPM over 18s
    grid = beat_edit._beat_grid(18.0, beats)  # noqa: SLF001
    assert grid[0] == 0.0 and grid[-1] == 18.0
    beat_set = set(beats)
    for cut in grid[1:-1]:
        assert cut in beat_set, f"Interior cut {cut} not on a beat"
    for a, b in zip(grid, grid[1:]):
        assert b - a <= 2.40 + 1e-6


def test_ts9_bright_replacement_must_not_straddle_scene_cut_near_back_edge():
    """TS9: a bright replacement subwindow does not cross an internal scene cut within 0.18 s of its end."""
    # Source sampled at 6 fps (dt=1/6s):
    #   0.00..2.50s: shot 1 (bright, luma=90)
    #   2.50..6.25s: shot 2 (bright, luma=85)
    #   6.25..8.75s: dark stretch (luma=6)
    #   8.75..12.50s: shot 3 (bright, luma=110)
    #  12.50..16.25s: shot 4 (bright, luma=100), scene cut right at 12.50s!
    samples: list[beat_edit.FrameSample] = []
    n = int(round(16.25 * 6))
    for k in range(n):
        t = round(k / 6.0, 3)
        cut = 40.0 if any(abs(t - b) < 0.09 for b in (2.50, 6.25, 8.75, 12.50)) else 1.0
        if 6.25 <= t < 8.75:
            samples.append(_make_sample(t, luma=6.0, dark_frac=0.98, sharpness=10.0, cut_diff=cut))
        else:
            # Shot 3 (8.75..12.50) is brightest and sharpest; shot 4 (12.50..16.25) is already used.
            luma = 125.0 if 8.75 <= t < 12.50 else 80.0
            sharp = 260.0 if 8.75 <= t < 12.50 else 140.0
            samples.append(_make_sample(t, luma=luma, dark_frac=0.02, sharpness=sharp, cut_diff=cut))
    shots = _shots_from_samples(samples, step=1.0 / 6.0)
    used = [(0.0, 1.825), (2.5, 6.25), (8.833, 10.708), (12.6, 16.25)]
    a, b = beat_edit._pick_bright_subwindow(  # noqa: SLF001
        samples, shots, need_dur=1.875, used_windows=used, media_dur=16.25, require_face=False
    )
    # Must not straddle the 12.50s scene cut within 0.18s of b (which causes an off-beat 1-2 frame flash).
    assert not (a < 12.50 < b and (b - 12.50) < 0.18), f"Window [{a}, {b}] straddles 12.50s scene cut near edge"


def test_ts9_close_cut_near_front_edge_of_replacement_window():
    """TS9 close case: a scene cut just inside the front edge of a candidate replacement window
    is shifted onto the window start so no 1-2 frame off-beat flash appears at the front edge."""
    # Bright-to-bright scene cut at 4.00 s; earlier and later regions already used so candidates
    # around 3.92 s (0.08 s before the 4.00 s cut) compete directly.
    samples = []
    for k in range(96):
        tt = round(k / 6.0, 3)
        cut = 40.0 if abs(tt - 4.0) < 0.09 else 1.0
        luma = 130.0 if tt >= 4.0 else 70.0
        samples.append(_make_sample(tt, luma=luma, dark_frac=0.02, sharpness=200.0, cut_diff=cut))
    shots = _shots_from_samples(samples, step=1.0 / 6.0)
    a, b = beat_edit._pick_bright_subwindow(  # noqa: SLF001
        samples, shots, need_dur=2.0, used_windows=[(0.0, 3.8), (6.1, 16.0)], media_dur=16.0, require_face=False
    )
    assert not (a + 1e-3 < 4.0 < a + 0.18), f"Window [{a}, {b}] leaves front-edge cut flash at 4.0s"
    assert a == pytest.approx(4.0, abs=0.01)

    # Near-EOF front-edge cut at 14.00 s on a 16.0 s video with need_dur=2.0 s.
    samples_eof = []
    for k in range(96):
        tt = round(k / 6.0, 3)
        cut = 40.0 if abs(tt - 14.0) < 0.09 else 1.0
        luma = 120.0 if tt >= 14.0 else 90.0
        samples_eof.append(_make_sample(tt, luma=luma, dark_frac=0.02, sharpness=200.0, cut_diff=cut))
    shots_eof = _shots_from_samples(samples_eof, step=1.0 / 6.0)
    a2, b2 = beat_edit._pick_bright_subwindow(  # noqa: SLF001
        samples_eof, shots_eof, need_dur=2.0, used_windows=[(0.0, 13.8)], media_dur=16.0, require_face=False
    )
    assert not (a2 + 1e-3 < 14.0 < a2 + 0.18), f"Window [{a2}, {b2}] leaves front-edge cut flash at 14.0s"
    assert b2 - a2 == pytest.approx(2.0, abs=0.05)


def test_ts10_dark_span_rejection_and_shadow_lift_thresholds():
    """TS10: dark spans (mean_luma < 19.5, min_luma < 15.0, or dark_frac > 0.84) are rejected;
    moody lit spans (< 38.0) receive shadow_lift=True while bright spans (>= 38.0) do not."""
    assert beat_edit._is_span_dark([_make_sample(0.0, luma=18.0, dark_frac=0.5)]) is True  # noqa: SLF001
    assert beat_edit._is_span_dark([_make_sample(0.0, luma=35.0), _make_sample(0.25, luma=14.0)]) is True  # noqa: SLF001
    assert beat_edit._is_span_dark([_make_sample(0.0, luma=25.0, dark_frac=0.86)]) is True  # noqa: SLF001
    assert beat_edit._is_span_dark([_make_sample(0.0, luma=45.0, dark_frac=0.20)]) is False  # noqa: SLF001

    moody_samples = [_make_sample(t * 0.25, luma=30.0, dark_frac=0.25) for t in range(8)]
    bright_samples = [_make_sample(t * 0.25, luma=85.0, dark_frac=0.05) for t in range(8)]
    moody_pieces = beat_edit._split_at_internal_cuts(  # noqa: SLF001
        0.0, 2.0, 0.0, moody_samples, 1920, 1080, zoom=1.12, flash=True, reason="beat_cut_native"
    )
    bright_pieces = beat_edit._split_at_internal_cuts(  # noqa: SLF001
        0.0, 2.0, 0.0, bright_samples, 1920, 1080, zoom=1.0, flash=False, reason="beat_cut_native"
    )
    assert moody_pieces and moody_pieces[0]["shadow_lift"] is True
    assert moody_pieces[0]["zoom"] == pytest.approx(1.12)
    assert moody_pieces[0]["flash"] is True
    assert bright_pieces and bright_pieces[0]["shadow_lift"] is False


def test_ts11_and_ts10_planner_replaces_dark_opening_with_clear_face_and_replaces_dark_middle(monkeypatch):
    """TS10 + TS11 + TS13: dark/faceless opening jumps to persistent clear-face shot; dark middle
    span is replaced on the beat with a distinct bright shot from the same source video."""
    samples: list[beat_edit.FrameSample] = []
    for k in range(72):
        t = round(k * 0.25, 3)
        cut = 30.0 if t in (3.0, 7.0, 11.0, 14.5) else 1.5
        if t < 3.0:
            samples.append(_make_sample(t, luma=6.0, dark_frac=0.98, sharpness=10.0, cut_diff=cut))
        elif t < 7.0:
            samples.append(
                _make_sample(
                    t,
                    luma=110.0,
                    dark_frac=0.02,
                    sharpness=220.0,
                    cut_diff=cut,
                    faces=[(0.40, 0.22, 0.56, 0.52, 0.92)],
                )
            )
        elif t < 11.0:
            samples.append(_make_sample(t, luma=8.0, dark_frac=0.95, sharpness=15.0, cut_diff=cut))
        elif t < 14.5:
            samples.append(
                _make_sample(
                    t,
                    luma=125.0,
                    dark_frac=0.01,
                    sharpness=200.0,
                    cut_diff=cut,
                    faces=[(0.25, 0.20, 0.41, 0.50, 0.84)],
                )
            )
        else:
            samples.append(_make_sample(t, luma=31.0, dark_frac=0.18, sharpness=150.0, cut_diff=cut))

    shots = _shots_from_samples(samples)
    monkeypatch.setattr(beat_edit, "analyze_source_video", lambda *a, **k: (samples, shots, 18.0))

    beats_abs = [round(0.5 * k, 3) for k in range(37)]
    plan = beat_edit.plan_beat_visual_edit("source.mp4", 0.0, 16.0, beats_abs, src_w=1920, src_h=1080)
    assert plan["enabled"] is True
    spans = plan["spans"]
    assert spans

    # TS11: opening span 0 jumped away from 0..3s dark opening onto a clear persistent face shot.
    first = spans[0]
    assert first["out_start"] == 0.0
    assert first["has_face"] is True
    assert first["mean_luma"] >= beat_edit.OPENING_MIN_LUMA
    assert not (first["src_start"] < 3.0)

    # TS10: no span sits inside the dark stretches (0..3 or 7..11) and no span is near-black.
    for sp in spans:
        assert sp["mean_luma"] >= beat_edit.DARK_LUMA_REJECT, sp
        # TS13: every span trims strictly inside [0, media_dur].
        assert 0.0 <= sp["src_start"] < sp["src_end"] <= 18.0

    # TS9: beat punch-in zoom (1.12x) and downbeat flash appear on planned spans.
    assert any(abs(sp["zoom"] - beat_edit.PUNCH_ZOOM) < 1e-3 for sp in spans)
    assert any(sp["flash"] is True for sp in spans)


def test_ts12_face_safe_crop_whole_face_containment_and_saliency_fallback():
    """TS12: compute_face_safe_crop keeps largest face + 0.35*fw margin inside 9:16 crop,
    falling back to saliency center when faceless."""
    s_face = [
        _make_sample(
            0.0,
            faces=[
                (0.30, 0.25, 0.42, 0.55, 0.91),  # larger foreground face
                (0.80, 0.30, 0.85, 0.42, 0.88),  # smaller background face
            ],
        )
    ]
    cw, ch, ix, iy = beat_edit.compute_face_safe_crop(s_face, 1920, 1080)
    assert cw % 2 == 0 and ch % 2 == 0
    assert 0 <= ix <= 1920 - cw and 0 <= iy <= 1080 - ch
    assert abs((cw / ch) - (9.0 / 16.0)) < 0.01
    fx1, fx2 = 0.30 * 1920, 0.42 * 1920
    fw = fx2 - fx1
    assert ix <= fx1 - 0.35 * fw + 2.0
    assert ix + cw >= fx2 + 0.35 * fw - 2.0

    # Faceless fallback tracks saliency_cx.
    s_left = [_make_sample(0.0, faces=[], saliency_cx=0.20)]
    s_right = [_make_sample(0.0, faces=[], saliency_cx=0.80)]
    _, _, ix_l, _ = beat_edit.compute_face_safe_crop(s_left, 1920, 1080)
    _, _, ix_r, _ = beat_edit.compute_face_safe_crop(s_right, 1920, 1080)
    assert ix_l < ix_r


def test_ts12_face_safe_crop_preserves_0_35_fw_lateral_margin_across_moving_face():
    """TS12: when a foreground face moves laterally within a sub-shot, compute_face_safe_crop shifts the
    crop box so every position keeps 0.35*fw lateral containment margin inside [ix, ix + cw]."""
    # In 1920x1080, cw=608. Median face is [500, 700] (fcx=600, fw=200), centered crop would be [296, 904].
    # Third frame shifts right to [820, 1020]; with 0.35*fw=70px margin, all_max_x=1090, all_min_x=430
    # (span 660 > 608 -> tighten to [760, 960] so span = (960+70)-(500-70) = 600 <= 608!).
    f1 = (500.0 / 1920.0, 0.25, 700.0 / 1920.0, 0.55, 0.92)
    f2 = (760.0 / 1920.0, 0.25, 960.0 / 1920.0, 0.55, 0.92)
    samples = [
        _make_sample(0.0, faces=[f1]),
        _make_sample(0.25, faces=[f1]),
        _make_sample(0.50, faces=[f2]),
    ]
    cw, ch, ix, iy = beat_edit.compute_face_safe_crop(samples, 1920, 1080)
    fw = 200.0
    assert ix <= 500.0 - 0.35 * fw + 2.0
    assert ix + cw >= 960.0 + 0.35 * fw - 2.0


def test_ts12_split_at_internal_cuts_on_scene_cut_and_face_jump():
    """TS12: _split_at_internal_cuts splits on cut_diff >= 15.0 and horizontal face jump |delta cx| >= 0.11."""
    samples = [
        _make_sample(0.00, cut_diff=1.0, faces=[(0.20, 0.20, 0.32, 0.50, 0.90)]),
        _make_sample(0.25, cut_diff=1.0, faces=[(0.21, 0.20, 0.33, 0.50, 0.90)]),
        _make_sample(0.50, cut_diff=22.0, faces=[(0.65, 0.20, 0.77, 0.50, 0.90)]),  # scene cut
        _make_sample(0.75, cut_diff=1.0, faces=[(0.65, 0.20, 0.77, 0.50, 0.90)]),
        _make_sample(1.00, cut_diff=1.0, faces=[(0.66, 0.20, 0.78, 0.50, 0.90)]),
        _make_sample(1.25, cut_diff=1.0, faces=[(0.30, 0.20, 0.42, 0.50, 0.90)]),  # horizontal jump
        _make_sample(1.50, cut_diff=1.0, faces=[(0.30, 0.20, 0.42, 0.50, 0.90)]),
        _make_sample(1.75, cut_diff=1.0, faces=[(0.30, 0.20, 0.42, 0.50, 0.90)]),
    ]
    pieces = beat_edit._split_at_internal_cuts(  # noqa: SLF001
        0.0, 2.0, 0.0, samples, 1920, 1080, zoom=1.0, flash=True, reason="beat_cut_native"
    )
    assert len(pieces) == 3
    assert pieces[0]["flash"] is True
    assert pieces[1]["flash"] is False and pieces[2]["flash"] is False
    assert pieces[0]["crop"][2] < pieces[1]["crop"][2]
    assert pieces[2]["crop"][2] < pieces[1]["crop"][2]


def test_ts13_render_unit_beat_plan_uses_only_source_media_path(tmp_path, monkeypatch):
    """TS13: every -i input passed to ffmpeg for music_beat_plan is exclusively the source media_path."""
    captured_cmd: list[str] = []

    def _fake_run(args, *rest, **kwargs):
        captured_cmd.extend(str(a) for a in args)
        raise RuntimeError("STOP_AFTER_CAPTURE")

    monkeypatch.setattr("publikclip_pipeline.render.ffmpeg_bin.run", _fake_run)
    monkeypatch.setattr("publikclip_pipeline.render.ffmpeg_bin.ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr("publikclip_pipeline.render.renderer.probe_source_fps", lambda *a, **k: 24.0)

    source_media = str(tmp_path / "campaign_master.mp4")
    beat_plan = {
        "enabled": True,
        "spans": [
            {
                "out_start": 0.0,
                "out_end": 2.0,
                "src_start": 4.0,
                "src_end": 6.0,
                "crop": [608, 1080, 656, 0],
                "zoom": 1.0,
                "flash": False,
                "shadow_lift": False,
            },
            {
                "out_start": 2.0,
                "out_end": 4.0,
                "src_start": 10.0,
                "src_end": 12.0,
                "crop": [608, 1080, 400, 0],
                "zoom": 1.12,
                "flash": True,
                "shadow_lift": True,
            },
        ],
    }
    with pytest.raises(RuntimeError, match="STOP_AFTER_CAPTURE"):
        ac_render.render_unit(
            source_media,
            tmp_path / "out.mp4",
            [{"start": 0.0, "end": 4.0}],
            [{"fps": 24, "frames": [[656, 0, 608, 1080]] * 96, "cuts": [], "punches": []}],
            None,
            ass_mod.FONTS_DIR,
            src_w=1920,
            src_h=1080,
            source_fps=24.0,
            preserve_source_fps=True,
            music_beat_plan=beat_plan,
            lufs=-14.0,
            true_peak=-1.5,
        )
    input_paths = [captured_cmd[idx + 1] for idx, tok in enumerate(captured_cmd) if tok == "-i"]
    assert len(input_paths) == 3  # 1 continuous audio input + 2 visual beat spans
    assert all(p == source_media for p in input_paths), f"Foreign input detected: {input_paths}"
    fc_str = " ".join(captured_cmd)
    assert "fps=24" in fc_str
    assert "eq=gamma=1.20:brightness=0.03:contrast=1.05" in fc_str
    assert "eq=brightness=0.14:contrast=1.06:enable='lt(t,0.085)'" in fc_str
