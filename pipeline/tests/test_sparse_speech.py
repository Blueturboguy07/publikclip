"""Sparse speech takes the no-dialogue (music) path: example tests SP1 to SP7.

Written from ROUND-SPEC.md and the public contract only.

Real cases behind the rules:

* Gameplay footage with 19 in-game voice-line words over 4 minutes: more
  than MIN_SPEECH_WORDS, so the job took the speech path, no candidate had a
  scoreable transcript and the job failed. It must count as "sparse_speech".
* A song with 6 stray words ("yeah", "uh", ...): "no_speech" as before.
* A 2 minute talk clip with 300 words (150 wpm): ordinary speech, no change.
* A 12 word, 20 second clip (36 wpm): ordinary speech, no change.
* Zero, negative, infinite and NaN durations: only the word count decides.

The pure rules (SP2, SP3 and the decision half of SP1) are tested on
``publikclip_pipeline.music.mode``. The stage is driven at the seam the
existing ASR tests use (a fake ``whisperx`` and a real ingest wav). That seam
runs the default profile, so only the "nothing changes when the fallback is
not music" half of SP1, SP5 and SP7 can be observed there.
"""

from __future__ import annotations

import importlib
import importlib.machinery
import json
import math
import sys
import types
import wave

import numpy as np
import pytest

from publikclip_pipeline.music import moments as moments_mod

from publikclip_pipeline import config, sysinfo
from publikclip_pipeline.asr import stage as asr_stage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.music import mode

INF = float("inf")
NAN = float("nan")


# ----------------------------------------------------------------- pure rules


def test_SP3_constants_are_the_contract():
    assert mode.MIN_SPEECH_WORDS == 10
    assert mode.SPARSE_WORDS_PER_MINUTE == 20.0


def test_SP3_gameplay_19_words_over_4_minutes_is_sparse_speech():
    assert mode.no_dialogue_reason(19, 240.0) == "sparse_speech"
    assert mode.speech_rate(19, 240.0) == pytest.approx(4.75)


def test_SP3_song_with_6_stray_words_is_no_speech():
    assert mode.no_dialogue_reason(6, 200.0) == "no_speech"
    assert mode.no_dialogue_reason(0, 200.0) == "no_speech"


def test_SP3_two_minute_talk_with_300_words_is_speech():
    assert mode.speech_rate(300, 120.0) == pytest.approx(150.0)
    assert mode.no_dialogue_reason(300, 120.0) is None


def test_SP3_twelve_words_in_twenty_seconds_is_speech():
    assert mode.speech_rate(12, 20.0) == pytest.approx(36.0)
    assert mode.no_dialogue_reason(12, 20.0) is None


@pytest.mark.parametrize("duration", [0.5, 1.0, 30.0, 240.0, 3600.0, 0.0, -5.0, INF, NAN])
def test_SP3_nine_words_is_no_speech_at_any_duration(duration):
    assert mode.no_dialogue_reason(9, duration) == "no_speech"


def test_SP3_ten_words_at_exactly_twenty_per_minute_is_speech():
    assert mode.speech_rate(10, 30.0) == 20.0
    assert mode.no_dialogue_reason(10, 30.0) is None


def test_SP3_ten_words_just_over_the_line_is_sparse():
    assert mode.no_dialogue_reason(10, 30.001) == "sparse_speech"
    assert mode.no_dialogue_reason(10, 29.999) is None


def test_SP3_the_rate_line_for_larger_counts():
    # 3 seconds per word is exactly 20 wpm, whatever the count.
    for words in (10, 11, 19, 20, 33, 40, 57):
        assert mode.no_dialogue_reason(words, 3.0 * words) is None, words
        assert mode.no_dialogue_reason(words, 3.0 * words + 1.0) == "sparse_speech", words
        assert mode.no_dialogue_reason(words, 3.0 * words - 1.0) is None, words


@pytest.mark.parametrize("duration", [0.0, -1.0, -240.0, -INF, INF, NAN])
def test_SP3_degenerate_duration_never_gives_sparse_speech(duration):
    # Plenty of words: only the word-count rule applies, so None.
    assert mode.no_dialogue_reason(19, duration) is None
    assert mode.no_dialogue_reason(300, duration) is None
    # Few words: still no_speech.
    assert mode.no_dialogue_reason(3, duration) == "no_speech"
    assert mode.no_dialogue_reason(0, duration) == "no_speech"


