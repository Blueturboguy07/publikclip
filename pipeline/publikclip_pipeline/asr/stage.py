"""ASR + forced alignment via whisperX (BSD-2-Clause, pinned 3.8.6).

Word-level timestamps are the substrate for everything downstream: captions,
[laughs] tag placement, prosodic emphasis, long-pause detection, ducking,
and sentence-snapped candidate boundaries.

Model choice: large-v3-turbo int8 by default — near-parity accuracy with
large-v3 at a fraction of the compute, which is what makes local-first
viable on Apple Silicon. Hosts without the memory for it step down the
SPEECH_MODELS ladder (small, then base), chosen up front from free memory
and again on a failed allocation. Silero VAD (MIT) instead of whisperX's
bundled pyannote VAD checkpoint, whose license the research flagged as
unresolved; the Silero model ships inside the app (asr/vad.py).

The stage records wall-clock + realtime factor into its checkpoint — the M1
gate's Apple Silicon benchmark comes from real runs, not synthetic tests.
"""

from __future__ import annotations

import contextlib
import gc
import json
import os
import subprocess
import sys
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path

from .. import _compat, compat, config, sysinfo
from ..jobs.queue import Stage, StageContext, StageError, read_json_compat, whole_file
from ..models import registry
from ..music import mode as music_mode
from . import word_times
from .vad import VAD_OPTIONS, bundled_vad

ASR_MODEL = "large-v3-turbo"
COMPUTE_TYPE = "int8"
BATCH_SIZE = 8
SAMPLE_RATE = 16000  # whisperx.audio.SAMPLE_RATE


@dataclass(frozen=True)
class SpeechModel:
    name: str          # faster-whisper size name
    download_mb: int   # what the first run fetches
    needs_gib: float   # free memory to load the fp16 file, quantize to int8, transcribe
    batch_size: int


# Most accurate first. ctranslate2 reads the fp16 weights file and quantizes
# to int8 in memory, so loading large-v3-turbo peaks well above its 1.6 GB
# file. On an 8 GB Windows laptop with a browser open that allocation fails
# inside ctranslate2's allocator ("mkl_malloc: failed to allocate memory",
# Oct 10 2026, Ayaan). `small` keeps word timestamps and English accuracy
# good enough for clip picking at a fifth of the memory; `base` is the floor.
SPEECH_MODELS = (
    SpeechModel("large-v3-turbo", download_mb=1600, needs_gib=3.5, batch_size=BATCH_SIZE),
    SpeechModel("small", download_mb=480, needs_gib=1.8, batch_size=4),
    SpeechModel("base", download_mb=150, needs_gib=1.0, batch_size=4),
)

_MEMORY_ERROR_MARKS = (
    "failed to allocate memory",   # ctranslate2: mkl_malloc / aligned_alloc
    "not enough memory",           # torch DefaultCPUAllocator
    "out of memory",
    "cannot allocate memory",      # errno ENOMEM
    "unable to allocate",          # numpy
    "bad_alloc",                   # std::bad_alloc
)


def is_memory_error(err: BaseException) -> bool:
    if isinstance(err, MemoryError):
        return True
    text = str(err).lower()
    return any(mark in text for mark in _MEMORY_ERROR_MARKS)


def _gb(n_bytes: int) -> str:
    return f"{n_bytes / sysinfo.GIB:.1f} GB"


def plan_models(available: int | None, forced: str | None = None) -> tuple[list[SpeechModel], str | None]:
    """Which speech models to try, in order, and a one-line reason when the
    plan does not start at the most accurate one.

    `forced` (PUBLIKCLIP_ASR_MODEL) pins one model for support cases. With
    no memory reading the whole ladder is tried and a failed allocation
    moves down a step; with one, models that cannot fit are skipped up
    front so the user is not made to wait for a 1.6 GB download that would
    only fail to load."""
    if forced:
        for spec in SPEECH_MODELS:
            if spec.name == forced:
                return [spec], f"PUBLIKCLIP_ASR_MODEL={forced}"
        return [SpeechModel(forced, download_mb=0, needs_gib=0.0, batch_size=4)], f"PUBLIKCLIP_ASR_MODEL={forced}"
    ladder = list(SPEECH_MODELS)
    if available is None:
        return ladder, None
    for idx, spec in enumerate(ladder):
        if available >= spec.needs_gib * sysinfo.GIB:
            if idx == 0:
                return ladder, None
            return ladder[idx:], (
                f"{_gb(available)} free: using the {spec.name} speech model, "
                f"not {ladder[0].name} (needs about {ladder[0].needs_gib:g} GB, less accurate)"
            )
    last = ladder[-1]
    return [last], (
        f"Only {_gb(available)} free: trying the {last.name} speech model "
        f"(needs about {last.needs_gib:g} GB)"
    )


