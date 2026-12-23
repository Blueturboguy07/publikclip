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

from .. import compat, config, sysinfo
from ..jobs.queue import Stage, StageContext, StageError, read_json_compat, whole_file
from ..models import registry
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
        import torch  # deferred: heavy import
        import whisperx

        device = "cpu"  # ctranslate2 has no MPS backend; int8 CPU is the local path
        audio = load_audio(audio_path)
        duration = float(len(audio)) / SAMPLE_RATE

        available = sysinfo.available_memory_bytes()
        forced = os.environ.get("PUBLIKCLIP_ASR_MODEL")
        # The transcription can be hours of work: when the run ends while the words are aligned
        # or a download for that fails, the next try starts from it (rule KEEP-1).
        kept_file = ctx.job_dir / "transcript.json"
        kept = read_json_compat(kept_file) if kept_file.exists() else None
        if kept and forced in (None, "", kept["model"]):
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
        shown = 0.0

        def transcribed(pct: float) -> None:
            # A smaller model starts at 0 again; the bar waits until it gets past the last one.
            nonlocal shown
            shown = max(shown, pct * 0.007)
            ctx.emit(shown, "Transcribing…")

        for idx, spec in enumerate(plan):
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
                folder = _fetch_speech_model(spec, ctx)
                # whisperX prints "Use manually assigned vad_model" to stdout,
                # which is the JSONL channel to the app.
                with contextlib.redirect_stdout(sys.stderr):
                    model = whisperx.load_model(
                        folder, device, compute_type=COMPUTE_TYPE,
                        vad_model=vad, vad_options=dict(VAD_OPTIONS),
                    )
                transcribed(0.0)
                result = model.transcribe(audio, batch_size=spec.batch_size, progress_callback=transcribed)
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
            }
            with whole_file(kept_file) as tmp:
                tmp.write_text(json.dumps(kept, default=float), encoding="utf-8")
        result, transcribe_secs = kept["result"], kept["secs"]
        language = result.get("language", "en")

        # Free ASR weights before loading the alignment model — peak RSS on a
        # 24 GB machine matters more than reload cost.
        del model
        gc.collect()

        t1 = time.monotonic()
        try:
            _fetch_align_model(language, ctx)
            ctx.emit(0.7, "Aligning words…")
            align_model, align_meta = whisperx.load_align_model(language_code=language, device=device)
            aligned = whisperx.align(
                result["segments"], align_model, align_meta, audio, device,
                return_char_alignments=False,
                progress_callback=lambda pct: ctx.emit(0.7 + pct * 0.0029, "Aligning words…"),
            )
        except Exception as err:  # noqa: BLE001
            if is_memory_error(err):
                raise StageError(
                    "Not enough free memory to align the words. "
                    "Close other apps and browser tabs, then resume the job."
                ) from err
            raise
        align_secs = time.monotonic() - t1
        del align_model
        gc.collect()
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
        if word_count == 0:
            raise StageError(
                "No speech was found in this video. publikclip needs dialogue to find moments."
            )

        total = transcribe_secs + align_secs
        return {
            "language": language,
            "model": kept["model"],
            "model_fallback": kept["model"] != SPEECH_MODELS[0].name,
            "model_reason": reason,
            "memory_available_gb": round(available / sysinfo.GIB, 2) if available else None,
            "memory_failures": kept["failures"],
            "compute_type": COMPUTE_TYPE,
            "segments": segments,
            "word_count": word_count,
            "benchmark": {
                "audio_sec": round(duration, 1),
                "transcribe_sec": round(transcribe_secs, 1),
                "align_sec": round(align_secs, 1),
                "realtime_factor": round(duration / total, 2) if total > 0 else None,
            },
        }
