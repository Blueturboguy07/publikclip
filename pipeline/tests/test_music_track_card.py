"""Spec tests for the music track card (written from the spec only, never from the implementation).

Spec under test
---------------
A. `publikclip_pipeline.music.mode.track_label(title, brief_text) -> str`, a pure function.
   Returns "<Artist> · <Song>" (U+00B7 middle dot, single spaces around it), or just
   "<Artist>" when only the artist is known, or "" when neither can be found. Handles
   "<Artist>'s <Song> (music video|video|song|single|track|official video)" in the brief,
   quoted song names (straight double, curly double, straight single) with an artist,
   "<Song> by <Artist>", and an artist taken from the title prefix before words like
   "Music Clipping", "Clipping", "Campaign", "|", "-". Payout noise such as "$2.5 CPM" and
   "per 1k" never leaks into the label. Original capitalization is kept. At most 48
   characters: when too long the song part is dropped first. It never invents names:
   unclear input gives "".

B. In music mode (footage without speech, autoclip profile), when track_label of the
   campaign title and brief_text is non-empty and info_card is enabled (HS1), every music clip carries,
   besides its hook text layer (a headline or hook overlay, adds_info False), the layer
   {"type": "card", "start_s": 0.0, "end_s": <clip duration>, "text": <label>,
    "adds_info": True, "role": "track_card"}. With an empty label the outputs are unchanged.

C. The label is burned into the rendered video for the whole clip, inside the safe area (not
   in the top 8% or bottom 20% of the frame), and does not overlap the headline text (the held
   hook, whose wording may itself use the label). Empty label: nothing of the label is drawn.
   Section C renders real video through the autoclip render path, so it needs an ffmpeg with
   the `subtitles` filter (the product fetches one on first use); without one it is skipped.

The audio for B and C is synthetic music with no speech (quiet chord bed, loud kick/hat/pad
sections). B runs the real candidate, score and autoclip stages on the moments that
`music_moments` finds in it.
"""

from __future__ import annotations

import json
import re
import subprocess
import wave

import numpy as np
import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.candidates.stage import CandidatesStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.music.mode import track_label
from publikclip_pipeline.music.moments import music_moments
from publikclip_pipeline.render import ffmpeg_bin
from publikclip_pipeline.scoring.stage import ScoreStage

DOT = "·"
MAX_LABEL = 48


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    yield


# ---------------------------------------------------------------------------
# A. track_label
# ---------------------------------------------------------------------------

NOVA_TITLE = "Nova Wolf Music Clipping | Music Video | $2.5 CPM"
NOVA_BRIEF = "Make clips of Nova Wolf's Set Me Free music video and get paid $2.5 per 1k views."

