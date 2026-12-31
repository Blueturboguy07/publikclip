"""Spec tests for ROUND-SPEC.md: sibling clips of one run are not perceptual-hash
duplicates of each other.

Rules covered:
- Rule 1: A rendered clip is excluded as ``duplicate_phash`` only when its hash matches
  one of the hashes passed in from outside (``known_phashes`` in the options). A match
  against another clip rendered in the same run does not exclude it.
- Rule 2: Each clip's record still carries its ``phash`` and ``phash_frames`` as today.
  The nearest-distance value recorded per clip (``evidence.nearest_posted_hash_distance``)
  keeps counting sibling clips, so the similarity stays visible in the record.
- Rule 3: A clip matching a ``known_phashes`` entry is excluded exactly as today.

Expected lines covered:
- Two clips in one run with identical hashes and no ``known_phashes``: both kept,
  neither excluded.
- Same, with the hash also in ``known_phashes``: both excluded ``duplicate_phash``.
- One clip matching ``known_phashes`` within the distance, a sibling not matching:
  only the first excluded.

Written strictly from ROUND-SPEC.md and existing test helpers/public contracts.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import numpy as np
import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import phash
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin, renderer
from publikclip_pipeline.render.stage import RenderStage
from publikclip_pipeline.scoring import llm as llm_mod

from tests.test_tighten_render import _FixedStage, _WindowCameraStage
from tests.test_tighten_stage import (
    BRIEF_TEXT,
    CLEAN_FOLLOW,
    CLEAN_FOURTH,
    CLEAN_HOOK,
    CLEAN_THIRD,
    _FakeSpokenClient,
    _score_clip,
    build_curves,
    make_sentence,
)
from tests.test_viral_round1 import (
    GENERIC_TITLE,
    SRC_H,
    SRC_W,
    _PATTERNS,
    _need_ffmpeg,
    build_source,
    distinct_seeds,
    kept_outputs,
    music_audio,
    pattern,
    plan_music,
    render_prior,
)

HEX16_RE = re.compile(r"^[0-9a-f]{16}$")


@pytest.fixture(scope="module", autouse=True)
def module_home(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    orig_path = os.environ.get("PATH")
    orig_vt_checked = renderer._vt_checked  # noqa: SLF001
    mp.setenv("PUBLIKCLIP_HOME", str(tmp_path_factory.mktemp("phash_home")))
    try:
        yield
    finally:
        mp.undo()
        if orig_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = orig_path
        ffmpeg_bin.resolve.cache_clear()
        renderer._vt_checked = orig_vt_checked  # noqa: SLF001


def _flip_bits(hex_hash: str, n_bits: int, *, avoid_mask: int = 0) -> str:
    """Return a 16-hex-char hash with exactly ``n_bits`` flipped away from ``hex_hash``,
    avoiding any bit positions set in ``avoid_mask``."""
    val = int(hex_hash, 16)
    mask = 0
    picked = 0
    for bit in range(64):
        b = 1 << bit
        if avoid_mask & b:
            continue
        mask |= b
        picked += 1
        if picked == n_bits:
            break
    assert picked == n_bits, f"could not pick {n_bits} free bits"
    out = f"{val ^ mask:016x}"
    assert phash.hamming(hex_hash, out) == n_bits
    return out


def _by_clip(result: dict) -> dict[int, dict]:
    return {int(o["clip"]): o for o in result["outputs"]}


def _assert_phash_fields(entry: dict) -> None:
    """Assert Rule 2 record fields: valid phash, matching evidence.phash, non-empty phash_frames."""
    h = entry.get("phash")
    assert isinstance(h, str) and HEX16_RE.match(h), f"bad phash: {h!r}"
    assert entry["evidence"].get("phash") == h
    frames = entry.get("phash_frames")
    assert isinstance(frames, list) and len(frames) >= 1, f"bad phash_frames: {frames!r}"
    for fh in frames:
        assert isinstance(fh, str) and HEX16_RE.match(fh), f"bad frame hash: {fh!r}"


def _assert_kept(entry: dict) -> None:
    assert entry["excluded"] is False, entry
    assert entry["exclude_reason"] is None, entry
    assert entry["duplicate_of"] is None, entry
    judge = entry["evidence"]["judge"]
    assert judge["originality_pass"] is True, judge
    assert "duplicate_phash" not in judge["reasons"], judge
    _assert_phash_fields(entry)


def _assert_excluded_duplicate(entry: dict, *, expected_dup_of: str | None = None) -> None:
    assert entry["excluded"] is True, entry
    assert entry["exclude_reason"] == "duplicate_phash", entry
    if expected_dup_of is not None:
        assert entry["duplicate_of"] == expected_dup_of, entry
    else:
        assert entry["duplicate_of"] is not None, entry
    judge = entry["evidence"]["judge"]
    assert judge["originality_pass"] is False, judge
    assert "duplicate_phash" in judge["reasons"], judge
    _assert_phash_fields(entry)


def _render_music(media: Path, audio: np.ndarray, moments: list[tuple[float, float, float]], **extra_opts) -> dict:
    opts = {
        "max_clips": max(4, len(moments) + 1),
        "title": GENERIC_TITLE,
        "hook_overlay": False,
        "min_length_s": 6.0,
        **extra_opts,
    }
    prior = plan_music(media, audio, opts, moments=moments)
    return render_prior(prior)


@pytest.fixture(scope="module")
def media_kit(tmp_path_factory):
    """Build reusable synthetic sources and probe their true rendered perceptual hashes:
    - seed_a: base texture
    - seed_b: strongly distinct texture (Hamming distance > 10 from seed_a)
    - seed_near: centre-perturbed seed_a (0 < Hamming distance <= 10 from seed_a)
    """
    _need_ffmpeg()
    root = tmp_path_factory.mktemp("phash_media")
    seed_a, seed_b = distinct_seeds(2)
    seed_near = 99991
    base = pattern(seed_a, SRC_W, SRC_H).copy()
    perturbed = base.copy()
    perturbed[65:105, 215:245] = 230.0  # distance about 4: room for encoder differences between machines
    mp = pytest.MonkeyPatch()
    mp.setitem(_PATTERNS, (seed_near, SRC_W, SRC_H), perturbed)
    try:
        audio_44 = music_audio(44.0, loud=[(0.0, None, 1.0)], seed=9)
        audio_60 = music_audio(60.0, loud=[(0.0, None, 1.0)], seed=9)

        # Two identical windows: [2..12] (a) and [28..38] (a)
        same2 = build_source(
            root / "same2.mp4",
            total_s=44.0,
            shots=[(0.0, 14.0, ("tex", seed_a)), (14.0, 24.0, ("tex", seed_b)), (24.0, 44.0, ("tex", seed_a))],
            audio=audio_44,
        )
        # Three identical windows: [2..12] (a), [18..28] (a), [36..46] (a)
        same3 = build_source(
            root / "same3.mp4",
            total_s=60.0,
            shots=[(0.0, 60.0, ("tex", seed_a))],
            audio=audio_60,
        )
        # Two identical windows plus one distinct survivor: [2..12] (a), [18..28] (a), [36..46] (b)
        same2_plus_b = build_source(
            root / "same2_plus_b.mp4",
            total_s=60.0,
            shots=[(0.0, 16.0, ("tex", seed_a)), (16.0, 32.0, ("tex", seed_a)), (32.0, 60.0, ("tex", seed_b))],
            audio=audio_60,
        )
        # Two distinct windows: [2..12] (a) and [20..30] (b)
        diff2 = build_source(
            root / "diff2.mp4",
            total_s=44.0,
            shots=[(0.0, 14.0, ("tex", seed_a)), (14.0, 44.0, ("tex", seed_b))],
            audio=audio_44,
        )
        # Two near-duplicate windows (0 < dist <= 10): [2..12] (a) and [28..38] (near)
        near2 = build_source(
            root / "near2.mp4",
            total_s=44.0,
            shots=[(0.0, 14.0, ("tex", seed_a)), (14.0, 24.0, ("tex", seed_b)), (24.0, 44.0, ("tex", seed_near))],
            audio=audio_44,
        )
        # Reversed near-duplicate windows: [2..12] (near) and [28..38] (a)
        near2_rev = build_source(
            root / "near2_rev.mp4",
            total_s=44.0,
            shots=[(0.0, 14.0, ("tex", seed_near)), (14.0, 24.0, ("tex", seed_b)), (24.0, 44.0, ("tex", seed_a))],
            audio=audio_44,
        )

        # Probe exact rendered hashes individually (1 clip per run so dedupe cannot interfere).
        h_a = _render_music(diff2, audio_44, [(2.0, 12.0, 0.9)])["outputs"][0]["phash"]
        h_b = _render_music(diff2, audio_44, [(20.0, 30.0, 0.9)])["outputs"][0]["phash"]
        h_near = _render_music(near2, audio_44, [(28.0, 38.0, 0.9)])["outputs"][0]["phash"]

        dist_ab = phash.hamming(h_a, h_b)
        dist_an = phash.hamming(h_a, h_near)
        assert dist_ab > 15, f"expected distinct textures, got dist={dist_ab}"
        assert 0 < dist_an <= 10, f"expected near texture within default max distance 10, got dist={dist_an}"

        yield {
            "root": root,
            "seed_a": seed_a,
            "audio_44": audio_44,
            "audio_60": audio_60,
            "same2": same2,
            "same3": same3,
            "same2_plus_b": same2_plus_b,
            "diff2": diff2,
            "near2": near2,
            "near2_rev": near2_rev,
            "h_a": h_a,
            "h_b": h_b,
            "h_near": h_near,
            "dist_ab": dist_ab,
            "dist_an": dist_an,
        }
    finally:
        mp.undo()


# ---------------------------------------------------------------------------
# Expected 1 & Rule 1: sibling clips of one run are not duplicates of each other
# ---------------------------------------------------------------------------


def test_expected1_two_identical_siblings_no_known_phashes_both_kept(media_kit):
    """Expected 1: Two clips in one run with identical hashes and no known_phashes -> both kept, neither excluded."""
    result = _render_music(
        media_kit["same2"],
        media_kit["audio_44"],
        [(2.0, 12.0, 0.9), (28.0, 38.0, 0.8)],
    )
    outs = _by_clip(result)
    assert set(outs) == {0, 1}
    assert len(kept_outputs(result)) == 2
    _assert_kept(outs[0])
    _assert_kept(outs[1])
    assert outs[0]["phash"] == outs[1]["phash"] == media_kit["h_a"]
    assert phash.hamming(outs[0]["phash"], outs[1]["phash"]) == 0
    assert outs[0]["evidence"]["nearest_posted_hash_distance"] is None
    assert outs[1]["evidence"]["nearest_posted_hash_distance"] in (None, 0)


def test_rule1_three_identical_siblings_no_known_phashes_all_kept(media_kit):
    """Rule 1: Three clips in one run with identical hashes and no known_phashes -> all three kept."""
    result = _render_music(
        media_kit["same3"],
        media_kit["audio_60"],
        [(2.0, 12.0, 0.9), (18.0, 28.0, 0.8), (36.0, 46.0, 0.7)],
    )
    outs = _by_clip(result)
    assert set(outs) == {0, 1, 2}
    assert len(kept_outputs(result)) == 3
    for cid in (0, 1, 2):
        _assert_kept(outs[cid])
        assert outs[cid]["phash"] == media_kit["h_a"]


def test_rule1_near_duplicate_siblings_within_max_distance_both_kept(media_kit):
    """Rule 1: Two sibling clips with 0 < Hamming distance <= phash_max_distance and no known_phashes -> both kept."""
    result = _render_music(
        media_kit["near2"],
        media_kit["audio_44"],
        [(2.0, 12.0, 0.9), (28.0, 38.0, 0.8)],
    )
    outs = _by_clip(result)
    assert set(outs) == {0, 1}
    assert len(kept_outputs(result)) == 2
    _assert_kept(outs[0])
    _assert_kept(outs[1])
    assert phash.hamming(outs[0]["phash"], outs[1]["phash"]) == media_kit["dist_an"]


def test_rule1_identical_siblings_with_non_matching_known_phashes_both_kept(media_kit):
    """Rule 1: Two identical siblings when known_phashes contains only distant hashes -> both kept."""
    h_far = _flip_bits(media_kit["h_a"], 20)
    result = _render_music(
        media_kit["same2"],
        media_kit["audio_44"],
        [(2.0, 12.0, 0.9), (28.0, 38.0, 0.8)],
        known_phashes=[h_far],
    )
    outs = _by_clip(result)
    assert set(outs) == {0, 1}
    assert len(kept_outputs(result)) == 2
    _assert_kept(outs[0])
    _assert_kept(outs[1])
    assert outs[0]["evidence"]["nearest_posted_hash_distance"] == 20


def test_rule1_sibling_exact_phash_max_distance_boundary_both_kept(media_kit):
    """Rule 1: Siblings at exact phash_max_distance (dist == phash_max_distance) with no known_phashes -> both kept."""
    dist = media_kit["dist_an"]
    result = _render_music(
        media_kit["near2"],
        media_kit["audio_44"],
        [(2.0, 12.0, 0.9), (28.0, 38.0, 0.8)],
        phash_max_distance=dist,
    )
    outs = _by_clip(result)
    assert set(outs) == {0, 1}
    assert len(kept_outputs(result)) == 2
    _assert_kept(outs[0])
    _assert_kept(outs[1])
    assert outs[1]["evidence"]["nearest_posted_hash_distance"] == dist


def test_rule1_spoken_static_two_clips_different_moments_both_kept(media_kit, tmp_path, monkeypatch):
    """Real-footage podcast scenario: two non-overlapping spoken clips from a static source
    reach the renderer in one run with matching frame hashes -> both kept, neither excluded."""
    sub = tmp_path / "spoken_static"
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    class MatchingCardClient(_FakeSpokenClient):
        def _plan_entry(self, idx, payoff_sentence):
            return {**super()._plan_entry(idx, payoff_sentence), "context_card": "The last guess is still missing"}

    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: MatchingCardClient())
    monkeypatch.setattr(registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    if not ffmpeg_bin.supports_captions():
        pytest.skip("libass subtitles filter required for spoken clips")

    # HS12: captions are part of the pixels hashed. Use the same dialogue at two
    # separate source moments so the captions and background match.
    w_all: list[dict] = []
    t = 2.0
    for text in (CLEAN_HOOK, CLEAN_FOLLOW, CLEAN_THIRD, CLEAN_FOURTH):
        sw, end_t = make_sentence(text, t)
        w_all.extend(sw)
        t = end_t + 0.15
    clip0_end = end_t

    t = 28.0
    for text in (CLEAN_HOOK, CLEAN_FOLLOW, CLEAN_THIRD, CLEAN_FOURTH):
        sw, end_t = make_sentence(text, t)
        w_all.extend(sw)
        t = end_t + 0.15
    clip1_end = end_t

    duration = max(55.0, clip1_end + 5.0)
    curves_path = sub / "curves.json"
    curves_path.write_text(json.dumps(build_curves(w_all, duration)))

    # Reuse the static single-texture source (60 s of seed_a).
    media = media_kit["same3"]
    clips = [
        _score_clip(2.0, clip0_end + 0.2, score=0.92, summary="first podcast moment"),
        _score_clip(28.0, clip1_end + 0.2, score=0.84, summary="second podcast moment"),
    ]
    opts = {
        "min_length_s": 8.0,
        "max_clips": 4,
        "two_layer_share": 0.0,
        "brief_text": BRIEF_TEXT,
        "hook_overlay": False,
        "info_card": True,  # HS1: originality when the headline is disabled.
        "tighten": False,
    }
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

    word_end = float(w_all[-1]["end"])
    stages = [
        _FixedStage(
            "ingest",
            {
                "media_path": str(media),
                "title": "Podcast Static Two-Tile",
                "probe": {"duration_sec": 60.0, "width": SRC_W, "height": SRC_H},
            },
        ),
        _FixedStage(
            "asr",
            {
                "mode": "speech",
                "segments": [{"start": 0.0, "end": word_end, "words": w_all}],
                "word_count": len(w_all),
            },
        ),
        _FixedStage(
            "diarize",
            {"segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": w_all}]},
        ),
        _FixedStage("events", {"timeline": [], "curves_path": str(curves_path)}),
        _FixedStage(
            "candidates",
            {
                "candidates": [
                    {"start": c["start"], "end": c["end"], "curve_score": 0.85, "channel_scores": {}}
                    for c in clips
                ]
            },
        ),
        _FixedStage("score", {"clips": clips}),
        AutoclipStage(),
        _WindowCameraStage(shift_after_s=None),
        RenderStage(),
    ]
    stage_results = queue.run_stages(job, stages, lambda *_a: None)
    assert len(stage_results["autoclip"]["order"]) == 2, stage_results["autoclip"]
    render_data = stage_results["render"]
    outs = render_data["outputs"]
    assert len(outs) == 2
    assert phash.hamming(outs[0]["phash"], outs[1]["phash"]) <= 10
    assert len(kept_outputs(render_data)) == 2
    for o in outs:
        assert o["excluded"] is False, o
        assert o["exclude_reason"] is None, o
        assert o["duplicate_of"] is None, o
        assert "duplicate_phash" not in o["evidence"]["judge"]["reasons"]
        _assert_phash_fields(o)


# ---------------------------------------------------------------------------
# Rule 2: phash, phash_frames, and nearest_posted_hash_distance keep counting siblings
# ---------------------------------------------------------------------------


def test_rule2_near_sibling_distance_recorded_with_no_known_phashes(media_kit):
    """Rule 2: With no known_phashes, a second sibling within phash_max_distance is kept
    AND its nearest_posted_hash_distance still records the Hamming distance to the earlier sibling."""
    result = _render_music(
        media_kit["near2"],
        media_kit["audio_44"],
        [(2.0, 12.0, 0.9), (28.0, 38.0, 0.8)],
    )
    outs = _by_clip(result)
    assert len(kept_outputs(result)) == 2
    _assert_kept(outs[0])
    _assert_kept(outs[1])
    assert outs[0]["evidence"]["nearest_posted_hash_distance"] is None
    assert outs[1]["evidence"]["nearest_posted_hash_distance"] == media_kit["dist_an"]


def test_rule2_sibling_closer_than_known_phashes_sets_nearest_distance(media_kit):
    """Rule 2: When an earlier sibling is closer than every known_phashes entry,
    nearest_posted_hash_distance records the sibling distance, while both clips stay kept."""
    h_a, h_near = media_kit["h_a"], media_kit["h_near"]
    diff_mask = int(h_a, 16) ^ int(h_near, 16)
    # Flip 20 bits where h_a and h_near agree -> dist(h_a, h_far) == 20, dist(h_near, h_far) == 20 + dist_an.
    h_far = _flip_bits(h_a, 20, avoid_mask=diff_mask)
    assert phash.hamming(h_a, h_far) == 20
    assert phash.hamming(h_near, h_far) == 20 + media_kit["dist_an"]

    result = _render_music(
        media_kit["near2"],
        media_kit["audio_44"],
        [(2.0, 12.0, 0.9), (28.0, 38.0, 0.8)],
        known_phashes=[h_far],
    )
    outs = _by_clip(result)
    assert len(kept_outputs(result)) == 2
    _assert_kept(outs[0])
    _assert_kept(outs[1])
    assert outs[0]["evidence"]["nearest_posted_hash_distance"] == 20
    assert outs[1]["evidence"]["nearest_posted_hash_distance"] == media_kit["dist_an"]


def test_rule2_distinct_siblings_distance_still_recorded_control(media_kit):
    """Rule 2 control: Distinct sibling clips (dist > phash_max_distance) with no known_phashes
    are both kept and record the sibling distance on the second clip."""
    result = _render_music(
        media_kit["diff2"],
        media_kit["audio_44"],
        [(2.0, 12.0, 0.9), (20.0, 30.0, 0.8)],
    )
    outs = _by_clip(result)
    assert len(kept_outputs(result)) == 2
    _assert_kept(outs[0])
    _assert_kept(outs[1])
    assert outs[0]["evidence"]["nearest_posted_hash_distance"] is None
    assert outs[1]["evidence"]["nearest_posted_hash_distance"] == media_kit["dist_ab"]


# ---------------------------------------------------------------------------
# Expected 2 & Rule 3: identical siblings also in known_phashes -> both excluded
# ---------------------------------------------------------------------------


def test_expected2_two_identical_siblings_in_known_phashes_both_excluded_with_survivor(media_kit):
    """Expected 2 (inspecting output records): Two identical siblings whose hash is in known_phashes
    are BOTH excluded as duplicate_phash; a third distinct clip survives so outputs are returned."""
    h_a = media_kit["h_a"]
    result = _render_music(
        media_kit["same2_plus_b"],
        media_kit["audio_60"],
        [(2.0, 12.0, 0.9), (18.0, 28.0, 0.8), (36.0, 46.0, 0.7)],
        known_phashes=[h_a],
    )
    outs = _by_clip(result)
    assert set(outs) == {0, 1, 2}
    assert len(kept_outputs(result)) == 1

    _assert_excluded_duplicate(outs[0], expected_dup_of=h_a)
    _assert_excluded_duplicate(outs[1], expected_dup_of=h_a)
    assert outs[0]["evidence"]["nearest_posted_hash_distance"] == 0
    assert outs[1]["evidence"]["nearest_posted_hash_distance"] == 0

    _assert_kept(outs[2])
    assert outs[2]["evidence"]["nearest_posted_hash_distance"] == media_kit["dist_ab"]


def test_expected2_two_identical_siblings_in_known_phashes_all_excluded_raises(media_kit):
    """Expected 2 (pure 2-clip run): Two identical clips whose hash is in known_phashes leave
    zero passing clips, so run_render raises StageError exactly as today."""
    with pytest.raises(queue.StageError, match="No clips were rendered that passed"):
        _render_music(
            media_kit["same2"],
            media_kit["audio_44"],
            [(2.0, 12.0, 0.9), (28.0, 38.0, 0.8)],
            known_phashes=[media_kit["h_a"]],
        )


def test_rule3_two_identical_siblings_within_distance_of_known_both_excluded(media_kit):
    """Rule 3: Two identical siblings within phash_max_distance (dist=5 <= 10) of a known_phashes
    entry are both excluded as duplicate_phash with duplicate_of set to the known hash."""
    h_a, h_b = media_kit["h_a"], media_kit["h_b"]
    h_known = _flip_bits(h_a, 5)
    assert phash.hamming(h_b, h_known) > 10

    result = _render_music(
        media_kit["same2_plus_b"],
        media_kit["audio_60"],
        [(2.0, 12.0, 0.9), (18.0, 28.0, 0.8), (36.0, 46.0, 0.7)],
        known_phashes=[h_known],
    )
    outs = _by_clip(result)
    assert len(kept_outputs(result)) == 1
    _assert_excluded_duplicate(outs[0], expected_dup_of=h_known)
    _assert_excluded_duplicate(outs[1], expected_dup_of=h_known)
    assert outs[0]["evidence"]["nearest_posted_hash_distance"] == 5
    assert outs[1]["evidence"]["nearest_posted_hash_distance"] == 5
    _assert_kept(outs[2])


# ---------------------------------------------------------------------------
# Expected 3 & Rule 3: one clip matching known_phashes, sibling not matching
# ---------------------------------------------------------------------------


def test_expected3_first_matches_known_within_distance_sibling_does_not(media_kit):
    """Expected 3: First clip matches known_phashes within phash_max_distance, sibling does not
    -> only the first is excluded as duplicate_phash, sibling is kept."""
    h_a, h_b = media_kit["h_a"], media_kit["h_b"]
    h_known = _flip_bits(h_a, 5)
    assert phash.hamming(h_b, h_known) > 10

    result = _render_music(
        media_kit["diff2"],
        media_kit["audio_44"],
        [(2.0, 12.0, 0.9), (20.0, 30.0, 0.8)],
        known_phashes=[h_known],
    )
    outs = _by_clip(result)
    assert len(kept_outputs(result)) == 1
    _assert_excluded_duplicate(outs[0], expected_dup_of=h_known)
    assert outs[0]["evidence"]["nearest_posted_hash_distance"] == 5
    _assert_kept(outs[1])
    assert outs[1]["evidence"]["nearest_posted_hash_distance"] == phash.hamming(h_b, h_known)


def test_expected3_second_matches_known_within_distance_first_does_not(media_kit):
    """Expected 3 (reverse order): First clip does not match known_phashes, second clip matches
    within distance -> only the second is excluded as duplicate_phash."""
    h_a, h_b = media_kit["h_a"], media_kit["h_b"]
    h_known = _flip_bits(h_b, 5)
    assert phash.hamming(h_a, h_known) > 10

    result = _render_music(
        media_kit["diff2"],
        media_kit["audio_44"],
        [(2.0, 12.0, 0.9), (20.0, 30.0, 0.8)],
        known_phashes=[h_known],
    )
    outs = _by_clip(result)
    assert len(kept_outputs(result)) == 1
    _assert_kept(outs[0])
    assert outs[0]["evidence"]["nearest_posted_hash_distance"] == phash.hamming(h_a, h_known)
    _assert_excluded_duplicate(outs[1], expected_dup_of=h_known)
    assert outs[1]["evidence"]["nearest_posted_hash_distance"] == 5


def test_rule3_known_phashes_exact_threshold_boundary_10_excluded_11_kept(media_kit):
    """Rule 3 boundary: against known_phashes with default phash_max_distance=10,
    distance 10 is excluded as duplicate_phash and distance 11 is kept."""
    h_a, h_b = media_kit["h_a"], media_kit["h_b"]
    diff_ab = int(h_a, 16) ^ int(h_b, 16)
    h_dist_10 = _flip_bits(h_a, 10, avoid_mask=diff_ab)
    h_dist_11 = _flip_bits(h_a, 11, avoid_mask=diff_ab)
    assert phash.hamming(h_b, h_dist_10) > 10
    assert phash.hamming(h_b, h_dist_11) > 10

    res_at = _render_music(
        media_kit["diff2"],
        media_kit["audio_44"],
        [(2.0, 12.0, 0.9), (20.0, 30.0, 0.8)],
        known_phashes=[h_dist_10],
    )
    outs_at = _by_clip(res_at)
    _assert_excluded_duplicate(outs_at[0], expected_dup_of=h_dist_10)
    assert outs_at[0]["evidence"]["nearest_posted_hash_distance"] == 10
    _assert_kept(outs_at[1])

    res_over = _render_music(
        media_kit["diff2"],
        media_kit["audio_44"],
        [(2.0, 12.0, 0.9), (20.0, 30.0, 0.8)],
        known_phashes=[h_dist_11],
    )
    outs_over = _by_clip(res_over)
    _assert_kept(outs_over[0])
    assert outs_over[0]["evidence"]["nearest_posted_hash_distance"] == 11
    _assert_kept(outs_over[1])


def test_rules_1_2_3_sibling_closer_than_matching_known_uses_known_as_duplicate_of(media_kit):
    """Combined Rules 1, 2, 3: Clip 0 (h_near) does not match known_phashes and is kept.
    Clip 1 (h_a) is closer to kept sibling Clip 0 (dist=dist_an < 10) than to h_known (dist=10),
    yet still within phash_max_distance=10 of h_known.
    Clip 1 must be excluded with duplicate_of == h_known (Rule 1 & 3), while
    nearest_posted_hash_distance records the closer sibling distance dist_an (Rule 2)."""
    h_a, h_near = media_kit["h_a"], media_kit["h_near"]
    dist_an = media_kit["dist_an"]
    assert dist_an < 10, f"test requires dist_an < 10 so sibling is strictly closer than 10, got {dist_an}"

    diff_mask = int(h_a, 16) ^ int(h_near, 16)
    h_known = _flip_bits(h_a, 10, avoid_mask=diff_mask)
    assert phash.hamming(h_a, h_known) == 10
    assert phash.hamming(h_near, h_known) == 10 + dist_an

    result = _render_music(
        media_kit["near2_rev"],
        media_kit["audio_44"],
        [(2.0, 12.0, 0.9), (28.0, 38.0, 0.8)],
        known_phashes=[h_known],
    )
    outs = _by_clip(result)
    assert len(kept_outputs(result)) == 1

    # Clip 0 (h_near): far from h_known -> kept.
    _assert_kept(outs[0])
    assert outs[0]["phash"] == h_near
    assert outs[0]["evidence"]["nearest_posted_hash_distance"] == 10 + dist_an

    # Clip 1 (h_a): excluded due to h_known (NOT sibling h_near), nearest distance still counts sibling.
    _assert_excluded_duplicate(outs[1], expected_dup_of=h_known)
    assert outs[1]["phash"] == h_a
    assert outs[1]["evidence"]["nearest_posted_hash_distance"] == dist_an
