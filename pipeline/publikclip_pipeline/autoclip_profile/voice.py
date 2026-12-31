"""Commentary voiceover (research/faceless.md R10 to R12). OFF by default.

Engines
  kokoro  Kokoro-82M through kokoro-onnx: local, free, Apache-2.0 weights, no voice
          cloning. Needs the `voice` dependency group (`uv sync --group voice`) and
          downloads the int8 model (about 115 MB) once into PUBLIKCLIP_HOME/models/kokoro.
  system  macOS `say`, Windows SAPI (PowerShell System.Speech) or espeak-ng. No
          download, but robotic; an explicit fallback, never chosen silently.

`synthesize` returns the wav's duration (3 to 8 s only; anything outside is
discarded so a clip never carries a stray one-second blip or a monologue).
Rules enforced here and in originality.py: the line must not be the speaker's
words (token overlap under 40 percent), and no voice is used on health, legal,
finance, politics or similar topics (`is_sensitive`).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

VO_MIN_S = 3.0
VO_MAX_S = 8.0

SENSITIVE_PATTERNS = [
    # health
    r"\b(cancer|diagnos\w+|medication|prescription|vaccin\w+|symptom\w*|therapy|disease|doctor|surgery|dosage|supplement\w*|diabet\w+|depress\w+|anxiety|pregnan\w+)\b",
    # legal
    r"\b(lawsuit|attorney|lawyer|legal advice|sued|sue|court|verdict|indict\w+|felony|custody|divorce|settlement)\b",
    # finance
    r"\b(invest\w*|stock market|stocks?|crypto\w*|bitcoin|ethereum|etf|portfolio|mortgage|loan|loans|taxes|dividend\w*|retirement|forex|trading|hedge fund)\b",
    # politics
    r"\b(election|president|congress|senate|democrat\w*|republican\w*|vote|voting|ballot|trump|biden|parliament|immigration)\b",
]
_SENSITIVE = re.compile("|".join(SENSITIVE_PATTERNS), re.I)


def is_sensitive(*texts: str) -> bool:
    """True when any text touches health, legal, finance or politics (no synthetic voice then)."""
    return any(_SENSITIVE.search(t or "") for t in texts)


# ---------------------------------------------------------------------------
# Kokoro

_kokoro = None


def kokoro_ready(progress=None) -> bool:
    """True when kokoro-onnx imports and its model files are (or can be) in place."""
    try:
        import kokoro_onnx  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    try:
        from ..models import registry, specs

        for spec in (specs.KOKORO_MODEL, specs.KOKORO_VOICES):
            registry.ensure(spec, progress or (lambda f, m: None))
        return True
    except Exception:  # noqa: BLE001 - offline first run: no voice, clip still ships
        return False


def _get_kokoro():
    global _kokoro
    if _kokoro is None:
        from kokoro_onnx import Kokoro

        from ..models import registry, specs

        _kokoro = Kokoro(str(registry.model_path(specs.KOKORO_MODEL)), str(registry.model_path(specs.KOKORO_VOICES)))
    return _kokoro


def _write_wav(samples, sample_rate: int, out: Path) -> None:
    import numpy as np

    pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(out), "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(int(sample_rate))
        fh.writeframes(pcm.tobytes())


def _kokoro_speech(text: str, voice: str, out: Path) -> bool:
    try:
        samples, rate = _get_kokoro().create(text, voice=voice, speed=1.0, lang="en-us")
        _write_wav(samples, rate, out)
        return True
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# System voices

def system_backend() -> str | None:
    if sys.platform == "darwin" and shutil.which("say"):
        return "say"
    if os.name == "nt" and (shutil.which("powershell") or shutil.which("pwsh")):
        return "sapi"
    if shutil.which("espeak-ng"):
        return "espeak-ng"
    return None


_PS = (
    "Add-Type -AssemblyName System.Speech; "
    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
    "$s.SetOutputToWaveFile($env:AUTOCLIP_TTS_OUT); "
    "$s.Speak($env:AUTOCLIP_TTS_TEXT); $s.Dispose()"
)


def _system_speech(text: str, out: Path) -> bool:
    kind = system_backend()
    try:
        if kind == "say":
            return subprocess.run(["say", "-o", str(out), "--", text], capture_output=True, timeout=120).returncode == 0
        if kind == "sapi":
            exe = shutil.which("powershell") or shutil.which("pwsh")
            env = {**os.environ, "AUTOCLIP_TTS_OUT": str(out), "AUTOCLIP_TTS_TEXT": text}
            return subprocess.run([exe, "-NoProfile", "-Command", _PS], env=env, capture_output=True, timeout=120).returncode == 0
        if kind == "espeak-ng":
            return subprocess.run(["espeak-ng", "-w", str(out), text], capture_output=True, timeout=120).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
    return False


# ---------------------------------------------------------------------------

def available(engine: str) -> bool:
    if engine == "kokoro":
        return kokoro_ready()
    if engine == "system":
        return system_backend() is not None
    return False


def probe_duration(path: Path) -> float:
    from ..render import ffmpeg_bin

    try:
        proc = subprocess.run(
            [ffmpeg_bin.ffprobe(), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        return float(proc.stdout.strip() or 0.0)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0.0


def synthesize(text: str, out_wav: Path, engine: str = "kokoro", voice: str = "af_heart") -> dict | None:
    """Speak `text` into a 48 kHz mono wav; {"engine","voice","duration"} when the
    result is 3 to 8 s long, else None (and no file is left behind)."""
    from ..render import ffmpeg_bin

    text = text.strip()
    if not text:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / ("raw.aiff" if engine == "system" and system_backend() == "say" else "raw.wav")
        if engine == "kokoro":
            ok = kokoro_ready() and _kokoro_speech(text, voice, raw)
        elif engine == "system":
            ok = _system_speech(text, raw)
        else:
            ok = False
        if not ok or not raw.exists():
            return None
        proc = subprocess.run(
            [
                ffmpeg_bin.ffmpeg(), "-y", "-v", "error", "-i", str(raw),
                "-af", "silenceremove=start_periods=1:start_threshold=-50dB,areverse,silenceremove=start_periods=1:start_threshold=-50dB,areverse",
                "-ac", "1", "-ar", "48000", str(out_wav),
            ],
            capture_output=True, timeout=120,
        )
    if proc.returncode != 0 or not out_wav.exists():
        return None
    dur = probe_duration(out_wav)
    if not (VO_MIN_S <= dur <= VO_MAX_S):
        out_wav.unlink(missing_ok=True)
        return None
    return {"engine": engine, "voice": voice if engine == "kokoro" else (system_backend() or "system"), "duration": round(dur, 2)}