# (id, title, brief, expected label)
LABEL_CASES = [
    # The worked example from the spec.
    ("spec_example", NOVA_TITLE, NOVA_BRIEF, f"Nova Wolf {DOT} Set Me Free"),
    ("curly_apostrophe", NOVA_TITLE, NOVA_BRIEF.replace("'", "’"), f"Nova Wolf {DOT} Set Me Free"),
    # "<Artist>'s <Song> <kind>" with each kind word.
    ("kind_music_video", "Kid Kairo Music Clipping | $3 CPM",
     "Clip Kid Kairo's Midnight Run music video. Get paid $3 per 1k views.", f"Kid Kairo {DOT} Midnight Run"),
    ("kind_video", "Kid Kairo Music Clipping | $3 CPM",
     "Make clips of Kid Kairo's Midnight Run video and get paid $3 per 1k views.", f"Kid Kairo {DOT} Midnight Run"),
    ("kind_song", "Luna Vale Clipping Campaign | $2 CPM",
     "Post clips of Luna Vale's Glass Houses song on TikTok. Paid $2 per 1k views.", f"Luna Vale {DOT} Glass Houses"),
    ("kind_single", "Luna Vale Clipping Campaign | $2 CPM",
     "Use Luna Vale's Glass Houses single in your edits. Paid $2 per 1k views.", f"Luna Vale {DOT} Glass Houses"),
    ("kind_track", "Luna Vale Clipping Campaign | $2 CPM",
     "Create clips with Luna Vale's Glass Houses track and earn $2 per 1k views.", f"Luna Vale {DOT} Glass Houses"),
    ("kind_official_video", "Luna Vale Clipping Campaign | $2 CPM",
     "Clip Luna Vale's Glass Houses official video, paid $2 per 1k views.", f"Luna Vale {DOT} Glass Houses"),
    ("kind_in_parentheses", NOVA_TITLE,
     "Make clips of Nova Wolf's Set Me Free (Official Video) and get paid $2.5 per 1k views.",
     f"Nova Wolf {DOT} Set Me Free"),
    # Marketplace-style campaigns across genres.
    ("rap", "Lil Mercury Music Clipping Campaign | $3 CPM",
     "Clip Lil Mercury's Glass Hearts official video. Post to TikTok, Reels and Shorts. Paid $3 per 1k views.",
     f"Lil Mercury {DOT} Glass Hearts"),
    ("country", "Waylon Pike Clipping | Country | $2 CPM",
     "Use Waylon Pike's Dirt Road Hymn single for your clips. Earn $2 per 1k views.",
     f"Waylon Pike {DOT} Dirt Road Hymn"),
    ("edm", "DJ Kairo Music Clipping | $2.5 CPM",
     "Make edits of DJ Kairo's Neon Pulse track, at least 10 seconds each. $2.5 per 1k views.",
     f"DJ Kairo {DOT} Neon Pulse"),
    ("kpop_caps", "STRAY MOON Music Clipping | $4 CPM",
     "Clip STRAY MOON's Moonlight Parade music video. Paid $4 per 1k views.",
     f"STRAY MOON {DOT} Moonlight Parade"),
    ("kpop_hyphenated_name", "Han Seo-yeon Music Clipping | $4 CPM",
     "Make clips of Han Seo-yeon's Paper Lantern song and get paid $4 per 1k views.",
     f"Han Seo-yeon {DOT} Paper Lantern"),
    # Names and songs with punctuation.
    ("artist_apostrophe", "D'Angelo Stone Music Clipping | $2 CPM",
     "Make clips of D'Angelo Stone's Velvet Hours music video and earn $2 per 1k views.",
     f"D'Angelo Stone {DOT} Velvet Hours"),
    ("artist_ampersand", "Hollow & Hart Music Clipping | $2 CPM",
     "Cut clips from Hollow & Hart's Paper Wings video. Get paid $2 per 1k views.",
     f"Hollow & Hart {DOT} Paper Wings"),
    ("song_apostrophe", NOVA_TITLE,
     "Make clips of Nova Wolf's Don't Look Back music video and get paid $2.5 per 1k views.",
     f"Nova Wolf {DOT} Don't Look Back"),
    ("song_ampersand", "Dusty Boots Music Clipping | Country | $2 CPM",
     "Clip Dusty Boots's Rock & Roll Heart single. Paid $2 per 1k views.",
     f"Dusty Boots {DOT} Rock & Roll Heart"),
    ("song_remix_parentheses", "Sable Rae Music Clipping | $2.5 CPM",
     "Clip Sable Rae's Blue Hour (Remix) song and get paid $2.5 per 1k views.",
     f"Sable Rae {DOT} Blue Hour (Remix)"),
    ("song_remix_quoted", "Sable Rae Clipping | $2 CPM",
     'Use the song "Blue Hour (Remix)" for your clips, paid $2 per 1k views.',
     f"Sable Rae {DOT} Blue Hour (Remix)"),
    # Capitalization is kept exactly as written.
    ("lowercase_kept", "lil mercury Music Clipping | $2 CPM",
     "Make clips of lil mercury's glass hearts music video. Paid $2 per 1k views.",
     f"lil mercury {DOT} glass hearts"),
    # Quoted song names with an artist (artist from the title).
    ("quoted_straight_double", "Marlo Quinn Clipping Campaign",
     'Make clips of "Neon Tears" and get paid $2 per 1k views.', f"Marlo Quinn {DOT} Neon Tears"),
    ("quoted_curly_double", "Marlo Quinn Clipping Campaign",
     "Make clips of “Neon Tears” and get paid $2 per 1k views.", f"Marlo Quinn {DOT} Neon Tears"),
    ("quoted_straight_single", "Tyler Boone Music Clipping | $1.5 CPM",
     "Use the track 'Back Road Blues' in every clip. Paid $1.5 per 1k views.", f"Tyler Boone {DOT} Back Road Blues"),
    ("quoted_possessive_mix", NOVA_TITLE,
     "Make clips of Nova Wolf's \"Set Me Free\" music video and get paid $2.5 per 1k views.",
     f"Nova Wolf {DOT} Set Me Free"),
    # "<Song> by <Artist>" with the artist only in the brief.
    ("by_quoted", "Music Clipping Campaign | $2 CPM",
     'Clip "Blue Hour" by Sable Rae and get paid $2 per 1k views.', f"Sable Rae {DOT} Blue Hour"),
    ("by_quoted_curly", "Clipping Campaign | $2 CPM",
     "Clip “Blue Hour” by Sable Rae and get paid $2 per 1k views.", f"Sable Rae {DOT} Blue Hour"),
    ("by_unquoted", "Clipping Campaign | $2 CPM",
     "Blue Hour by Sable Rae. Post clips on TikTok and get paid $2 per 1k views.", f"Sable Rae {DOT} Blue Hour"),
    # Artist only in the brief (generic title).
    ("brief_only_title_generic", "Music Clipping | $2.5 CPM", NOVA_BRIEF, f"Nova Wolf {DOT} Set Me Free"),
    ("brief_only_title_empty", "", NOVA_BRIEF, f"Nova Wolf {DOT} Set Me Free"),
    ("brief_markdown_lines", "Music Clipping Campaign",
     "**Rules**\n- Clips of Nova Wolf's Set Me Free music video only\n- Min 15s\n- $2.5 per 1k views\n",
     f"Nova Wolf {DOT} Set Me Free"),
    # Artist only: the title carries the artist, the brief has no song.
    ("artist_only_music_clipping", "Dax Monroe Music Clipping | $2 CPM",
     "Post short clips on TikTok and get paid.", "Dax Monroe"),
    ("artist_only_clipping", "Dax Monroe Clipping $2.5 CPM per 1k",
     "Post short clips on TikTok and get paid $2.5 per 1k views.", "Dax Monroe"),
    ("artist_only_campaign", "Dax Monroe Campaign", "Post short clips and get paid.", "Dax Monroe"),
    ("artist_only_pipe", "Velvet Static | $1.5 CPM | Rock", "Short clips only. Get paid $1.5 per 1k views.", "Velvet Static"),
    ("artist_only_dash", "Rue Calder - Clipping Campaign", "Post clips on TikTok. Paid $2 per 1k views.", "Rue Calder"),
    ("artist_only_ampersand", "Hollow & Hart Music Clipping", "Clips on Reels. $2 per 1k views.", "Hollow & Hart"),
    ("artist_only_apostrophe", "D'Angelo Stone Campaign | $2 CPM", "Clips on Shorts, paid per 1k.", "D'Angelo Stone"),
    ("artist_only_empty_brief", "Nova Wolf Music Clipping | $2.5 CPM", "", "Nova Wolf"),
]

