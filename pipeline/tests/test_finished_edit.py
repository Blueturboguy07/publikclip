"""Finished vertical edits (options.finished_edit): used whole, full frame, no second captions."""

from types import SimpleNamespace

import numpy as np

from publikclip_pipeline.autoclip_profile import cards, finished
from publikclip_pipeline.autoclip_profile import stage as stage_mod
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.jobs.queue import StageError
from headline_answers import answers_headlines

PROBE = {"width": 1080, "height": 1920, "duration_sec": 33.0}
PLAN = {
    "sendability": 6, "niche_fit": 8, "payoff_complete": 6, "payoff_sentence": -1, "violates_brief": False,
    "sponsor_read": False, "sensitive_topic": False, "card_adds_info": True, "keep_pauses": [],
    "context_card": "Kabam's Marvel fighting game for phones", "card_proof": "Kabam's Marvel logo over a phone game", "vo_line": "", "vo_position": "hook",
    "hook_variants": {"bold_claim": "These champions are really playable"},
}


def _run(monkeypatch, tmp_path, plan=None, probe=None, **opts):
    seen = {}

    class Client:
        @answers_headlines
        def generate_json(self, prompt, schema, images=None):
            seen.update(prompt=prompt, images=images)
            return dict(PLAN, **(plan or {}))

    monkeypatch.setattr(stage_mod, "_make_client", lambda *_: Client())
    monkeypatch.setattr(finished, "sample_frames", lambda *a, **k: [np.zeros((192, 108, 3), np.uint8)])
    prior = {
        "ingest": {"media_path": "x/bloxclips_0acc463ec62b_MCOC_Hulk_Variants.mp4", "probe": probe or PROBE},
        "diarize": {"segments": []}, "events": {"timeline": []},
        "score": {"clips": [{"start": 0, "end": 12, "score": 0.2}, {"start": 12, "end": 24, "score": 0.6}]},
    }
    settings = SimpleNamespace(
        autoclip={"finished_edit": True, "title": "MCOC", **opts}, llm_mode="claude", caption_preset="")
    ctx = SimpleNamespace(prior=prior, settings=settings, job_dir=tmp_path, emit=lambda *a, **k: None)
    return stage_mod.AutoclipStage().run(ctx), seen


def test_applies_only_to_short_vertical_files_and_only_when_asked():
    on, off = AutoclipOptions(finished_edit=True), AutoclipOptions()
    assert finished.applies(on, PROBE)
    assert not finished.applies(off, PROBE)
    assert not finished.applies(on, {**PROBE, "width": 1920, "height": 1080})
    assert not finished.applies(on, {**PROBE, "duration_sec": 200.0})
    assert not finished.applies(on, None)


def test_whole_file_is_one_clip_with_hook_then_card(monkeypatch, tmp_path):
    # HS1: info_card is off unless requested; switch it on to verify hook-then-card placement.
    out, seen = _run(monkeypatch, tmp_path, info_card=True)
    assert out["finished_edit"] and out["order"] == [1] and list(out["rejected"]) == ["0"]
    u = out["units"]["1"]
    assert (u["start"], u["end"]) == (0.0, 33.0) and u["finished_edit"]
    assert u["hook_overlay"]["text"] == "These champions are really playable"
    assert u["card"]["start"] > u["hook_overlay"]["end"]  # never hidden behind the hook
    assert u["layer_types"] == ["card"]
    assert seen["images"] and "MCOC Hulk Variants" in seen["prompt"]


def test_rules_still_hold(monkeypatch, tmp_path):
    for plan, probe, opts, why in (
        ({"violates_brief": True}, None, {}, "violates_brief"),
        # HS1: info_card is off unless requested; switch it on for card and legacy hook refusals.
        ({"card_adds_info": False}, None, {"info_card": True}, "originality_gate"),
        ({"hook_variants": {}}, None, {"info_card": True}, "no_valid_hook_text"),
        ({}, {**PROBE, "duration_sec": 28.0}, {"min_length_s": 30.0}, "too_short"),
    ):
        try:
            _run(monkeypatch, tmp_path, plan, probe, **opts)
        except StageError as err:
            assert why in str(err) and "no clip passed the profile rules" in str(err)
        else:
            raise AssertionError(why)


def test_camera_keeps_the_full_frame(tmp_path):
    from publikclip_pipeline.camera.stage import CameraStage

    (tmp_path / "scenes.json").write_text("[4.0]")
    ctx = SimpleNamespace(job_dir=tmp_path, settings=SimpleNamespace(camera=SimpleNamespace()))
    out = CameraStage._full_frame(ctx, {"units": {"0": {"start": 0.0, "end": 10.0}}, "options_fingerprint": "f"}, 1080, 1920)
    import json

    traj = json.loads(open(out["trajectories"]["0"]).read())
    assert set(map(tuple, traj["frames"])) == {(0.0, 0.0, 1080.0, 1920.0)}
    assert len(traj["frames"]) == 10 * traj["fps"] and traj["cuts"] == [4 * traj["fps"]] and traj["punches"] == []


def test_text_goes_where_the_picture_is_calm():
    frame = np.zeros((1920, 1080, 3), np.uint8)
    assert finished.pick_spot([frame]) == finished.SPOTS[0]
    noise = np.random.default_rng(1).integers(0, 255, (300, 1080, 3), np.uint8)
    frame[170:470] = noise
    assert finished.pick_spot([frame]) == finished.SPOTS[1]


def test_hook_position_moves_with_center_y():
    a = cards.hook_dialogue("Look at this", "bold_claim", 0, 2)
    b = cards.hook_dialogue("Look at this", "bold_claim", 0, 2, center_y=1330)
    assert a != b and a == cards.hook_dialogue("Look at this", "bold_claim", 0, 2, center_y=cards.HOOK_CENTER_Y)


def test_long_cards_get_a_box():
    pool = ["headline", "chip"]
    assert finished.card_style("headline", "one two three four five six seven", pool) == "chip"
    assert finished.card_style("headline", "short card text", pool) == "headline"
    assert finished.card_style("banner", "one two three four five six seven", pool) == "banner"
