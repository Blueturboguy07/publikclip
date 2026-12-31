"""Speech recognition on an NVIDIA GPU, with the CPU doing the job whenever the GPU cannot."""

from __future__ import annotations

import sys
import types

import pytest
from test_asr_fallback import GIB, _fake_whisperx, _home, _run  # noqa: F401 - _home is an autouse fixture

from publikclip_pipeline import config
from publikclip_pipeline.asr import stage as asr_stage


def _devices(wx, cuda_error: str | None = None) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    plain = wx.load_model

    def load_model(name, device, compute_type, vad_method=None, vad_model=None, vad_options=None):
        seen.append((device, compute_type))
        if device == "cuda" and cuda_error:
            raise RuntimeError(cuda_error)
        return plain(name, device, compute_type, vad_method=vad_method, vad_model=vad_model, vad_options=vad_options)

    wx.load_model = load_model
    return seen


def test_the_gpu_is_used_when_it_is_ready(tmp_path, monkeypatch):
    wx = _fake_whisperx({})
    seen = _devices(wx)
    monkeypatch.setattr(asr_stage, "gpu_ready", lambda: True)
    out, _ = _run(tmp_path, monkeypatch, wx, available=2 * GIB)
    assert seen == [("cuda", "int8_float16")]
    assert (out["device"], out["model"], out["model_fallback"], out["gpu_error"]) == ("cuda", "large-v3-turbo", False, None)
    assert out["word_count"] == 3


@pytest.mark.parametrize("error", ["CUDA failed with error out of memory", "Library cublas64_12.dll is not found or cannot be loaded"])
def test_a_gpu_failure_falls_back_to_the_cpu(tmp_path, monkeypatch, error):
    wx = _fake_whisperx({})
    seen = _devices(wx, error)
    monkeypatch.setattr(asr_stage, "gpu_ready", lambda: True)
    out, messages = _run(tmp_path, monkeypatch, wx, available=12 * GIB)
    assert seen == [("cuda", "int8_float16"), ("cpu", "int8")]
    assert (out["device"], out["compute_type"], out["gpu_error"]) == ("cpu", "int8", error)
    assert any("using the CPU" in m for m in messages)


def test_the_gpu_needs_the_library_a_device_and_no_opt_out(monkeypatch):
    ct2 = types.ModuleType("ctranslate2")
    ct2.get_cuda_device_count = lambda: 1
    monkeypatch.setitem(sys.modules, "ctranslate2", ct2)
    monkeypatch.setattr(asr_stage.os, "add_dll_directory", lambda p: None, raising=False)
    monkeypatch.setenv("PATH", "x")
    monkeypatch.delenv("PUBLIKCLIP_ASR_DEVICE", raising=False)
    assert asr_stage.gpu_ready() is False  # no library in the home folder
    libs = config.home_dir() / "cuda"
    libs.mkdir(parents=True)
    (libs / "cublas64_12.dll").write_bytes(b"")
    assert asr_stage.gpu_ready() is True
    ct2.get_cuda_device_count = lambda: 0
    assert asr_stage.gpu_ready() is False
    ct2.get_cuda_device_count = lambda: 1
    monkeypatch.setenv("PUBLIKCLIP_ASR_DEVICE", "cpu")
    assert asr_stage.gpu_ready() is False
