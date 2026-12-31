"""Comprehensive tests for the Open-Source-Patterned RSI Engine (`publikclip_pipeline.rsi`)."""

from __future__ import annotations

import inspect
import json

from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.rsi import (
    ClipRecipeGenome,
    ParetoScore,
    RSIArchive,
    composite_pareto_vector,
    default_genome,
    diagnose_traces,
    dominates,
    evaluate_clip_artifact,
    evaluate_performance_history,
    evolve_step,
    reflect_and_propose,
    try_gepa_available,
    try_gepa_reflect,
    try_openevolve_available,
)
from publikclip_pipeline.rsi import evaluator as evaluator_mod
from publikclip_pipeline.rsi import genome as genome_mod


# ---------------------------------------------------------------------------
# 1. ClipRecipeGenome: OpenEvolve EVOLVE-BLOCK, clamping, serialization, options
# ---------------------------------------------------------------------------

def test_evolve_block_markers_only_in_genome_never_in_immutable_evaluator():
    genome_src = inspect.getsource(genome_mod)
    eval_src = inspect.getsource(evaluator_mod)
    assert "# EVOLVE-BLOCK-START" in genome_src
    assert "# EVOLVE-BLOCK-END" in genome_src
    assert "# EVOLVE-BLOCK-START" not in eval_src
    assert "# EVOLVE-BLOCK-END" not in eval_src


def test_genome_strict_clamping_and_deterministic_roundtrip():
    wild = ClipRecipeGenome(
        output_fps_cap=12.0,
        x264_crf=99,
        caption_preset="INVALID_PRESET",
        hook_archetype_weights={"curiosity_gap": 999.0, "bold_claim": -5.0, "rogue": 100.0},
        length_bucket_weights={"15-25": float("nan"), "25-45": 0.0, "45-75": 50.0},
        story_max_gap_s=9999.0,
        sfx_enabled=False,
        music_duck_db=5.0,
        title_style="robotic_essay",
    ).clamp()

    assert wild.output_fps_cap == 30.0
    assert wild.x264_crf == 20
    assert wild.caption_preset == "viral_gold"
    assert wild.hook_archetype_weights["curiosity_gap"] == 10.0
    assert wild.hook_archetype_weights["bold_claim"] == 0.1
    assert "rogue" not in wild.hook_archetype_weights
    assert wild.length_bucket_weights["15-25"] == 3.0  # NaN falls back to default
    assert wild.length_bucket_weights["25-45"] == 0.1
    assert wild.length_bucket_weights["45-75"] == 10.0
    assert wild.story_max_gap_s == 450.0
    assert wild.music_duck_db == -8.0
    assert wild.title_style == "punchy_hook"

    # Deterministic canonical JSON & stable genome_id
    raw = wild.to_json()
    reloaded = ClipRecipeGenome.from_json(raw)
    assert reloaded == wild
    assert reloaded.genome_id == wild.genome_id
    assert reloaded.to_json() == raw

    # Maps cleanly into AutoclipOptions
    opts_dict = wild.to_pipeline_options()
    opts = AutoclipOptions.from_json(opts_dict)
    assert opts.output_fps_cap == 30.0
    assert opts.x264_crf == 20
    assert opts.story_max_gap_s == 450.0
    assert opts.sfx is False


# ---------------------------------------------------------------------------
# 2. MAP-Elites SQLite Pareto Archive & dominance
# ---------------------------------------------------------------------------

def test_pareto_dominance_semantics():
    a = ParetoScore(0.8, 0.5, 0.95, 0.9, 0.80)
    b = ParetoScore(0.6, 0.4, 0.90, 0.8, 0.65)
    c = ParetoScore(0.9, 0.2, 0.95, 0.9, 0.78)  # trade-off vs a

    assert dominates(a, b) is True
    assert dominates(b, a) is False
    assert dominates(a, a) is False
    assert dominates(a, c) is False
    assert dominates(c, a) is False


