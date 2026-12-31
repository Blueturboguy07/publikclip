"""TRANSCRIBE in a process of its own for test_word_data_waits.py.

    python word_data_worker.py <plan.json>      prints one JSON line for each thing that happens

Real: the stage, whisperx 3.8.6's own word alignment, nltk's own download, the step runner. In
their place: the speech engine and the network that listens for letters (hours of work and 2 GB);
both models are on the disk already, so what is asked of the internet is the word data.
"""

import json
import os
import struct
import sys
import time
import wave
from pathlib import Path
from types import SimpleNamespace

plan = json.loads(Path(sys.argv[1]).read_text())
sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]

import bad_internet  # noqa: E402

bad_internet.enter(plan)


def tell(**row):
    print(json.dumps({**row, "t": time.time()}), file=sys.__stdout__, flush=True)


import torch  # noqa: E402
import faster_whisper  # noqa: E402
import torchaudio  # noqa: E402
import whisperx  # noqa: E402
import whisperx.alignment  # noqa: E402

from publikclip_pipeline import config, sysinfo  # noqa: E402
from publikclip_pipeline.asr import stage as asr_stage  # noqa: E402
from publikclip_pipeline.jobs import queue  # noqa: E402

config.ensure_home()
language = plan.get("language", "en")
speech = config.home_dir() / "speech"
speech.mkdir(exist_ok=True)
(speech / "model.bin").write_bytes(b"model")
faster_whisper.download_model = lambda *_a, **_k: str(speech)


class SpeechEngine:
    def transcribe(self, audio, batch_size=None, progress_callback=None, **_):
        if progress_callback is None:
            # HS18 may ask for a short part again. Its sample marker tells the
            # stand-in which utterance to repeat, independently of a full pass.
            index = round(-float(audio.min()) * 32768 / 1000) - 1
            assert 0 <= index < len(plan["text"])
            text = plan["text"][index]
            return {"language": language, "segments": [{"text": text}]}
        tell(heard=plan["text"])
        progress_callback(100.0)
        return {"language": language, "segments": [
            {"start": i * 4.0, "end": i * 4.0 + 3.5, "text": text}
            for i, text in enumerate(plan["text"])
        ]}


class Letters(torch.nn.Module):
    """Hears letters at random: the words get times, only not the right ones."""

    def __init__(self, n):
        super().__init__()
        self.n = n

    def forward(self, wave_in, lengths=None):
        torch.manual_seed(5)
        return torch.randn(1, max(1, wave_in.shape[-1] // 320), self.n), lengths


def load_align_model(language_code, device, **_):
    labels = torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H.get_labels()
    return Letters(len(labels)), {"language": language_code, "dictionary": {c.lower(): i for i, c in enumerate(labels)}, "type": "torchaudio"}


whisperx.load_model = lambda *_a, **_k: SpeechEngine()
if not plan.get("real_align_model"):
    whisperx.load_align_model = whisperx.alignment.load_align_model = load_align_model
    weights = torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H._path  # noqa: SLF001
    there = config.models_dir() / "torch" / "hub" / "checkpoints" / weights
    there.parent.mkdir(parents=True, exist_ok=True)
    there.write_bytes(b"letters")
asr_stage.compat.harden_speechbrain_lazy_modules = lambda **_: True
# HS18: whisperX still aligns the words, with voice spans matching the scripted utterances.
asr_stage.bundled_vad = lambda: lambda audio: [
    SimpleNamespace(start=i * 4.0, end=i * 4.0 + 3.5) for i in range(len(plan["text"]))
]
sysinfo.available_memory_bytes = lambda: 64 * 1024**3

source = plan.get("source", "/movies/talk.mp4")
job = queue.get_job(plan["job"]) if plan.get("job") else queue.create_job("file", source, json.dumps(config.Settings().to_json()))
audio = job.dir / "audio16k.wav"
if not audio.exists():
    with wave.open(str(audio), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(source.encode() * 2)
        for i in range(len(plan["text"])):
            marker = struct.pack("<h", -1000 * (i + 1))
            w.writeframes(marker * 56000 + b"\0\0" * 8000)


class Ingest(queue.Stage):
    name = "ingest"
    schema_version = 1

    def run(self, ctx):
        return {"media_path": source, "audio_path": str(audio)}


def progress(stage, fraction, message):
    if stage == "asr":
        tell(fraction=fraction, message=message)


tell(ready=job.id)
try:
    done = queue.run_stages(job, [Ingest(), asr_stage.AsrStage()], progress)
    end = {"end": "done", "words": [w["word"] for s in done["asr"]["segments"] for w in s["words"]]}
except Exception as err:  # noqa: BLE001 - as cli.py does: each end of a run is told to the page
    end = {"end": "error", "error": queue.get_job(job.id).error or queue.describe_error(err)}
tell(**end)
os._exit(0)
