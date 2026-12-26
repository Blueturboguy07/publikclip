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
import os
import subprocess
import sys
import time
import wave
from dataclasses import dataclass
from pathlib import Path

from .. import _compat, compat, config, sysinfo
from ..jobs.queue import Stage, StageContext, StageError
from ..music import mode as music_mode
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
        out = subprocess.run(cmd, capture_output=True, check=True).stdout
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
    os.environ.setdefault("TORCH_HOME", str(config.models_dir() / "torch"))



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
    schema_version = 1

    def run(self, ctx: StageContext) -> dict:
        ingest = ctx.prior.get("ingest") if ctx.prior else None
        if not ingest:
            raise StageError("ASR needs the ingest stage output.")
        audio_path = Path(ingest["audio_path"])
        if not audio_path.exists():
            raise StageError("Analysis audio missing — re-run ingest.")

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
        plan, reason = plan_models(available, os.environ.get("PUBLIKCLIP_ASR_MODEL"))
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
        result = None
        used: SpeechModel | None = None
        used_device, gpu_error = "cpu", None
        model = None
        if not os.environ.get("PUBLIKCLIP_ASR_MODEL") and gpu_ready():
            ctx.emit(-1, f"Transcribing on the GPU ({SPEECH_MODELS[0].name})…")
            try:
                _compat.neutralize_broken_lazy_modules()
                with contextlib.redirect_stdout(sys.stderr):
                    model = whisperx.load_model(
                        SPEECH_MODELS[0].name, "cuda", compute_type=GPU_COMPUTE_TYPE,
                        vad_model=vad, vad_options=dict(VAD_OPTIONS),
                    )
                result = model.transcribe(audio, batch_size=SPEECH_MODELS[0].batch_size)
                used, used_device, reason = SPEECH_MODELS[0], "cuda", None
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
                    f" (a one-time download of about {spec.download_mb / 1000:.1f} GB the first time; "
                    "this step shows no percentage)…"
                    if spec.download_mb else "…"
                ),
            )
            model = None
            try:
                _compat.neutralize_broken_lazy_modules()
                # whisperX prints "Use manually assigned vad_model" to stdout,
                # which is the JSONL channel to the app.
                with contextlib.redirect_stdout(sys.stderr):
                    model = whisperx.load_model(
                        spec.name, device, compute_type=COMPUTE_TYPE,
                        vad_model=vad, vad_options=dict(VAD_OPTIONS),
                    )
                ctx.emit(-1, "Transcribing…")
                result = model.transcribe(audio, batch_size=spec.batch_size)
                used = spec
                break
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
        if result is None or used is None:
            raise StageError(
                "Not enough free memory to run a speech model ("
                + "; ".join(failures)
                + "). Close other apps and browser tabs, then resume the job."
            )
        language = result.get("language", "en")
        transcribe_secs = time.monotonic() - t0

        # Free ASR weights before loading the alignment model — peak RSS on a
        # 24 GB machine matters more than reload cost.
        del model
        gc.collect()

        fallback = music_mode.fallback_for(ctx.settings)
        t1 = time.monotonic()
        if not result["segments"] and fallback in music_mode.FALLBACK_MODES:
            # No speech at all: nothing to align, and the alignment model is a download.
            aligned = {"segments": []}
        else:
            ctx.emit(-1, "Aligning words…")
            try:
                _compat.neutralize_broken_lazy_modules()
                align_model, align_meta = whisperx.load_align_model(language_code=language, device=device)
                aligned = whisperx.align(
                    result["segments"], align_model, align_meta, audio, device,
                    return_char_alignments=False,
                )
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
            "model": used.name,
            "model_fallback": used.name != SPEECH_MODELS[0].name,
            "model_reason": reason,
            "memory_available_gb": round(available / sysinfo.GIB, 2) if available else None,
            "memory_failures": failures,
            "compute_type": COMPUTE_TYPE if used_device == "cpu" else GPU_COMPUTE_TYPE,
            "device": used_device,
            "gpu_error": gpu_error,
            "segments": segments,
            "word_count": word_count,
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