@pytest.mark.parametrize("words,duration", [(19, 0.0), (19, -1.0), (19, -240.0), (0, 240.0), (-3, 240.0), (0, 0.0)])
def test_SP3_speech_rate_is_zero_without_words_or_time(words, duration):
    assert mode.speech_rate(words, duration) == 0.0


def test_SP3_speech_rate_is_words_per_minute():
    assert mode.speech_rate(30, 60.0) == pytest.approx(30.0)
    assert mode.speech_rate(1, 3.0) == pytest.approx(20.0)
    assert mode.speech_rate(45, 90.0) == pytest.approx(30.0)


def test_SP2_more_words_never_flips_sparse_back_for_fixed_duration():
    d = 240.0
    seen_none = False
    for words in range(0, 200):
        reason = mode.no_dialogue_reason(words, d)
        if reason is None:
            seen_none = True
        else:
            assert not seen_none, f"w={words} is {reason} after a smaller count was not"
    assert seen_none


def test_SP2_longer_footage_never_flips_sparse_back_for_fixed_words():
    for words in (10, 19, 40):
        seen_sparse = False
        for tenths in range(1, 6000):
            reason = mode.no_dialogue_reason(words, tenths / 10.0)
            if reason is not None:
                seen_sparse = True
            else:
                assert not seen_sparse, f"w={words} d={tenths / 10.0}"
        assert seen_sparse


# ------------------------------------------------- the stage, default profile

GIB = sysinfo.GIB


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PUBLIKCLIP_ASR_MODEL", raising=False)
    monkeypatch.delenv("PUBLIKCLIP_MEM_AVAILABLE_MB", raising=False)


def _quiet_wav(path, seconds: float) -> None:
    n = int(asr_stage.SAMPLE_RATE * seconds)
    samples = (np.sin(2 * np.pi * 220 * np.arange(n) / asr_stage.SAMPLE_RATE) * 3000).astype(np.int16)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(asr_stage.SAMPLE_RATE)
        wav.writeframes(samples.tobytes())


def _fake_torch():
    """Minimal torch stand-in matching what vendor/silero_vad/utils_vad.py uses."""
    mod = types.ModuleType("torch")
    mod.__spec__ = importlib.machinery.ModuleSpec("torch", None)
    mod.device = lambda name: name
    mod.Tensor = object
    mod.no_grad = lambda: (lambda fn: fn)
    mod.jit = types.SimpleNamespace(
        load=lambda path, map_location=None: types.SimpleNamespace(eval=lambda: None)
    )
    return mod


def _fake_whisperx(word_count: int, seconds: float):
    """A whisperx that 'hears' exactly ``word_count`` words, followed by silence."""
    words = [f"w{i}" for i in range(word_count)]
    mod = types.ModuleType("whisperx")
    mod.__path__ = []

    # HS18: spread the words across the file in short voiced spans so sparse lines stay sparse.
    def _spans(limit: float) -> list[tuple[float, float]]:
        if word_count <= 0:
            return []
        step = max(limit, 0.25) / word_count
        dur = min(0.25, step * 0.8)
        return [(i * step, min(limit, i * step + dur)) for i in range(word_count)]

    mod.alignment = types.ModuleType("whisperx.alignment")
    mod.alignment.backtrack = lambda *args, **kwargs: None
    vads = types.ModuleType("whisperx.vads")

    class _Vad:
        def __init__(self, vad_onset: float = 0.5):
            self.vad_onset = vad_onset

    class _Silero(_Vad):
        def __call__(self, audio):
            dur = len(audio["waveform"]) / audio["sample_rate"]
            return [types.SimpleNamespace(start=a, end=b) for a, b in _spans(dur)]

    vads.Vad = _Vad
    vads.Silero = _Silero
    mod.vads = vads

    class _Model:
        def transcribe(self, audio, batch_size, progress_callback=None):
            return {
                "language": "en",
                "segments": [
                    {"start": a, "end": b, "text": words[i]}
                    for i, (a, b) in enumerate(_spans(seconds))
                ],
            }

    def load_model(name, device, compute_type, vad_method=None, vad_model=None, vad_options=None):
        assert vad_model is not None or vad_method is not None
        return _Model()

    mod.load_model = load_model
    mod.load_align_model = lambda language_code, device: (object(), {"language": language_code, "dictionary": {"[pad]": 0}})

    def align(segments, model, meta, audio, device, return_char_alignments, progress_callback=None):
        out = []
        for s in segments:
            toks = s["text"].split()
            step = (s["end"] - s["start"]) / max(len(toks), 1)
            out.append({
                "start": s["start"], "end": s["end"], "text": s["text"],
                "words": [
                    {"word": w, "start": s["start"] + i * step, "end": s["start"] + i * step + step / 2, "score": 0.9}
                    for i, w in enumerate(toks)
                ],
            })
        return {"segments": out}

    mod.align = align
    return mod


