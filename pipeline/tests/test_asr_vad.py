"""TRANSCRIBE's voice detector needs no network (Dec 2026 blind test, Mac:
"Could not load the small speech model: HTTP Error 403: rate limit
exceeded").

whisperX's ``vad_method="silero"`` loads Silero through
``torch.hub.load('snakers4/silero-vad')``, whose first run asks the GitHub
API (60 requests an hour per address without a token). The app now ships the
model (vendor/silero_vad) and hands it to whisperX as ``vad_model``.

The cases run in a subprocess: they import the real whisperx, pyannote and
speechbrain, and a test process must not keep those (see
test_speechbrain_lazy_windows.py for why)."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("whisperx")

PIPELINE_DIR = Path(__file__).resolve().parents[1]

NO_NETWORK = r"""
import socket, sys, urllib.error, urllib.request, warnings
warnings.filterwarnings("ignore")
from publikclip_pipeline import compat
compat.harden_speechbrain_lazy_modules(import_if_missing=True)
import torch, torch.hub

def refuse(*a, **k):
    raise urllib.error.HTTPError("https://api.github.com/repos/snakers4/silero-vad/branches",
                                 403, "rate limit exceeded", {}, None)
torch.hub.load = refuse
urllib.request.urlopen = refuse
def no_socket(*a, **k):
    raise OSError("network is off in this test")
socket.create_connection = no_socket
"""

OLD_PATH = NO_NETWORK + r"""
from whisperx.vads import Silero
try:
    Silero(vad_onset=0.5, chunk_size=30)
except Exception as err:
    print("OLD PATH FAILED:", err)
"""

NEW_PATH = NO_NETWORK + r"""
import numpy as np
from publikclip_pipeline.asr.vad import bundled_vad
vad = bundled_vad()
sr = 16000
t = np.arange(sr * 6) / sr
# 2 s silence, 2 s of a voiced, vowel-like buzz, 2 s silence
buzz = sum(np.sin(2 * np.pi * f * t) / (k + 1) for k, f in enumerate((140, 280, 420, 700, 1100)))
audio = np.where((t > 2) & (t < 4), buzz * 0.3 * (1 + 0.5 * np.sin(2 * np.pi * 4 * t)), 0.0).astype(np.float32)
segments = vad({"waveform": audio, "sample_rate": sr})
print("NEW PATH OK", len(segments), [(round(s.start, 1), round(s.end, 1)) for s in segments])
merged = vad.merge_chunks(segments, 30, onset=0.5, offset=0.363)
print("MERGE OK", len(merged))
"""


def _run(script: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(PIPELINE_DIR), "PYTHONWARNINGS": "ignore"}
    return subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=600)


def test_whisperx_own_silero_path_needs_github_and_fails_on_a_403():
    out = _run(OLD_PATH)
    assert "OLD PATH FAILED" in out.stdout, out.stderr[-2000:]
    assert "rate limit exceeded" in out.stdout


def test_bundled_voice_detector_loads_and_runs_with_no_network():
    out = _run(NEW_PATH)
    assert out.returncode == 0, out.stderr[-3000:]
    assert "NEW PATH OK" in out.stdout and "MERGE OK" in out.stdout


def test_bundled_model_is_the_pinned_silero_v6_2_3_file():
    from publikclip_pipeline.vendor.silero_vad import utils_vad

    digest = hashlib.sha256(utils_vad.JIT_PATH.read_bytes()).hexdigest()
    assert digest == utils_vad.JIT_SHA256