# Inputs that must give "": payout noise only, generic words only, or not about music.
EMPTY_CASES = [
    ("noise_title_and_brief", "Music Clipping Campaign | $2.5 CPM", "Make clips and get paid $2.5 per 1k views."),
    ("generic_clipping_campaign", "Clipping Campaign", ""),
    ("both_empty", "", ""),
    ("whitespace_only", "   ", "  \n  "),
    ("cpm_only_title", "$3 CPM", "Post 3 clips a day. $3 per 1k views."),
    ("campaign_pipe_noise", "Campaign | $2 CPM", "Paid per 1k views, minimum payout $10."),
    ("per_1k_only", "Music Clipping | per 1k", "Get paid per 1k views on every clip."),
    ("non_music_ugc", "Campaign | Whop Clippers $50 flat",
     "Film yourself unboxing the product and tag the brand. Minimum 15 seconds. Paid $50 per video."),
    ("non_music_podcast", "Clipping | Podcast Highlights $1.5 CPM",
     "Cut the best moments of our podcast and post them on Shorts. Get paid $1.5 per 1k views."),
    ("music_but_unclear", "Music Clipping | $2 CPM", "Looking for creators. Apply today."),
]


@pytest.mark.parametrize("case", LABEL_CASES, ids=[c[0] for c in LABEL_CASES])
def test_track_label_expected(case):
    _, title, brief, expected = case
    assert track_label(title, brief) == expected


@pytest.mark.parametrize("case", EMPTY_CASES, ids=[c[0] for c in EMPTY_CASES])
def test_track_label_gives_empty_when_nothing_to_name(case):
    _, title, brief = case
    label = track_label(title, brief)
    assert label == ""
    assert isinstance(label, str)


def _plain(text: str) -> str:
    """Source text with typographic quotes flattened, for the 'never invents' check."""
    return (
        text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    )


@pytest.mark.parametrize("case", LABEL_CASES, ids=[c[0] for c in LABEL_CASES])
def test_track_label_shape_and_no_invented_words(case):
    _, title, brief, _expected = case
    label = track_label(title, brief)
    assert isinstance(label, str) and label
    assert len(label) <= MAX_LABEL
    assert label == label.strip()
    assert "  " not in label and "\n" not in label
    # Payout noise never leaks into the label.
    assert not re.search(r"\$|\bcpm\b|per\s*1k|\b1k\b", label, re.I), label
    # Single middle dot with single spaces, or no dot at all.
    assert label.count(DOT) <= 1
    if DOT in label:
        left, right = label.split(f" {DOT} ")
        assert left and right and left == left.strip() and right == right.strip()
    # Never invents names: every word of the label comes from the input text.
    source = _plain(title + " " + brief)
    for word in _plain(label).replace(DOT, " ").split():
        assert word in source, f"{word!r} is not in the input"
    # Pure function: same input, same output.
    assert track_label(title, brief) == label