_UTILS_VAD_MOD = "publikclip_pipeline.vendor.silero_vad.utils_vad"


def _run(tmp_path, monkeypatch, word_count: int, seconds: float, settings=None):
    settings = settings if settings is not None else config.Settings()
    wx = _fake_whisperx(word_count, seconds)
    monkeypatch.setitem(sys.modules, "whisperx", wx)
    monkeypatch.setitem(sys.modules, "whisperx.vads", wx.vads)
    monkeypatch.setitem(sys.modules, "whisperx.alignment", wx.alignment)
    monkeypatch.setitem(sys.modules, "torch", _fake_torch())
    monkeypatch.setattr(sysinfo, "available_memory_bytes", lambda: 16 * GIB)
    # The models are "here already"; test_transcribe_waits.py downloads them for real.
    monkeypatch.setattr(asr_stage, "_fetch_speech_model", lambda spec, ctx: spec.name)
    monkeypatch.setattr(asr_stage, "_fetch_align_model", lambda language, ctx: None)
    media = tmp_path / "media.mp4"
    media.write_bytes(b"never opened")
    audio = tmp_path / "audio16k.wav"
    _quiet_wav(audio, seconds)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))
    messages: list[str] = []
    ctx = queue._ctx_for(  # noqa: SLF001 - same friend access as test_asr_fallback
        queue.StageContext(
            job=job,
            settings=settings,
            progress=lambda stage, fraction, message, **extra: messages.append(message),
        ),
        "asr",
        {"ingest": {"media_path": str(media), "audio_path": str(audio)}},
    )
    # An earlier test may have loaded utils_vad with the real torch. It must bind to the stand-in here,
    # and nothing of this one may stay behind for later tests.
    package = importlib.import_module(_UTILS_VAD_MOD.rpartition(".")[0])
    loaded = sys.modules.pop(_UTILS_VAD_MOD, None)
    bound = package.__dict__.pop("utils_vad", None)
    try:
        return asr_stage.AsrStage().run(ctx), messages
    finally:
        sys.modules.pop(_UTILS_VAD_MOD, None)
        package.__dict__.pop("utils_vad", None)
        if loaded is not None:
            sys.modules[_UTILS_VAD_MOD] = loaded
        if bound is not None:
            package.utils_vad = bound


# (words heard, seconds of audio): every case here is below the rate line or
# below the word floor, i.e. exactly where music mode would be taken for a
# music-fallback job. A default-profile job must not change.
NOT_SPEECH_LIKE = [
    pytest.param(19, 240.0, id="gameplay_19_words_4_min"),
    pytest.param(6, 90.0, id="song_6_stray_words"),
    pytest.param(0, 60.0, id="no_words_at_all"),
]


@pytest.mark.parametrize("words,seconds", NOT_SPEECH_LIKE)
def test_SP1_default_profile_never_takes_the_music_path(tmp_path, monkeypatch, words, seconds):
    if words == 0:
        # Existing behaviour for a default job with no words: the stage's own
        # error, not a silent music hand-off.
        with pytest.raises(queue.StageError, match="No speech was found"):
            _run(tmp_path, monkeypatch, words, seconds)
        return
    out, messages = _run(tmp_path, monkeypatch, words, seconds)
    assert out["word_count"] == words
    assert out.get("mode") != "music"
    assert "mode_reason" not in out
    assert "words_per_minute" not in out
    assert not any("too little dialogue" in m for m in messages)