def test_sqlite_archive_persistence_and_pareto_frontier(tmp_path):
    db_file = tmp_path / "rsi" / "archive.sqlite"
    archive = RSIArchive(db_file)

    g_weak = default_genome().mutated(caption_preset="classic", x264_crf=20)
    g_balanced = default_genome().mutated(caption_preset="viral_gold", x264_crf=18)
    g_viral = default_genome().mutated(caption_preset="hormozi", x264_crf=17)

    archive.upsert("podcast", "tiktok", g_weak, ParetoScore(0.3, 0.1, 0.7, 0.7, 0.41))
    archive.upsert("podcast", "tiktok", g_balanced, ParetoScore(0.7, 0.4, 0.95, 0.95, 0.725))
    archive.upsert("podcast", "tiktok", g_viral, ParetoScore(0.9, 0.6, 0.85, 0.80, 0.795))
    # Different niche/platform cell stays isolated
    archive.upsert("gaming", "youtube", g_weak, ParetoScore(0.5, 0.2, 0.9, 0.9, 0.585))

    # Re-open from disk to prove SQLite persistence
    reopened = RSIArchive(db_file)
    front = reopened.pareto_front("podcast", "tiktok")
    front_ids = [e.genome_id for e in front]
    assert g_weak.genome_id not in front_ids  # strictly dominated
    assert g_balanced.genome_id in front_ids  # non-dominated trade-off (higher tech/editorial QC)
    assert g_viral.genome_id in front_ids     # non-dominated trade-off (higher views/breakout)
    assert reopened.best_genome("podcast", "tiktok").genome_id == g_viral.genome_id
    assert reopened.best_genome("gaming", "youtube").genome_id == g_weak.genome_id


# ---------------------------------------------------------------------------
# 3. Immutable Holdout Evaluator: MP4 technical + editorial + $0 cold-start
# ---------------------------------------------------------------------------

def _probe_payload(*, fps="60/1", bitrate="6500000", w=1080, h=1920, audio=True) -> dict:
    streams = [
        {
            "codec_type": "video",
            "avg_frame_rate": fps,
            "r_frame_rate": fps,
            "width": w,
            "height": h,
            "bit_rate": bitrate,
        }
    ]
    if audio:
        streams.append({"codec_type": "audio", "codec_name": "aac"})
    return {"streams": streams, "format": {"bit_rate": bitrate}}


def test_immutable_artifact_evaluator_catches_25fps_low_bitrate_and_bad_titles():
    good = evaluate_clip_artifact(
        "good.mp4",
        title="Why 90% of AI startups die before month six",
        subtitle_qc_passed=True,
        ffprobe_fn=lambda _p: _probe_payload(fps="60/1", bitrate="7500000"),
    )
    assert good.passed is True
    assert good.tech_score == 1.0
    assert good.editorial_score == 1.0

    choppy_robotic = evaluate_clip_artifact(
        "choppy.mp4",
        title="The speaker explains why founders struggle with",
        subtitle_qc_passed=False,
        ffprobe_fn=lambda _p: _probe_payload(fps="25/1", bitrate="1800000", audio=False),
    )
    assert choppy_robotic.passed is False
    assert "low_fps" in choppy_robotic.tech_issues
    assert "low_bitrate" in choppy_robotic.tech_issues
    assert "missing_audio" in choppy_robotic.tech_issues
    assert "subtitle_qc_failed" in choppy_robotic.tech_issues
    assert "robotic_third_person_lead" in choppy_robotic.editorial_issues
    assert "dangling_truncated_ending" in choppy_robotic.editorial_issues
    assert choppy_robotic.tech_score < 0.5
    assert choppy_robotic.editorial_score < 0.25

    for bad_title in (
        "The streamer loses his mind over this play",
        "The group argues about the worst movie ever",
        "The players discover a hidden vault...",
    ):
        ev = evaluate_clip_artifact(
            "ok.mp4",
            title=bad_title,
            ffprobe_fn=lambda _p: _probe_payload(),
        )
        assert ev.editorial_score < 0.65
        assert ev.editorial_issues


