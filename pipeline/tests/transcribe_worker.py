"""TRANSCRIBE in a process of its own for test_transcribe_waits.py: the real stage and the real
download code (Hugging Face's and publikclip's) against a local server that behaves badly. Only
the speech engine itself (whisperx) is a stand-in, with whisperx 3.8.6's own call shapes.

    python transcribe_worker.py <plan.json>      prints one JSON line per progress event

Time runs `speed` times faster: every socket timeout and every sleep is shortened by it. So the
timeouts are the product's own, and a socket with no timeout waits for ever, as in real life.
"""

import json
import os
import socket
import sys
import time
import types
import wave
from pathlib import Path

plan = json.loads(Path(sys.argv[1]).read_text())
speed = plan.get("speed", 1)
os.environ["HF_ENDPOINT"] = plan["server"]
os.environ.update(NO_PROXY="*", no_proxy="*", HF_HUB_DISABLE_TELEMETRY="1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

waits = []
_settimeout, _sleep = socket.socket.settimeout, time.sleep


def settimeout(self, value):
    waits.append(value)
    _settimeout(self, value / speed if value else value)


socket.socket.settimeout = settimeout
time.sleep = lambda s: _sleep(s / speed)

import httpx  # noqa: E402

# the word timing model has a fixed address; the same request goes to the local server
_send = httpx.HTTPTransport.handle_request


def to_local(self, request):
    here = httpx.URL(plan["server"])
    if request.url.host != here.host:
        request.url = request.url.copy_with(scheme="http", host=here.host, port=here.port)
    return _send(self, request)


httpx.HTTPTransport.handle_request = to_local

from publikclip_pipeline import config, sysinfo  # noqa: E402
from publikclip_pipeline.asr import stage as asr_stage  # noqa: E402
from publikclip_pipeline.jobs import queue  # noqa: E402

engine = types.ModuleType("whisperx")
engine.__path__ = []
alignment = types.ModuleType("whisperx.alignment")
alignment.DEFAULT_ALIGN_MODELS_TORCH = {
    "en": "WAV2VEC2_ASR_BASE_960H", "fr": "VOXPOPULI_ASR_BASE_10K_FR", "de": "VOXPOPULI_ASR_BASE_10K_DE",
    "es": "VOXPOPULI_ASR_BASE_10K_ES", "it": "VOXPOPULI_ASR_BASE_10K_IT",
}
engine.alignment = alignment
memory = list(plan.get("memory_fails_after", []))


class Model:
    def transcribe(self, audio, batch_size=None, progress_callback=None, **_):
        n = plan["segments"]
        fail_at = memory.pop(0) if memory else None
        for i in range(n):
            if fail_at is not None and i >= fail_at * n:
                raise RuntimeError("mkl_malloc: failed to allocate memory")
            if progress_callback:
                progress_callback(((i + 1) / n) * 100)
        return {"language": plan.get("language", "en"), "segments": [{"start": i * 1.0, "end": i + 0.9, "text": "hello there"} for i in range(n)]}


def load_model(name, device, compute_type=None, **_):
    assert (Path(name) / "model.bin").stat().st_size == plan["model_bytes"], "a torn speech model was used"
    print(json.dumps({"loaded": "speech"}), file=sys.__stdout__, flush=True)
    return Model()


def load_align_model(language_code, device, **_):
    import torch

    folder = Path(torch.hub.get_dir()) / "checkpoints"
    sizes = [p.stat().st_size for p in folder.glob("*.pt*") if not p.name.endswith((".part", ".partial"))]
    assert sizes == [plan["align_bytes"]], f"a torn word timing model was used: {sizes}"
    print(json.dumps({"loaded": "timing"}), file=sys.__stdout__, flush=True)
    return object(), {"language": language_code}


def align(segments, model, meta, audio, device, return_char_alignments=False, progress_callback=None, **_):
    n = len(segments)
    out = []
    for i, s in enumerate(segments):
        out.append({**s, "words": [{"word": w, "start": s["start"], "end": s["end"], "score": 0.9} for w in s["text"].split()]})
        if progress_callback:
            progress_callback(((i + 1) / n) * 100)
    return {"segments": out}


engine.load_model, engine.load_align_model, engine.align = load_model, load_align_model, align
sys.modules["whisperx"] = engine
sys.modules["whisperx.alignment"] = alignment
asr_stage.compat.harden_speechbrain_lazy_modules = lambda **_: True
asr_stage.bundled_vad = lambda: object()
sysinfo.available_memory_bytes = lambda: 64 * 1024**3

config.ensure_home()
job = queue.create_job("file", "/movies/talk.mp4", json.dumps(config.Settings().to_json()))
audio = job.dir / "audio16k.wav"
with wave.open(str(audio), "wb") as w:
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(16000)
    w.writeframes(b"\0\0" * 16000)


class Ingest(queue.Stage):
    name = "ingest"
    schema_version = 1

    def run(self, ctx):
        return {"media_path": "/movies/talk.mp4", "audio_path": str(audio)}


def tell(stage, fraction, message):
    if stage == "asr":
        print(json.dumps({"fraction": fraction, "message": message, "t": time.time()}), flush=True)


print(json.dumps({"ready": time.time()}), flush=True)
try:
    queue.run_stages(job, [Ingest(), asr_stage.AsrStage()], tell)
    end = {"end": "done"}
except Exception as err:  # noqa: BLE001 - as cli.py does: each end of a run is told to the page
    end = {"end": "error", "error": queue.get_job(job.id).error or queue.describe_error(err)}
print(json.dumps({**end, "t": time.time(), "waits": sorted({-1 if v is None else v for v in waits})}), flush=True)
os._exit(0)