def test_SP5_ordinary_speech_output_has_no_mode_reason(tmp_path, monkeypatch):
    out, messages = _run(tmp_path, monkeypatch, 300, 120.0)
    assert out["word_count"] == 300
    assert out.get("mode") != "music"
    assert "mode_reason" not in out
    assert "words_per_minute" not in out
    assert not any("too little dialogue" in m for m in messages)
    assert not any("No dialogue found" in m for m in messages)


def test_SP5_twelve_words_in_twenty_seconds_stays_on_the_speech_path(tmp_path, monkeypatch):
    out, _ = _run(tmp_path, monkeypatch, 12, 20.0)
    assert out["word_count"] == 12
    assert out.get("mode") != "music"
    assert "mode_reason" not in out


def test_SP7_existing_output_keys_are_unchanged(tmp_path, monkeypatch):
    out, _ = _run(tmp_path, monkeypatch, 300, 120.0)
    expected = {
        "model", "model_fallback", "model_reason", "memory_failures",
        "memory_available_gb", "word_count",
    }
    assert expected <= set(out), expected - set(out)
    assert out["model"] == "large-v3-turbo"
    assert out["model_fallback"] is False
    assert out["model_reason"] is None
    assert out["memory_failures"] == []


def test_SP7_normal_rate_output_is_repeatable(tmp_path, monkeypatch):
    """Same words, same audio length: same stage output (timings aside)."""
    first, _ = _run(tmp_path, monkeypatch, 300, 120.0)
    second_dir = tmp_path / "again"
    second_dir.mkdir()
    second, _ = _run(second_dir, monkeypatch, 300, 120.0)
    for out in (first, second):
        out.pop("benchmark", None)  # wall-clock timings
    assert json.dumps(first, sort_keys=True, default=str) == json.dumps(second, sort_keys=True, default=str)


# ------------------------------------------------ the stage, music fallback

MOMENTS = [(5.0, 20.0, 0.8), (30.0, 45.0, 0.5)]


class _Moments:
    """Stands in for music_moments: records every call, returns a fixed list."""

    def __init__(self, result):
        self.result = result
        self.calls: list[tuple[int, int]] = []

    def __call__(self, audio, sample_rate, *args, **kwargs):
        self.calls.append((len(audio), sample_rate))
        return list(self.result)


@pytest.fixture
def moments(monkeypatch):
    fake = _Moments(MOMENTS)
    monkeypatch.setattr(moments_mod, "music_moments", fake)
    return fake


def _oracle(words: int, seconds: float):
    if words < 10:
        return "no_speech"
    if seconds > 0 and 60.0 * words / seconds < 20.0:
        return "sparse_speech"
    return None


MUSIC_EXPLICIT = lambda: config.Settings(autoclip={"no_speech_fallback": "music"})  # noqa: E731
AUTOCLIP_ABSENT = lambda: config.Settings(profile="autoclip", autoclip={})  # noqa: E731
AUTOCLIP_EXPLICIT = lambda: config.Settings(profile="autoclip", autoclip={"no_speech_fallback": "music"})  # noqa: E731
FALLBACK_ON = [
    pytest.param(MUSIC_EXPLICIT, id="explicit_music"),
    pytest.param(AUTOCLIP_ABSENT, id="autoclip_profile_key_absent"),
    pytest.param(AUTOCLIP_EXPLICIT, id="autoclip_profile_explicit"),
]
FALLBACK_OFF = [
    pytest.param(lambda: config.Settings(), id="default_profile"),
    pytest.param(lambda: config.Settings(profile="autoclip", autoclip={"no_speech_fallback": None}), id="autoclip_none"),
    pytest.param(lambda: config.Settings(profile="autoclip", autoclip={"no_speech_fallback": ""}), id="autoclip_empty"),
]

# (words, seconds): the real-life cases, durations kept as short as they allow.
CASES = [
    pytest.param(19, 240.0, id="gameplay_19_words_4_min"),
    pytest.param(6, 30.0, id="song_6_stray_words"),
    pytest.param(120, 60.0, id="talk_120_wpm"),
    pytest.param(12, 20.0, id="twelve_words_20_s"),
    pytest.param(0, 20.0, id="silence_no_words"),
]