def test_performance_evaluator_solves_zero_dollar_cold_start():
    weak_posts = [
        {"account_id": "acct1", "views": 0, "payout_usd": 0.0, "watch_ratio": 0.12},
        {"account_id": "acct1", "views": 0, "payout_usd": 0.0, "watch_ratio": 0.10},
        {"account_id": "acct1", "views": 45, "payout_usd": 0.0, "watch_ratio": 0.28},
    ]
    strong_posts = [
        {"account_id": "acct1", "views": 1800, "payout_usd": 0.0, "watch_ratio": 0.78},
        {"account_id": "acct1", "views": 4200, "payout_usd": 0.0, "watch_ratio": 0.84},
        {"account_id": "acct1", "views": 950, "payout_usd": 0.0, "watch_ratio": 0.71},
    ]

    weak_perf = evaluate_performance_history(weak_posts)
    strong_perf = evaluate_performance_history(strong_posts)

    assert weak_perf.cold_start_mode is True
    assert strong_perf.cold_start_mode is True
    assert strong_perf.total_payout_usd == 0.0
    assert strong_perf.breakout_rate > weak_perf.breakout_rate
    assert strong_perf.view_rank > weak_perf.view_rank
    assert weak_perf.zero_view_penalty > strong_perf.zero_view_penalty

    weak_pareto = composite_pareto_vector(weak_perf, tech_score=0.5, editorial_score=0.4)
    strong_pareto = composite_pareto_vector(strong_perf, tech_score=0.95, editorial_score=0.95)
    assert dominates(strong_pareto, weak_pareto) is True


# ---------------------------------------------------------------------------
# 4. GEPA Reflection, Defect Tickets, autoresearch Keep/Discard Gate & Adapters
# ---------------------------------------------------------------------------

def test_gepa_reflect_diagnoses_real_failures_and_emits_defect_tickets():
    best_traces = [
        {
            "clip_id": "win_1",
            "views": 6400,
            "fps": 60.0,
            "video_bitrate_kbps": 7800.0,
            "title": "Why 90% of founders quit right before the inflection point",
            "subtitle_qc_passed": True,
            "caption_preset": "hormozi",
            "hook_archetype": "bold_claim",
            "length_bucket": "15-25",
            "title_style": "bold_claim",
            "sfx_enabled": True,
            "storyline_max_gap_s": 90.0,
        }
    ]
    worst_traces = [
        {
            "clip_id": "fail_1",
            "views": 0,
            "fps": 25.0,
            "video_bitrate_kbps": 1900.0,
            "title": "The speaker talks about raising money because",
            "subtitle_qc_passed": False,
            "caption_preset": "classic",
            "hook_archetype": "visual_shock",
            "length_bucket": "45-75",
            "storyline_max_gap_s": 1800.0,
        }
    ]

    parent = default_genome().mutated(caption_preset="classic", x264_crf=20, story_max_gap_s=400.0)
    candidate, diag = reflect_and_propose(parent, best_traces, worst_traces)

    assert "low_fps" in diag.failure_modes
    assert "low_bitrate" in diag.failure_modes
    assert "robotic_third_person_title" in diag.failure_modes
    assert "truncated_dangling_title" in diag.failure_modes
    assert "disjointed_storyline_jump" in diag.failure_modes
    assert "subtitle_qc_failure" in diag.failure_modes
    assert "zero_view_distribution" in diag.failure_modes

    ticket_codes = {t.code for t in diag.defect_tickets}
    assert {
        "low_fps_render",
        "bitrate_collapse",
        "robotic_title_leak",
        "dangling_title_truncation",
        "storyline_gap_jump",
        "subtitle_qc_failure",
    }.issubset(ticket_codes)

    assert candidate.output_fps_cap == 60.0
    assert candidate.x264_crf <= 18
    assert candidate.story_max_gap_s <= 200.0
    assert candidate.caption_preset == "hormozi"
    assert candidate.title_style == "bold_claim"
    assert candidate.hook_archetype_weights["bold_claim"] > candidate.hook_archetype_weights["visual_shock"]
    assert candidate.length_bucket_weights["15-25"] > candidate.length_bucket_weights["45-75"]