def test_separator_is_u00b7_with_single_spaces():
    label = track_label(NOVA_TITLE, NOVA_BRIEF)
    assert label.count("·") == 1
    assert label == "Nova Wolf · Set Me Free"
    assert " - " not in label and "|" not in label and "•" not in label


def test_label_never_contains_a_dash_character_of_any_kind():
    dashes = (chr(0x2014), chr(0x2013))
    for _, title, brief, _ in LABEL_CASES:
        label = track_label(title, brief)
        assert not any(d in label for d in dashes)


def test_unclear_input_never_invents_a_name():
    """Text with no artist and no song anywhere gives "" even when it is long and wordy."""
    brief = (
        "We are looking for talented editors to make short vertical clips. Post them on TikTok, "
        "Instagram Reels and YouTube Shorts. Keep every clip under 60 seconds. Payouts are weekly, "
        "$2.5 per 1k views, minimum payout $20. Tag the page in your bio."
    )
    assert track_label("Clipping Campaign | $2.5 CPM", brief) == ""
    assert track_label("", brief) == ""


# ---- length rule ----------------------------------------------------------

SONG_36 = "Midnight Rain On Everlasting Streets"
SONG_37 = "Midnight Rains On Everlasting Streets"


def test_song_fixtures_have_the_intended_lengths():
    assert len(SONG_36) == 36 and len(SONG_37) == 37


def test_label_of_exactly_48_characters_keeps_the_song():
    label = track_label("Nova Wolf Music Clipping | $2 CPM", f"Make clips of Nova Wolf's {SONG_36} music video.")
    assert label == f"Nova Wolf {DOT} {SONG_36}"
    assert len(label) == 48


def test_label_of_49_characters_drops_the_song_first():
    label = track_label("Nova Wolf Music Clipping | $2 CPM", f"Make clips of Nova Wolf's {SONG_37} music video.")
    assert label == "Nova Wolf"


def test_long_quoted_song_drops_first_and_artist_stays():
    song = "The Very Long Ballad Of Everlasting Moonlight And Rain"
    label = track_label("Waylon Pike Music Clipping | $2 CPM", f'Use "{song}" in your clips.')
    assert label == "Waylon Pike"
    assert len(label) <= MAX_LABEL


def test_long_artist_with_short_song_drops_the_song():
    title = "Alexander Montgomery-Wellington Music Clipping | $2 CPM"
    artist = "Alexander Montgomery-Wellington"
    label = track_label(title, f"Make clips of {artist}'s {SONG_36} music video.")
    # The combined label would be 70 characters, the artist alone is 31: the song goes first.
    assert len(f"{artist} {DOT} {SONG_36}") > MAX_LABEL
    assert len(artist) <= MAX_LABEL
    assert label == artist
    assert len(label) == 31


def test_artist_that_alone_exceeds_the_limit_gives_no_label_or_a_capped_one():
    artist = "The Incredibly Long Named Orchestra Of Eastern Lights And Thunder"
    assert len(artist) > MAX_LABEL
    label = track_label(f"{artist} Music Clipping | $2 CPM", f"Make clips of {artist}'s Set Me Free music video.")
    # The spec does not say how an over-long artist is handled: no label ("") or a label within
    # the limit are both fine, but the song never appears.
    assert label == "" or len(label) <= MAX_LABEL
    assert DOT not in label
    assert "Set Me Free" not in label