@pytest.mark.parametrize("make", FALLBACK_ON)
def test_the_public_reader_sees_a_music_fallback(make):
    assert mode.fallback_for(make()) == "music"


@pytest.mark.parametrize("make", FALLBACK_OFF)
def test_the_public_reader_sees_no_fallback(make):
    assert mode.fallback_for(make()) != "music"


@pytest.mark.parametrize("make", FALLBACK_ON)
@pytest.mark.parametrize("words,seconds", CASES)
def test_SP1_music_moments_tried_exactly_when_there_is_no_dialogue(tmp_path, monkeypatch, moments, make, words, seconds):
    out, _ = _run(tmp_path, monkeypatch, words, seconds, make())
    want = _oracle(words, seconds)
    assert bool(moments.calls) == (want is not None), (words, seconds, want)
    if want is not None:
        assert len(moments.calls) == 1
        samples, rate = moments.calls[0]
        assert rate == asr_stage.SAMPLE_RATE
        assert samples / rate == pytest.approx(seconds, abs=0.01)  # duration = len(audio) / SAMPLE_RATE
        assert out["mode"] == "music"
    else:
        assert out.get("mode") != "music"
        assert "mode_reason" not in out


@pytest.mark.parametrize("make", FALLBACK_OFF)
@pytest.mark.parametrize("words,seconds", [(19, 240.0), (6, 30.0), (12, 20.0)])
def test_SP1_music_moments_never_tried_when_the_fallback_is_off(tmp_path, monkeypatch, moments, make, words, seconds):
    out, messages = _run(tmp_path, monkeypatch, words, seconds, make())
    assert moments.calls == []
    assert out.get("mode") != "music"
    assert "mode_reason" not in out and "words_per_minute" not in out
    assert not any("too little dialogue" in m for m in messages)


def test_SP1_zero_words_with_the_fallback_off_is_still_the_stage_error(tmp_path, monkeypatch, moments):
    with pytest.raises(queue.StageError, match="No speech was found"):
        _run(tmp_path, monkeypatch, 0, 20.0, config.Settings())
    assert moments.calls == []


# The line itself, driven through the stage: 3 seconds per word is exactly 20 wpm.
@pytest.mark.parametrize(
    "words,seconds,taken",
    [
        (9, 30.0, True),    # under the word floor at any rate
        (10, 30.0, False),  # exactly 20 wpm: speech
        (10, 31.0, True),   # just under 20 wpm: sparse
        (10, 29.0, False),
        (11, 33.0, False),  # exactly 20 wpm again
        (11, 34.0, True),
    ],
)
def test_SP1_the_boundary_through_the_stage(tmp_path, monkeypatch, moments, words, seconds, taken):
    _run(tmp_path, monkeypatch, words, seconds, MUSIC_EXPLICIT())
    assert bool(moments.calls) is taken


# ---- SP4: the music moments come back empty


@pytest.mark.parametrize("make", FALLBACK_ON)
def test_SP4_empty_moments_for_gameplay_continue_on_the_speech_path(tmp_path, monkeypatch, make):
    fake = _Moments([])
    monkeypatch.setattr(moments_mod, "music_moments", fake)
    out, _ = _run(tmp_path, monkeypatch, 19, 240.0, make())
    assert len(fake.calls) == 1  # it did look
    assert out["word_count"] == 19
    assert out.get("mode") != "music"
    assert "mode_reason" not in out
    assert "words_per_minute" not in out


def test_SP4_empty_moments_and_no_words_is_the_existing_stage_error(tmp_path, monkeypatch):
    fake = _Moments([])
    monkeypatch.setattr(moments_mod, "music_moments", fake)
    with pytest.raises(queue.StageError, match="No speech was found"):
        _run(tmp_path, monkeypatch, 0, 20.0, MUSIC_EXPLICIT())
    assert len(fake.calls) == 1