def test_autoresearch_evolve_step_discards_regressions_and_promotes_improvements(tmp_path):
    archive = RSIArchive(tmp_path / "rsi.db")
    base = default_genome().mutated(caption_preset="classic", x264_crf=19)
    base_score = ParetoScore(view_rank=0.45, breakout_rate=0.20, tech_qc=0.70, editorial_qc=0.65, scalar=0.4775)
    archive.upsert("podcast", "reels", base, base_score, generation=0)

    failing_traces = [
        {
            "clip_id": "bad_1",
            "views": 0,
            "fps": 25.0,
            "video_bitrate_kbps": 2100.0,
            "title": "The streamer explains why this happened to",
            "subtitle_qc_passed": False,
            "caption_preset": "classic",
            "storyline_max_gap_s": 1600.0,
        },
        {
            "clip_id": "good_1",
            "views": 2500,
            "fps": 60.0,
            "video_bitrate_kbps": 7200.0,
            "title": "This one habit doubled our retention overnight",
            "subtitle_qc_passed": True,
            "caption_preset": "viral_gold",
            "hook_archetype": "curiosity_gap",
            "length_bucket": "15-25",
            "storyline_max_gap_s": 60.0,
        },
    ]

    # Step A: regression candidate MUST be discarded; archive stays on base
    regressed_traces = [
        {
            "clip_id": "reg_1",
            "views": 0,
            "fps": 25.0,
            "video_bitrate_kbps": 1500.0,
            "title": "The speaker talks about stuff and",
            "subtitle_qc_passed": False,
        }
    ]
    res_discard = evolve_step(
        archive,
        "podcast",
        "reels",
        failing_traces,
        candidate_traces=regressed_traces,
    )
    assert res_discard.decision == "discard"
    assert res_discard.promoted is False
    assert archive.best_genome("podcast", "reels").genome_id == base.genome_id
    assert len(res_discard.defect_tickets) >= 3

    # Step B: genuine Pareto-improving candidate MUST be promoted
    improved_traces = [
        {
            "clip_id": "imp_1",
            "views": 5400,
            "fps": 60.0,
            "video_bitrate_kbps": 8200.0,
            "title": "Why 99% of clippers miss the first two seconds",
            "subtitle_qc_passed": True,
            "watch_ratio": 0.85,
        },
        {
            "clip_id": "imp_2",
            "views": 3100,
            "fps": 60.0,
            "video_bitrate_kbps": 7900.0,
            "title": "Never let a podcast clip jump thirty minutes ahead",
            "subtitle_qc_passed": True,
            "watch_ratio": 0.81,
        },
    ]
    res_keep = evolve_step(
        archive,
        "podcast",
        "reels",
        failing_traces,
        candidate_traces=improved_traces,
    )
    assert res_keep.decision == "keep"
    assert res_keep.promoted is True
    assert dominates(res_keep.after_score, res_keep.before_score) is True
    assert archive.best_genome("podcast", "reels").genome_id == res_keep.candidate_genome.genome_id

    experiments = archive.list_experiments("podcast", "reels")
    assert len(experiments) == 2
    assert experiments[0]["decision"] == "keep"
    assert experiments[1]["decision"] == "discard"
    assert experiments[0]["defects"]


def test_optional_open_source_adapters_are_offline_safe():
    assert isinstance(try_gepa_available(), bool)
    assert isinstance(try_openevolve_available(), bool)

    parent = default_genome()
    diag = diagnose_traces([], [{"clip_id": "c1", "fps": 25.0, "views": 0}])

    # Offline / no LM callback -> cleanly returns None
    assert try_gepa_reflect(parent, diag, [], [], lm_fn=None) is None

    # When gepa is installed and a deterministic mock lm_fn is provided, returns parsed dict
    if try_gepa_available():
        out = try_gepa_reflect(
            parent,
            diag,
            [],
            [],
            lm_fn=lambda _prompt: json.dumps({"caption_preset": "beast", "x264_crf": 17}),
        )
        assert out == {"caption_preset": "beast", "x264_crf": 17}