def load_audio(path: Path):
    """16 kHz mono float32 waveform — the array whisperx's transcribe/align
    take — WITHOUT `whisperx.load_audio`.

    That helper shells out to a bare ``ffmpeg`` on PATH. The packaged app's
    sidecar inherits Finder's PATH (/usr/bin:/bin:/usr/sbin:/sbin), which
    holds no ffmpeg, so on every real install this stage died with
    ``FileNotFoundError(2, 'No such file or directory')`` right after
    "Loading speech model…" — while every other stage went through
    render/ffmpeg_bin and worked. Ingest already wrote the analysis wav as
    16 kHz mono s16le, so the common case needs no decoder at all; anything
    else is decoded by the SAME ffmpeg the rest of the pipeline resolved.
    """
    import numpy as np  # deferred: cli.py imports this module before deps exist

    try:
        with wave.open(str(path), "rb") as wav:
            layout = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
            if layout == (1, 2, SAMPLE_RATE):
                raw = wav.readframes(wav.getnframes())
                return np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
    except (wave.Error, EOFError, OSError):
        pass
    return _decode_with_ffmpeg(path)


def _decode_with_ffmpeg(path: Path):
    """Same command line as whisperx.load_audio, same output — but the binary
    is the one publikclip resolved, by absolute path, not whatever PATH has."""
    import numpy as np

    from ..render import ffmpeg_bin

    cmd = [
        ffmpeg_bin.ffmpeg(), "-nostdin", "-threads", "0", "-i", str(path),
        "-f", "s16le", "-ac", "1", "-acodec", "pcm_s16le", "-ar", str(SAMPLE_RATE), "-",
    ]
    try:
        out = ffmpeg_bin.run(cmd, 3600, "Decoding the sound for the transcript", capture_output=True, check=True).stdout
    except ffmpeg_bin.Stuck as err:
        raise StageError(str(err)) from err
    except FileNotFoundError as err:
        raise StageError(
            "No ffmpeg found to decode the audio — re-run ingest so publikclip can fetch one."
        ) from err
    except subprocess.CalledProcessError as err:
        tail = err.stderr.decode("utf-8", errors="replace")[-2000:]
        raise StageError(f"ffmpeg could not decode the analysis audio: {tail}") from err
    return np.frombuffer(out, np.int16).flatten().astype(np.float32) / 32768.0


def _point_caches_at_home() -> None:
    """All model caches live under PUBLIKCLIP_HOME so 'delete the app data
    dir' is a complete uninstall."""
    hf_home = config.models_dir() / "hf"
    hf_home.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(hf_home))
    # Not setdefault: _fetch_align_model puts its file here, and torch.hub must look here too.
    os.environ["TORCH_HOME"] = str(config.models_dir() / "torch")


def _fetch_sentence_data(ctx: StageContext) -> None:
    """whisperx.align would download nltk's sentence data itself: with no timeout, no word on
    the page, and a half unpacked folder after a stop. nltk reads it from the zip as well."""
    import nltk

    place = str(config.models_dir() / "nltk_data")
    if place not in nltk.data.path:
        nltk.data.path.insert(0, place)
    try:
        nltk.data.load("tokenizers/punkt_tab/english.pickle")
    except (LookupError, OSError):  # missing, or half unpacked by a stop of an older version
        registry.ensure(
            registry.ModelSpec(
                name="nltk_data/tokenizers", filename="punkt_tab.zip", label="sentence data",
                url="https://raw.githubusercontent.com/nltk/nltk_data/gh-pages/packages/tokenizers/punkt_tab.zip",
            ),
            lambda _f, message: ctx.emit(-1, message),
        )