def test_SP4_empty_moments_with_a_few_words_stays_on_the_speech_path(tmp_path, monkeypatch):
    fake = _Moments([])
    monkeypatch.setattr(moments_mod, "music_moments", fake)
    out, _ = _run(tmp_path, monkeypatch, 6, 30.0, MUSIC_EXPLICIT())
    assert out["word_count"] == 6
    assert out.get("mode") != "music"
    assert "mode_reason" not in out


# ---- SP5: the taken half


@pytest.mark.parametrize(
    "words,seconds,reason,wpm",
    [
        (19, 240.0, "sparse_speech", 4.75),
        (19, 70.0, "sparse_speech", 16.29),  # 16.2857... rounded to 2 places
        (6, 30.0, "no_speech", 12.0),
        (0, 20.0, "no_speech", 0.0),
    ],
)
def test_SP5_taken_output_carries_reason_and_rate(tmp_path, monkeypatch, moments, words, seconds, reason, wpm):
    out, _ = _run(tmp_path, monkeypatch, words, seconds, MUSIC_EXPLICIT())
    assert out["mode"] == "music"
    assert out["mode_reason"] == reason
    assert out["words_per_minute"] == wpm
    assert out["word_count"] == words
    assert out["music_moments"] == [{"start": a, "end": b, "score": c} for a, b, c in MOMENTS]


def test_SP5_taken_output_keeps_the_existing_keys(tmp_path, monkeypatch, moments):
    out, _ = _run(tmp_path, monkeypatch, 6, 30.0, MUSIC_EXPLICIT())
    assert {"mode", "word_count", "segments", "music_moments"} <= set(out)


# ---- SP6: the progress messages


def test_SP6_sparse_speech_says_too_little_dialogue(tmp_path, monkeypatch, moments):
    _, messages = _run(tmp_path, monkeypatch, 19, 240.0, MUSIC_EXPLICIT())
    sparse = [m for m in messages if "too little dialogue" in m.lower()]
    assert sparse, messages
    assert any("19" in m for m in sparse), sparse  # the message names the word count
    assert not any("No dialogue found" in m for m in messages)


def test_SP6_no_speech_keeps_the_existing_no_dialogue_message(tmp_path, monkeypatch, moments):
    _, messages = _run(tmp_path, monkeypatch, 6, 30.0, MUSIC_EXPLICIT())
    assert any("No dialogue found" in m for m in messages), messages
    assert not any("too little dialogue" in m for m in messages)


# ---- boundary behaviours pinned after a mutation run (G7, G8)


def test_G7_speech_rate_of_a_not_a_number_duration_is_zero():
    # SP3: a degenerate duration never gives sparse speech
    assert mode.speech_rate(19, float("nan")) == 0.0


def test_G8_sparse_speech_message_names_words_and_minutes(tmp_path, monkeypatch, moments):
    # SP6: 19 words in 240.0 s with moments present
    _, messages = _run(tmp_path, monkeypatch, 19, 240.0, MUSIC_EXPLICIT())
    assert any("19 words in 4.0 min" in m for m in messages), messages


# ---- H1: the stage gate.  The sparse-speech rule applies only when the job's
# fallback is the music mode.  Both halves use the fake music_moments (no real
# audio analysis), so a flipped gate fails by assertion, not by a crash.


def test_H1_music_fallback_takes_sparse_speech_for_19_words_in_240_s(tmp_path, monkeypatch, moments):
    out, messages = _run(tmp_path, monkeypatch, 19, 240.0, MUSIC_EXPLICIT())
    assert len(moments.calls) == 1
    assert out["mode"] == "music"
    assert out["mode_reason"] == "sparse_speech"
    assert any("too little dialogue" in m.lower() for m in messages), messages


@pytest.mark.parametrize("make", FALLBACK_OFF)
def test_H1_without_the_music_fallback_the_same_transcript_is_ordinary_speech(
    tmp_path, monkeypatch, moments, make
):
    out, messages = _run(tmp_path, monkeypatch, 19, 240.0, make())
    assert moments.calls == [], moments.calls  # the gate keeps the music path closed
    assert out.get("mode_reason") != "sparse_speech"
    assert "mode_reason" not in out and "words_per_minute" not in out
    assert out.get("mode") != "music"
    assert out["word_count"] == 19
    assert out["segments"], out
    assert not any("too little dialogue" in m.lower() for m in messages), messages