@pytest.mark.parametrize("n", [1, 5, 20, 36, 37, 60])
def test_label_never_exceeds_48_for_any_song_length(n):
    song = " ".join(["Everlasting"] * max(1, n // 12))[: max(2, n)].strip() or "Ab"
    label = track_label("Nova Wolf Music Clipping | $2 CPM", f'Clip "{song}" now, paid $2 per 1k.')
    assert len(label) <= MAX_LABEL


# ---------------------------------------------------------------------------
# synthetic music (no speech) for B and C
# ---------------------------------------------------------------------------

SR = 16000  # the ASR stage's sample rate
CHORD_HZ = (220.0, 277.18, 329.63)
HARMONIC_HZ = (220.0, 440.0, 880.0, 1320.0)


def make_track(total_s: float, sections, seed: int = 0) -> np.ndarray:
    """Quiet chord bed (about -40 dBFS) plus loud sections of kick, hi-hat and pad."""
    rng = np.random.default_rng(seed)
    n = int(total_s * SR)
    t = np.arange(n) / SR
    track = sum(0.008 * np.sin(2 * np.pi * f * t) for f in CHORD_HZ) + 0.001 * rng.standard_normal(n)
    kick_t = np.arange(int(0.3 * SR)) / SR
    phase = 2 * np.pi * np.cumsum(45.0 + 15.0 * np.exp(-kick_t / 0.03)) / SR
    kick = 0.5 * np.sin(phase) * np.exp(-kick_t / 0.08)
    hat_t = np.arange(int(0.08 * SR)) / SR
    step = int(0.5 * SR)
    for start, end, intensity in sections:
        s = int(round(start * SR))
        length = int((end - start) * SR)
        layer = np.zeros(length)
        k = 0
        while k * step < length:
            a = k * step
            e = min(length, a + kick.size)
            layer[a:e] += kick[: e - a]
            h = a + step // 2
            if h < length:
                e = min(length, h + hat_t.size)
                hat = 0.1 * rng.standard_normal(hat_t.size) * np.exp(-hat_t / 0.02)
                layer[h:e] += hat[: e - h]
            k += 1
        lt = np.arange(length) / SR
        layer += sum(0.08 * np.sin(2 * np.pi * f * lt) for f in HARMONIC_HZ)
        track[s : s + length] += intensity * layer[: track.size - s]
    assert np.max(np.abs(track)) <= 1.0
    return track


def write_wav(path, samples: np.ndarray) -> None:
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())


class _Ctx(queue._StageScopedContext):  # noqa: SLF001
    pass


def run_music_stages(audio: np.ndarray, autoclip_opts: dict, media_path: str = "song.mp4",
                     width: int = 1280, height: int = 720, ingest_title: str = "final_mix_v2.mp4") -> dict:
    """Run the real music-mode path: music_moments (the ASR music result) -> candidates -> score
    -> autoclip. Returns the priors dict, `autoclip` holding the plan."""
    duration = audio.size / SR
    # HS1: the track-card layer is opt-in.
    settings = config.Settings(profile="autoclip", autoclip={"info_card": True, **autoclip_opts})
    job = queue.create_job("file", media_path, json.dumps(settings.to_json()))
    moments = music_moments(audio, SR)
    assert moments, "the synthetic song must produce music moments"

    frame = int(0.1 * SR)
    usable = (audio.size // frame) * frame
    rms = np.sqrt(np.mean(audio[:usable].reshape(-1, frame) ** 2, axis=1))
    curves = {"rms": rms.round(6).tolist(), "grid_sec": 0.1, "arousal": rms.round(6).tolist(),
              "arousal_grid_sec": 0.1}
    curves_path = job.dir / "curves.json"
    curves_path.write_text(json.dumps(curves))

    prior = {
        "ingest": {
            "media_path": media_path,
            "title": ingest_title,
            "probe": {"duration_sec": duration, "width": width, "height": height},
        },
        "asr": {"mode": "music", "segments": [], "word_count": 0,
                "music_moments": [{"start": a, "end": b, "score": s} for a, b, s in moments]},
        "diarize": {"segments": []},
        "events": {"timeline": [], "curves_path": str(curves_path)},
    }
    for stage, key in ((CandidatesStage(), "candidates"), (ScoreStage(), "score"), (AutoclipStage(), "autoclip")):
        ctx = _Ctx(job=job, settings=settings, progress=lambda *a, **k: None, stage_name=stage.name, prior=prior)
        prior[key] = stage.run(ctx)
    prior["_job"] = job
    prior["_settings"] = settings
    return prior


@pytest.fixture(scope="module")
def song80():
    """80 s of music without speech: a medium section and a louder one, so several clips result."""
    return make_track(80.0, [(8.0, 36.0, 0.4), (46.0, 76.0, 1.0)], seed=7)


def _plan_units(prior: dict) -> list[dict]:
    plan = prior["autoclip"]
    return [plan["units"][str(i)] for i in plan["order"]]


def _track_cards(unit: dict) -> list[dict]:
    return [l for l in unit["layers"] if l.get("role") == "track_card"]


# ---------------------------------------------------------------------------
# B. layers on every music clip
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title,brief,label",
    [
        (NOVA_TITLE, NOVA_BRIEF, f"Nova Wolf {DOT} Set Me Free"),
        ("Dax Monroe Music Clipping | $2 CPM", "Post short clips on TikTok and get paid.", "Dax Monroe"),
        ("Hollow & Hart Music Clipping | $2 CPM",
         "Cut clips from Hollow & Hart's Paper Wings video. Get paid $2 per 1k views.",
         f"Hollow & Hart {DOT} Paper Wings"),
    ],
    ids=["artist_and_song", "artist_only", "ampersand"],
)
def test_every_music_clip_carries_the_track_card_layer(song80, title, brief, label):
    prior = run_music_stages(song80, {"title": title, "brief_text": brief})
    assert prior["autoclip"]["mode"] == "music"
    units = _plan_units(prior)
    assert len(units) >= 2, "need several clips for 'every clip' to mean something"
    for unit in units:
        cards = _track_cards(unit)
        assert len(cards) == 1, unit["layers"]
        card = cards[0]
        assert card == {
            "type": "card", "start_s": 0.0, "end_s": card["end_s"], "text": label,
            "adds_info": True, "role": "track_card",
        }
        assert card["end_s"] == pytest.approx(unit["duration"], abs=0.011)
        assert isinstance(card["start_s"], float)
        # Hook text layers (headline or hook overlay) never add information.
        for l in unit["layers"]:
            if l.get("role") in ("headline", "hook_overlay"):
                assert l["adds_info"] is False
        # At least one layer adds information, so the originality evidence is not empty.
        assert any(l["adds_info"] for l in unit["layers"])


def test_track_card_label_equals_track_label_of_the_options(song80):
    prior = run_music_stages(song80, {"title": NOVA_TITLE, "brief_text": NOVA_BRIEF})
    expected = track_label(NOVA_TITLE, NOVA_BRIEF)
    assert expected == f"Nova Wolf {DOT} Set Me Free"
    for unit in _plan_units(prior):
        assert _track_cards(unit)[0]["text"] == expected


def test_label_comes_from_the_brief_when_the_title_option_is_empty(song80):
    prior = run_music_stages(song80, {"title": "", "brief_text": NOVA_BRIEF})
    for unit in _plan_units(prior):
        assert _track_cards(unit)[0]["text"] == f"Nova Wolf {DOT} Set Me Free"


def test_track_card_stays_when_the_hook_overlay_is_off(song80):
    prior = run_music_stages(song80, {"title": NOVA_TITLE, "brief_text": NOVA_BRIEF, "hook_overlay": False})
    for unit in _plan_units(prior):
        assert len(_track_cards(unit)) == 1
        assert any(l["adds_info"] for l in unit["layers"])


@pytest.mark.parametrize(
    "title,brief",
    [
        ("Music Clipping Campaign | $2.5 CPM", "Make clips and get paid $2.5 per 1k views."),
        ("", ""),
        ("Campaign | Whop Clippers $50 flat", "Film yourself unboxing the product. Paid $50 per video."),
    ],
    ids=["noise_only", "no_options", "non_music"],
)
def test_empty_label_leaves_music_clips_unchanged(song80, title, brief):
    assert track_label(title, brief) == ""
    prior = run_music_stages(song80, {"title": title, "brief_text": brief})
    units = _plan_units(prior)
    assert len(units) >= 2
    for unit in units:
        assert not _track_cards(unit)
        # No label, so no layer that adds information and no card layer at all.
        assert all(l["adds_info"] is False for l in unit["layers"])
        assert not any(l["type"] == "card" for l in unit["layers"])


def test_adding_a_label_adds_only_the_track_card_layer(song80):
    plain = run_music_stages(song80, {"title": "Music Clipping Campaign | $2.5 CPM", "brief_text": ""})
    named = run_music_stages(song80, {"title": NOVA_TITLE, "brief_text": NOVA_BRIEF})
    assert plain["autoclip"]["order"] == named["autoclip"]["order"]
    for a, b in zip(_plan_units(plain), _plan_units(named)):
        assert (a["start"], a["end"], a["duration"]) == (b["start"], b["end"], b["duration"])
        # The hook wording may use the label, but the set of layers differs by the track card only.
        assert [(l["type"], l.get("role")) for l in b["layers"] if l.get("role") != "track_card"] == [
            (l["type"], l.get("role")) for l in a["layers"]
        ]
        assert len(_track_cards(b)) == 1 and not _track_cards(a)


# ---------------------------------------------------------------------------
# C. the label is burned into the video
# ---------------------------------------------------------------------------

FPS = 25
OUT_W, OUT_H = 1080, 1920
TOP_FRACTION, BOTTOM_FRACTION = 0.08, 0.20
DIFF_THRESHOLD = 40  # luma levels; the source is a flat colour so encoder noise stays far below
MIN_LABEL_PIXELS = 400


def _extract_gray(video, t: float) -> np.ndarray:
    proc = subprocess.run(
        [ffmpeg_bin.ffmpeg(), "-v", "error", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        capture_output=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-400:]
    frame = np.frombuffer(proc.stdout, dtype=np.uint8)
    assert frame.size == OUT_W * OUT_H, "expected one 1080x1920 frame"
    return frame.reshape(OUT_H, OUT_W).astype(np.int16)


def _bbox(mask: np.ndarray):
    rows, cols = np.where(mask)
    if rows.size == 0:
        return None
    return int(rows.min()), int(rows.max()), int(cols.min()), int(cols.max())


def _intersects(a, b) -> bool:
    return not (a[1] < b[0] or b[1] < a[0] or a[3] < b[2] or b[3] < a[2])


def _render_variant(audio, media, autoclip_opts):
    """Plan with the real stages, then render the first clip through the autoclip render path."""
    from publikclip_pipeline.autoclip_profile.render import run_render

    prior = run_music_stages(audio, {**autoclip_opts, "max_clips": 1, "min_length_s": 10.0}, media_path=str(media))
    unit = _plan_units(prior)[0]
    job = prior["_job"]
    n = int(unit["duration"] * FPS) + FPS
    crop_w = 720 * 9 / 16
    traj = {"fps": FPS, "frames": [[(1280 - crop_w) / 2, 0.0, crop_w, 720.0]] * n, "cuts": [], "punches": []}
    traj_path = job.dir / "traj.json"
    traj_path.write_text(json.dumps(traj))
    prior["camera"] = {"trajectories": {str(unit["index"]): str(traj_path)}}
    ctx = _Ctx(job=job, settings=prior["_settings"], progress=lambda *a, **k: None, stage_name="render", prior=prior)
    result = run_render(ctx)
    outputs = [o for o in result["outputs"] if not o["excluded"]]
    assert outputs, result
    return {"unit": unit, "output": outputs[0], "video": outputs[0]["path"], "duration": outputs[0]["duration"]}


@pytest.fixture(scope="module")
def rendered(tmp_path_factory):
    if not ffmpeg_bin.supports_captions():
        pytest.skip("needs an ffmpeg with the subtitles filter (fetched by the product on first run)")
    home = tmp_path_factory.mktemp("home")
    mp = pytest.MonkeyPatch()
    mp.setenv("PUBLIKCLIP_HOME", str(home))
    try:
        audio = make_track(30.0, [(4.0, 28.0, 1.0)], seed=3)
        src = tmp_path_factory.mktemp("src")
        wav = src / "song.wav"
        write_wav(wav, audio)
        media = src / "song.mp4"
        subprocess.run(
            [ffmpeg_bin.ffmpeg(), "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x303030:s=1280x720:r=25:d=30",
             "-i", str(wav), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
             "-shortest", str(media)],
            check=True, timeout=300,
        )
        with_label = {"title": NOVA_TITLE, "brief_text": NOVA_BRIEF}
        no_label = {"title": "Music Clipping Campaign | $2.5 CPM", "brief_text": "Get paid $2.5 per 1k views."}
        variants = {
            "label_hook": _render_variant(audio, media, with_label),
            "hook": _render_variant(audio, media, no_label),
            "label": _render_variant(audio, media, {**with_label, "hook_overlay": False}),
            "bare": _render_variant(audio, media, {**no_label, "hook_overlay": False}),
        }
    finally:
        mp.undo()
    # The four renders must cut the same stretch of the song, or the pixel comparison means nothing.
    starts = {k: v["unit"]["start"] for k, v in variants.items()}
    assert len(set(starts.values())) == 1, starts
    return variants


def _sample_times(duration: float) -> list[float]:
    return [0.5, 1.2, 3.0, duration / 2, duration - 0.8]


def test_render_outputs_report_the_track_card_layer(rendered):
    out = rendered["label_hook"]["output"]
    cards = [l for l in out["layers"] if l.get("role") == "track_card"]
    assert len(cards) == 1 and cards[0]["adds_info"] is True
    assert cards[0]["text"] == f"Nova Wolf {DOT} Set Me Free"
    assert cards[0]["start_s"] == 0.0
    assert cards[0]["end_s"] == pytest.approx(out["duration"], abs=1.0)
    assert any(l["adds_info"] for l in out["evidence"]["layers"])
    plain = rendered["hook"]["output"]
    assert not [l for l in plain["layers"] if l.get("role") == "track_card"]


def test_label_pixels_are_burned_for_the_whole_clip(rendered):
    label, bare = rendered["label"], rendered["bare"]
    for t in _sample_times(label["duration"]):
        diff = np.abs(_extract_gray(label["video"], t) - _extract_gray(bare["video"], t)) > DIFF_THRESHOLD
        assert int(diff.sum()) >= MIN_LABEL_PIXELS, f"no label visible at t={t:.2f}s ({int(diff.sum())} px)"


def _label_band(rendered) -> tuple[int, int, int, int]:
    """Where the label sits: bounding box of its pixels in the render that has only the label."""
    label, bare = rendered["label"], rendered["bare"]
    box = _bbox(np.abs(_extract_gray(label["video"], 3.0) - _extract_gray(bare["video"], 3.0)) > DIFF_THRESHOLD)
    assert box is not None, "no label found in the label-only render"
    return box


def test_without_a_label_no_label_pixels_are_drawn(rendered):
    """Compare by the label band only: the clip with a headline but no label draws nothing there."""
    r0, r1, c0, c1 = _label_band(rendered)
    plain, bare = rendered["hook"], rendered["bare"]
    for t in _sample_times(plain["duration"]):
        diff = np.abs(_extract_gray(plain["video"], t) - _extract_gray(bare["video"], t)) > DIFF_THRESHOLD
        assert int(diff[r0 : r1 + 1, c0 : c1 + 1].sum()) < 50, f"label-like pixels without a label at t={t:.2f}s"
    # And with nothing but the song, the frame carries no text at all.
    label_free = rendered["bare"]
    flat = _extract_gray(label_free["video"], 3.0)
    assert int((np.abs(flat - np.median(flat)) > DIFF_THRESHOLD).sum()) < 50


def test_label_sits_inside_the_safe_area(rendered):
    label, bare = rendered["label"], rendered["bare"]
    top, bottom = int(OUT_H * TOP_FRACTION), int(OUT_H * (1.0 - BOTTOM_FRACTION))
    for t in _sample_times(label["duration"]):
        diff = np.abs(_extract_gray(label["video"], t) - _extract_gray(bare["video"], t)) > DIFF_THRESHOLD
        box = _bbox(diff)
        assert box is not None, f"no label at t={t:.2f}s"
        r0, r1, c0, c1 = box
        assert r0 >= top, f"label reaches into the top 8% (row {r0} < {top}) at t={t:.2f}s"
        assert r1 < bottom, f"label reaches into the bottom 20% (row {r1} >= {bottom}) at t={t:.2f}s"
        assert c0 >= 0 and c1 < OUT_W


def _dilate(mask: np.ndarray, px: int = 6) -> np.ndarray:
    out = mask.copy()
    for dy in range(-px, px + 1):
        for dx in range(-px, px + 1):
            out |= np.roll(np.roll(mask, dy, axis=0), dx, axis=1)
    return out


# Upper band above the lower caption and TS7 beat-timed cue region (~rows 1350-1500).
HEADLINE_MAX_ROW = int(OUT_H * 0.65)


def _flat_text_mask(frame: np.ndarray) -> np.ndarray:
    """Pixels drawn onto the flat-colour synthetic source (avoids cues from another variant)."""
    return np.abs(frame - int(np.median(frame))) > DIFF_THRESHOLD


def test_label_does_not_overlap_the_headline_text(rendered):
    """The source is a flat colour, so every text pixel differs from it. The headline's box is
    what is left in the upper band of the full render after removing the label's own pixels
    (found in the label-only render), ignoring lower-screen TS7 beat-timed cues."""
    label_box = _label_band(rendered)
    label_only_t = 3.0
    label_mask = np.abs(
        _extract_gray(rendered["label"]["video"], label_only_t) - _extract_gray(rendered["bare"]["video"], label_only_t)
    ) > DIFF_THRESHOLD
    for t in _sample_times(rendered["label_hook"]["duration"]):
        full = _extract_gray(rendered["label_hook"]["video"], t)
        text = _flat_text_mask(full)
        headline = text & ~_dilate(label_mask)
        headline[HEADLINE_MAX_ROW:, :] = False
        headline_box = _bbox(headline)
        assert headline_box is not None, f"test setup: the headline must be visible at t={t:.2f}s"
        assert not _intersects(label_box, headline_box), (t, label_box, headline_box)
        # The same holds against the headline of a render that has no label at all.
        alone = _flat_text_mask(_extract_gray(rendered["hook"]["video"], t))
        alone[HEADLINE_MAX_ROW:, :] = False
        alone_box = _bbox(alone)
        assert alone_box is not None
        assert not _intersects(label_box, alone_box), (t, label_box, alone_box)
        # The label is still fully drawn when the headline is there.
        r0, r1, c0, c1 = label_box
        assert int(text[r0 : r1 + 1, c0 : c1 + 1].sum()) >= MIN_LABEL_PIXELS