def _fetch_speech_model(spec: SpeechModel, ctx: StageContext) -> str:
    """The model's folder, downloaded first when it is not here yet, with the
    megabytes on screen: whisperX itself downloads 1.6 GB without a word, and
    people took that for a stuck run."""
    from faster_whisper import download_model
    from huggingface_hub.constants import HF_HUB_CACHE

    done = threading.Event()

    def watch() -> None:
        while not done.wait(1.0):
            mb = sum(p.stat().st_size for p in Path(HF_HUB_CACHE).glob(f"*-{spec.name}/blobs/*.incomplete")) / 1e6
            if mb:
                ctx.emit(-1, f"Downloading the speech model ({mb:.0f} of about {spec.download_mb} MB, one time)")

    threading.Thread(target=watch, daemon=True).start()
    try:
        folder = download_model(spec.name)
    finally:
        done.set()
    # With no connection Hugging Face hands back the folder as it is.
    if not (Path(folder) / "model.bin").exists():
        raise StageError("The speech model download did not finish. Check the internet connection.")
    return folder


def _check_english(audio, ctx: StageContext) -> None:
    import numpy as np
    from faster_whisper import WhisperModel
    from faster_whisper.vad import get_speech_timestamps

    # The English-only model cannot check its own language. Use the small
    # multilingual detector on up to 90 seconds of speech, skipping silence.
    chunks = []
    remaining = 90 * SAMPLE_RATE
    for segment in get_speech_timestamps(audio):
        start = segment["start"]
        end = min(segment["end"], start + remaining)
        chunks.append(audio[start:end])
        remaining -= end - start
        if remaining == 0:
            break
    if not chunks:
        return

    ctx.emit(-1, "Checking the spoken language...")
    detector = SpeechModel("tiny", download_mb=75, needs_gib=0.0, batch_size=1)
    folder = _fetch_speech_model(detector, ctx)
    detector_model = WhisperModel(folder, device="cpu", compute_type=COMPUTE_TYPE)
    try:
        language, confidence, _ = detector_model.detect_language(
            audio=np.concatenate(chunks), language_detection_segments=3,
        )
    finally:
        del detector_model
        gc.collect()
    if language != "en" or confidence < 0.5:
        raise StageError("This speech model only understands English. Choose a video with clear English speech.")


def _fetch_align_model(language: str, ctx: StageContext) -> None:
    """Put torchaudio's word timing model where torch.hub looks for it.
    torch.hub's own download has no timeout (a lost connection hangs it for
    ever), says nothing, and leaves a new 360 MB partial file at every stop.
    Then the sentence data, the other thing that aligning needs."""
    import torchaudio
    from whisperx.alignment import DEFAULT_ALIGN_MODELS_TORCH

    if language in DEFAULT_ALIGN_MODELS_TORCH:
        filename = getattr(torchaudio.pipelines, DEFAULT_ALIGN_MODELS_TORCH[language])._path  # noqa: SLF001
        registry.ensure(
            registry.ModelSpec(
                name="torch/hub/checkpoints", filename=filename, label="word timing model",
                url=f"https://download.pytorch.org/torchaudio/models/{filename}",
            ),
            lambda _f, message: ctx.emit(-1, message),
        )
    _fetch_sentence_data(ctx)



def _has_dense_speech_window(
    segments: list[dict],
    *,
    window_s: float = 20.0,
    min_words: int = 18,
) -> bool:
    """Return True if any sliding `window_s`-second window contains at least `min_words` words.

    Prevents long videos with concentrated speech segments (e.g. gameplay or vlogs with
    extended quiet stretches plus a rich spoken breakdown) from being misclassified as
    `sparse_speech` and dropped into `music`/`action` mode.
    """
    starts: list[float] = []
    for seg in segments:
        for w in seg.get("words") or ():
            if "start" in w:
                try:
                    starts.append(float(w["start"]))
                except (TypeError, ValueError):
                    continue
    if len(starts) < min_words:
        return False
    starts.sort()
    left = 0
    for right, t_r in enumerate(starts):
        while t_r - starts[left] > window_s + 1e-9:
            left += 1
        if right - left + 1 >= min_words:
            return True
    return False


GPU_COMPUTE_TYPE = "int8_float16"


