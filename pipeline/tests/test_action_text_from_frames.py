"""Wordless action clips: hook and card come from the clip's own frames, not from ready-made gaming lines."""

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from publikclip_pipeline.autoclip_profile import finished
from publikclip_pipeline.autoclip_profile import stage as stage_mod
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.jobs.queue import StageError
from test_finished_edit import PLAN
from headline_answers import answers_headlines


def _run(monkeypatch, plans, **opts):
    calls = []

    class Client:
        @answers_headlines
        def generate_json(self, prompt, schema, images=None):
            calls.append((prompt, images))
            return dict(PLAN, **plans[len(calls) - 1])

    def no_probe(*_a, **_k):
        raise RuntimeError("no media")

    monkeypatch.setattr(stage_mod, "_make_client", lambda *_: Client())
    monkeypatch.setattr(stage_mod.probe_mod.Probe, "load", no_probe)
    monkeypatch.setattr(finished, "sample_frames", lambda *a, **k: [np.zeros((108, 192, 3), np.uint8)])
    ingest = {"media_path": "x/flip.mp4", "probe": {"width": 1920, "height": 1080, "duration_sec": 60.0}}
    score = {"clips": [{"start": 0, "end": 14, "score": 0.9}, {"start": 1, "end": 15, "score": 0.8},
                       {"start": 30, "end": 44, "score": 0.7}]}
    ctx = SimpleNamespace(settings=SimpleNamespace(llm_mode="claude", caption_preset="", autoclip={}),
                          job_dir=Path("."), emit=lambda *a, **k: None)
    options = AutoclipOptions(title="Baseball edits", action_text_from_frames=True, min_length_s=8, **opts)
    return stage_mod.AutoclipStage()._run_action(ctx, options, ingest, score), calls


def test_texts_come_from_frames_and_a_double_moment_costs_no_call(monkeypatch):
    # HS1: info_card is off unless requested; switch it on to verify card placement and duplicate skip.
    out, calls = _run(monkeypatch, [{}, {"hook_variants": {"bold_claim": "Backflip catch at the wall"}}], info_card=True)
    assert out["order"] == [0, 2] and out["rejected"]["1"]["reasons"] == ["duplicate_moment"]
    assert len(calls) == 2 and all(images for _p, images in calls) and out["llm_calls"] == 2
    u = out["units"]["2"]
    assert u["mode"] == "action" and u["text_from_frames"] and u["layer_types"] == ["card"]
    assert u["hook_overlay"]["text"] == "Backflip catch at the wall"
    assert u["card"]["start"] > u["hook_overlay"]["end"] and u["card"]["style"] == u["card_style"]


def test_a_clip_that_shows_nothing_is_refused(monkeypatch):
    # HS1: info_card is off unless requested; switch it on to verify card_adds_info=False refusal.
    out, _ = _run(monkeypatch, [{"violates_brief": True}, {}], info_card=True)
    assert out["order"] == [2] or out["order"] == [1]
    assert out["rejected"]["0"]["reasons"] == ["violates_brief"]
    with pytest.raises(StageError, match="no action clip passed"):
        _run(monkeypatch, [{"card_adds_info": False}] * 3, info_card=True)


def test_the_option_is_left_out_of_the_record_when_off():
    assert "action_text_from_frames" not in AutoclipOptions().to_json()
    assert AutoclipOptions(action_text_from_frames=True).to_json()["action_text_from_frames"] is True