def gpu_ready() -> bool:
    """True when an NVIDIA GPU can run the speech model: ctranslate2 sees a CUDA device and the cuBLAS 12 DLLs lie in
    PUBLIKCLIP_HOME/cuda (Windows; free, from the nvidia-cublas-cu12 wheel). PUBLIKCLIP_ASR_DEVICE=cpu switches it off."""
    if os.environ.get("PUBLIKCLIP_ASR_DEVICE", "").strip().lower() == "cpu":
        return False
    libs = config.home_dir() / "cuda"
    if not hasattr(os, "add_dll_directory") or not (libs / "cublas64_12.dll").is_file():
        return False
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() < 1:
            return False
        os.add_dll_directory(str(libs))
    except Exception:  # noqa: BLE001 - no usable GPU is never an error, the CPU path is always there
        return False
    path = os.environ.get("PATH", "")
    if str(libs) not in path.split(os.pathsep):
        os.environ["PATH"] = str(libs) + os.pathsep + path  # ctranslate2 loads cuBLAS by name
    return True


class AsrStage(Stage):
    name = "asr"
    schema_version = 2  # 2: word times are checked (HS18)

    def _again(
        self, ctx: StageContext, audio, parts, used: SpeechModel, device: str, language: str, vad=None
    ) -> list[str]:
        """The text of each short part of the sound, transcribed by itself (HS18)."""
        import whisperx

        ctx.emit(-1, f"Listening again to {len(parts)} short parts whose word times cannot be true…")
        known_names = {m.name for m in SPEECH_MODELS}
        model_ref = _fetch_speech_model(used, ctx) if used.name in known_names else used.name
        vad_model = vad if vad is not None else bundled_vad()

        def listen(where: str) -> list[str]:
            model = None
            try:
                with contextlib.redirect_stdout(sys.stderr):
                    model = whisperx.load_model(
                        model_ref, where, compute_type=GPU_COMPUTE_TYPE if where == "cuda" else COMPUTE_TYPE,
                        vad_model=vad_model, vad_options=dict(VAD_OPTIONS), language=language,
                    )
                sounds = (audio[int(a * SAMPLE_RATE) : int(b * SAMPLE_RATE)] for a, b in parts)
                return [
                    " ".join(str(s["text"]).strip() for s in model.transcribe(x, batch_size=1, language=language)["segments"])
                    for x in sounds
                ]
            finally:
                del model
                gc.collect()

        try:
            return listen(device)
        except Exception:  # noqa: BLE001 - as in run: the CPU does the same job
            if device == "cpu":
                raise
            gc.collect()
            return listen("cpu")

    def run(self, ctx: StageContext) -> dict:
        ingest = ctx.prior.get("ingest") if ctx.prior else None
        if not ingest:
            raise StageError("ASR needs the ingest stage output.")
        audio_path = Path(ingest["audio_path"])
        if not audio_path.exists():
            raise StageError("Analysis audio missing - re-run ingest.")

        # Forced music-video mode (TS1 + TS9): keep mode="music" (beat-aligned music moments, never
        # routed to podcast/dialogue scoring), while running verified vocal lyric transcription
        # (vad_filter=False) so reliable synced lyrics can be burned in house look (never invented).
        if music_mode.is_forced_music(ctx.settings):
            from ..music import lyrics as music_lyrics
            from ..music.moments import detect_beats, music_moments

            audio = load_audio(audio_path)
            duration = float(len(audio)) / SAMPLE_RATE
            opts = getattr(ctx.settings, "autoclip", None) or {}
            min_len = float(opts.get("min_length_s") or 15.0)
            max_len = float(opts.get("max_length_s") or 30.0)
            focus_start = opts.get("focus_start_s")
            focus_end = opts.get("focus_end_s")
            beat_cut = bool(opts.get("beat_cut"))
            beats = detect_beats(audio, SAMPLE_RATE)
            moments = music_moments(
                audio,
                SAMPLE_RATE,
                min_len=min_len,
                max_len=max_len,
                focus_start_s=float(focus_start) if focus_start is not None else None,
                focus_end_s=float(focus_end) if focus_end is not None else None,
                snap_to_beats=beat_cut,
            )
            if not moments:
                raise StageError("No candidate moments found: no usable music moments in the audio.")
            t0_lyr = time.perf_counter()
            lyric_segs: list[dict] = []
            lyric_model = "music_video"
            if opts.get("lyrics_captions", True):
                ctx.emit(0.45, "Transcribing synced vocals for lyric captions…", mode=music_mode.MODE)
                _point_caches_at_home()
                avail = sysinfo.available_memory_bytes()
                planned, _ = plan_models(avail, os.environ.get("PUBLIKCLIP_ASR_MODEL"))
                lyric_segs, lyric_model = music_lyrics.transcribe_music_lyrics(
                    audio, SAMPLE_RATE, language="en", models_ladder=[m.name for m in planned],
                )
            transcribe_sec = round(time.perf_counter() - t0_lyr, 2)
            word_count = sum(len(seg.get("words") or []) for seg in lyric_segs)
            ctx.emit(
                0.95,
                f"Music video mode: selected {len(moments)} beat-aligned moments ({word_count} vocal words).",
                mode=music_mode.MODE,
            )
            return {
                "language": "en",
                "model": lyric_model,
                "model_fallback": False,
                "model_reason": "forced_music_video",
                "memory_available_gb": None,
                "memory_failures": [],
                "compute_type": COMPUTE_TYPE if lyric_segs else "none",
                "device": "cpu",
                "gpu_error": None,
                "segments": lyric_segs,
                "word_count": word_count,
                "unsure": [],
                "word_times": {"pieces": 0, "in_doubt": 0, "corrected": 0},
                "benchmark": {
                    "audio_sec": round(duration, 1),
                    "transcribe_sec": transcribe_sec,
                    "align_sec": 0.0,
                    "realtime_factor": round(transcribe_sec / duration, 2) if duration > 0 else None,
                },
                "mode": music_mode.MODE,
                "mode_reason": "music_video",
                "words_per_minute": round(music_mode.speech_rate(word_count, duration), 1),
                "beats": beats,
                "music_moments": [
                    {"start": s_, "end": e_, "score": sc} for s_, e_, sc in moments
                ],
            }

        _point_caches_at_home()
        # whisperx.load_model imports pyannote.audio, which imports speechbrain.
        # Guard speechbrain's lazy modules first: on Windows an inspect walk
        # later in this process imported speechbrain.integrations.k2_fsa and
        # stopped every fresh run at SPEAKERS (compat.py).
        compat.harden_speechbrain_lazy_modules(import_if_missing=True)
        _compat.neutralize_broken_lazy_modules()
        import torch  # deferred: heavy import
        import whisperx

        # whisperx/pyannote import speechbrain themselves, which registers the
        # lazy modules; neutralize again now that they exist.
        _compat.neutralize_broken_lazy_modules()

        device = "cpu"  # ctranslate2 has no MPS backend; int8 CPU is the local path
        audio = load_audio(audio_path)
        duration = float(len(audio)) / SAMPLE_RATE

        available = sysinfo.available_memory_bytes()
        forced = os.environ.get("PUBLIKCLIP_ASR_MODEL")
        # The transcription can be hours of work: when the run ends while the words are aligned
        # or a download for that fails, the next try starts from it (rule KEEP-1).
        kept_file = ctx.job_dir / "transcript.json"
        kept = read_json_compat(kept_file) if kept_file.exists() else None
        if kept and forced in (None, "", kept["model"]) and (
            not kept["model"].endswith(".en") or kept.get("english_checked")
        ):
            plan, reason = [], kept["reason"]
        else:
            kept = None
            plan, reason = plan_models(available, forced)
            if reason:
                ctx.emit(-1, reason)

        # The voice detector ships inside the app (asr/vad.py): no torch.hub,
        # so no GitHub API call that a shared network's rate limit can refuse.
        try:
            vad = bundled_vad()
        except Exception as err:  # noqa: BLE001 - a broken install, not the network
            raise StageError(
                f"Could not load the voice detector that ships with publikclip ({err}). "
                "Install publikclip again from publikhq.com/publikclip."
            ) from err

        t0 = time.monotonic()
        failures: list[str] = []
        result = model = None
        used: SpeechModel | None = None
        used_device, gpu_error = "cpu", None
        shown = 0.0

        def transcribed(pct: float) -> None:
            # A smaller model starts at 0 again; the bar waits until it gets past the last one.
            nonlocal shown
            shown = max(shown, pct * 0.007)
            ctx.emit(shown, "Transcribing…")

        if kept is None and not forced and gpu_ready():
            ctx.emit(-1, f"Transcribing on the GPU ({SPEECH_MODELS[0].name})…")
            try:
                _compat.neutralize_broken_lazy_modules()
                gpu_folder = _fetch_speech_model(SPEECH_MODELS[0], ctx)
                with contextlib.redirect_stdout(sys.stderr):
                    model = whisperx.load_model(
                        gpu_folder, "cuda", compute_type=GPU_COMPUTE_TYPE,
                        vad_model=vad, vad_options=dict(VAD_OPTIONS),
                    )
                transcribed(0.0)
                result = model.transcribe(
                    audio, batch_size=SPEECH_MODELS[0].batch_size, progress_callback=transcribed
                )
                used, used_device, reason = SPEECH_MODELS[0], "cuda", None
            except StageError:
                raise
            except Exception as err:  # noqa: BLE001 - GPU memory taken, driver, DLL: the CPU does the same job
                gpu_error = str(err)[:300]
                result = model = None
                gc.collect()
                ctx.emit(-1, "The GPU could not transcribe, using the CPU…")
        for idx, spec in enumerate(plan if result is None else []):
            ctx.emit(
                -1,
                ("Loading the speech model" if idx == 0 else f"Loading a smaller speech model ({spec.name})")
                + (
                    f" (a one-time download of about {spec.download_mb / 1000:.1f} GB the first time)…"
                    if spec.download_mb else "…"
                ),
            )
            model = None
            try:
                _compat.neutralize_broken_lazy_modules()
                language_options = {"language": "en"} if spec.name.endswith(".en") else {}
                if language_options:
                    _check_english(audio, ctx)
                folder = _fetch_speech_model(spec, ctx)
                # whisperX prints "Use manually assigned vad_model" to stdout,
                # which is the JSONL channel to the app.
                with contextlib.redirect_stdout(sys.stderr):
                    model = whisperx.load_model(
                        folder, device, compute_type=COMPUTE_TYPE,
                        vad_model=vad, vad_options=dict(VAD_OPTIONS), **language_options,
                    )
                transcribed(0.0)
                result = model.transcribe(
                    audio, batch_size=spec.batch_size, progress_callback=transcribed, **language_options,
                )
                used = spec
                break
            except StageError:
                raise
            except Exception as err:  # noqa: BLE001 — sort memory from everything else
                del model
                gc.collect()
                if not is_memory_error(err):
                    # Download failures, a corrupt cache, a missing DLL: none
                    # of these get better with a smaller model.
                    raise StageError(f"Could not load the {spec.name} speech model: {err}") from err
                failures.append(f"{spec.name}: {err}")
                if idx + 1 < len(plan):
                    ctx.emit(
                        -1,
                        f"Not enough free memory for the {spec.name} speech model; "
                        f"trying {plan[idx + 1].name} (less accurate)…",
                    )
        if kept is None and (result is None or used is None):
            raise StageError(
                "Not enough free memory to run a speech model ("
                + "; ".join(failures)
                + "). Close other apps and browser tabs, then resume the job."
            )
        if kept is None:
            kept = {
                "model": used.name, "reason": reason, "failures": failures,
                "secs": time.monotonic() - t0, "result": result,
                "device": used_device, "gpu_error": gpu_error,
                "english_checked": used.name.endswith(".en"),
            }
            with whole_file(kept_file) as tmp:
                tmp.write_text(json.dumps(kept, default=float), encoding="utf-8")
        else:
            used_device = kept.get("device", used_device)
            gpu_error = kept.get("gpu_error", gpu_error)
            used = next((m for m in SPEECH_MODELS if m.name == kept["model"]), SpeechModel(kept["model"], 0, BATCH_SIZE, 0))
        result, transcribe_secs = kept["result"], kept["secs"]
        language = result.get("language", "en")

        # Free ASR weights before loading the alignment model — peak RSS on a
        # 24 GB machine matters more than reload cost.
        del model
        gc.collect()

        fallback = music_mode.fallback_for(ctx.settings)
        unsure: list[dict] = []
        timed = {"pieces": 0, "in_doubt": 0, "corrected": 0}
        t1 = time.monotonic()
        if not result["segments"] and fallback in music_mode.FALLBACK_MODES:
            # No speech at all: nothing to align, and the alignment model is a download.
            aligned = {"segments": []}
        else:
            try:
                _compat.neutralize_broken_lazy_modules()
                _fetch_align_model(language, ctx)
                ctx.emit(0.7, "Aligning words…")
                align_model, align_meta = whisperx.load_align_model(language_code=language, device=device)
                voice = word_times.voices(audio, SAMPLE_RATE, vad=vad)
                total_pieces = max(len(result["segments"]), 1)
                aligned_pieces = 0

                def _align_piece(piece: dict) -> list[dict]:
                    nonlocal aligned_pieces
                    got = word_times.align(piece, align_model, align_meta, audio, device, voice, SAMPLE_RATE)
                    aligned_pieces += 1
                    pct = min(100.0, aligned_pieces * 100.0 / total_pieces)
                    ctx.emit(0.7 + pct * 0.0029, "Aligning words…")
                    return got

                sentences, unsure, timed = word_times.place(
                    result["segments"],
                    _align_piece,
                    voice,
                    lambda parts: self._again(ctx, audio, parts, used, used_device, language, vad=vad),
                )
                aligned = {"segments": sentences}
            except Exception as err:  # noqa: BLE001
                if is_memory_error(err):
                    raise StageError(
                        "Not enough free memory to align the words. "
                        "Close other apps and browser tabs, then resume the job."
                    ) from err
                raise
            del align_model
            gc.collect()
        align_secs = time.monotonic() - t1
        if hasattr(torch, "mps") and torch.backends.mps.is_available():
            torch.mps.empty_cache()

        segments = []
        for seg in aligned["segments"]:
            words = [
                {
                    "word": w.get("word", "").strip(),
                    "start": round(float(w["start"]), 3),
                    "end": round(float(w["end"]), 3),
                    "score": round(float(w.get("score", 0.0)), 3),
                }
                for w in seg.get("words", [])
                if "start" in w and "end" in w
            ]
            segments.append(
                {
                    "start": round(float(seg["start"]), 3),
                    "end": round(float(seg["end"]), 3),
                    "text": seg.get("text", "").strip(),
                    "words": words,
                }
            )

        word_count = sum(len(s["words"]) for s in segments)
        moments: list[tuple[float, float, float]] = []
        no_dialogue = (
            music_mode.no_dialogue_reason(word_count, duration) if fallback in music_mode.FALLBACK_MODES else None
        )
        if no_dialogue == "sparse_speech" and _has_dense_speech_window(segments, window_s=20.0, min_words=18):
            no_dialogue = None
        if no_dialogue is not None:
            from ..music.moments import music_moments

            moments = music_moments(audio, SAMPLE_RATE)
            if moments:
                noun = "action" if fallback == music_mode.ACTION_MODE else "music"
                if no_dialogue == "sparse_speech":
                    message = (
                        f"Too little dialogue ({word_count} words in {duration / 60.0:.1f} min): "
                        f"choosing the {len(moments)} most intense {noun} moments of the audio instead."
                    )
                else:
                    message = (
                        f"No dialogue found: choosing the {len(moments)} most intense moments of the {noun} instead."
                    )
                ctx.emit(-1, message, mode=fallback)
        if not moments and word_count == 0:
            raise StageError(
                "No speech was found in this video. publikclip needs dialogue to find moments."
            )

        total = transcribe_secs + align_secs
        out = {
            "language": language,
            "model": kept["model"],
            "model_fallback": kept["model"] != SPEECH_MODELS[0].name,
            "model_reason": reason,
            "memory_available_gb": round(available / sysinfo.GIB, 2) if available else None,
            "memory_failures": kept["failures"],
            "compute_type": COMPUTE_TYPE if used_device == "cpu" else GPU_COMPUTE_TYPE,
            "device": used_device,
            "gpu_error": gpu_error,
            "segments": segments,
            "word_count": word_count,
            "unsure": unsure,
            "word_times": timed,
            "benchmark": {
                "audio_sec": round(duration, 1),
                "transcribe_sec": round(transcribe_secs, 1),
                "align_sec": round(align_secs, 1),
                "realtime_factor": round(duration / total, 2) if total > 0 else None,
            },
        }
        if moments:
            out["mode"] = fallback or music_mode.MODE
            out["mode_reason"] = no_dialogue
            out["words_per_minute"] = round(music_mode.speech_rate(word_count, duration), 2)
            out["music_moments"] = [
                {"start": s_, "end": e_, "score": sc} for s_, e_, sc in moments
            ]
        return out
