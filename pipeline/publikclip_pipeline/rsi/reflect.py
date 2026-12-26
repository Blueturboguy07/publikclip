"""GEPA Reflective Evolution + Karpathy autoresearch Keep/Discard Gate + Open-Source Adapters."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
import importlib.util
from typing import Any

from .archive import RSIArchive, dominates
from .evaluator import (
    MIN_FPS_TOLERANCE,
    MIN_VIDEO_BITRATE_KBPS,
    ParetoScore,
    composite_pareto_vector,
    evaluate_clip_artifact,
    evaluate_editorial_text,
    evaluate_performance_history,
)
from .genome import (
    VALID_CAPTION_PRESETS,
    VALID_HOOK_ARCHETYPES,
    VALID_LENGTH_BUCKETS,
    VALID_TITLE_STYLES,
    ClipRecipeGenome,
    default_genome,
)


def try_gepa_available() -> bool:
    """Return True if the open-source `gepa` library is installed in this environment."""
    return importlib.util.find_spec("gepa") is not None


def try_openevolve_available() -> bool:
    """Return True if the open-source `openevolve` library is installed in this environment."""
    return importlib.util.find_spec("openevolve") is not None


@dataclass(frozen=True)
class SoftwareDefectTicket:
    """Structured defect emitted when recurring clip failures require a code fix beyond recipe knobs."""

    code: str
    severity: str
    occurrences: int
    summary: str
    evidence: list[str] = field(default_factory=list)
    suggested_fix: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReflectionDiagnosis:
    failure_modes: list[str]
    natural_language_diagnosis: str
    proposed_mutations: dict[str, Any]
    winning_patterns: dict[str, Any]
    defect_tickets: list[SoftwareDefectTicket] = field(default_factory=list)
    reflector_backend: str = "deterministic"

    def to_dict(self) -> dict[str, Any]:
        return {
            "failure_modes": list(self.failure_modes),
            "natural_language_diagnosis": self.natural_language_diagnosis,
            "proposed_mutations": dict(self.proposed_mutations),
            "winning_patterns": dict(self.winning_patterns),
            "defect_tickets": [t.to_dict() for t in self.defect_tickets],
            "reflector_backend": self.reflector_backend,
        }


@dataclass(frozen=True)
class ExperimentResult:
    decision: str
    promoted: bool
    reason: str
    parent_genome: ClipRecipeGenome
    candidate_genome: ClipRecipeGenome
    before_score: ParetoScore
    after_score: ParetoScore
    diagnosis: ReflectionDiagnosis
    defect_tickets: list[SoftwareDefectTicket]
    experiment_id: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "promoted": self.promoted,
            "reason": self.reason,
            "parent_genome_id": self.parent_genome.genome_id,
            "candidate_genome_id": self.candidate_genome.genome_id,
            "before_score": self.before_score.to_dict(),
            "after_score": self.after_score.to_dict(),
            "diagnosis": self.diagnosis.to_dict(),
            "defect_tickets": [t.to_dict() for t in self.defect_tickets],
            "experiment_id": self.experiment_id,
        }


def _most_common_valid(traces: Sequence[Mapping[str, Any]], key: str, valid: Sequence[str]) -> str | None:
    counts = Counter(
        str(t.get(key) or "").strip().lower()
        for t in traces
        if str(t.get(key) or "").strip().lower() in valid
    )
    return counts.most_common(1)[0][0] if counts else None


def diagnose_traces(
    best_traces: Sequence[Mapping[str, Any]],
    worst_traces: Sequence[Mapping[str, Any]],
) -> ReflectionDiagnosis:
    """Inspect concrete winning vs failing clip traces and synthesize targeted mutations + defect tickets."""
    best = [t for t in best_traces if isinstance(t, Mapping)]
    worst = [t for t in worst_traces if isinstance(t, Mapping)]

    failure_modes: list[str] = []
    notes: list[str] = []
    mutations: dict[str, Any] = {}
    tickets: list[SoftwareDefectTicket] = []

    # 1. FPS failures (choppy 25fps PAL downsampling or low frame rate)
    low_fps = [t for t in worst if t.get("fps") is not None and float(t["fps"]) < MIN_FPS_TOLERANCE]
    if low_fps:
        failure_modes.append("low_fps")
        sample_fps = sorted({round(float(t["fps"]), 2) for t in low_fps})
        notes.append(f"{len(low_fps)}/{len(worst)} worst clips rendered below 30 fps ({sample_fps}).")
        mutations["output_fps_cap"] = 60.0
        tickets.append(
            SoftwareDefectTicket(
                code="low_fps_render",
                severity="critical",
                occurrences=len(low_fps),
                summary=f"Rendered clips dropped below 30 fps ({sample_fps}), causing choppy motion.",
                evidence=[str(t.get("clip_id", f"idx_{i}")) for i, t in enumerate(low_fps[:5])],
                suggested_fix="Enforce resolve_output_fps(source_fps, traj_fps, min_fps=30.0) in all render paths.",
            )
        )

    # 2. Bitrate collapse
    low_br = [
        t for t in worst
        if t.get("video_bitrate_kbps") is not None and float(t["video_bitrate_kbps"]) < MIN_VIDEO_BITRATE_KBPS
    ]
    if low_br:
        failure_modes.append("low_bitrate")
        avg_br = round(sum(float(t["video_bitrate_kbps"]) for t in low_br) / len(low_br), 1)
        notes.append(f"{len(low_br)} worst clips suffered bitrate collapse (avg {avg_br} kbps < 4000 kbps).")
        mutations["x264_crf"] = 17
        tickets.append(
            SoftwareDefectTicket(
                code="bitrate_collapse",
                severity="high",
                occurrences=len(low_br),
                summary=f"Clip video bitrate collapsed to avg {avg_br} kbps (< 4000 kbps target).",
                evidence=[str(t.get("clip_id", f"idx_{i}")) for i, t in enumerate(low_br[:5])],
                suggested_fix="Verify libx264 CRF <= 18 with -profile:v high -level 4.2 or VT_BITRATE >= 10M.",
            )
        )

    # 3. Editorial title failures (robotic third-person leads & truncated dangling endings)
    robotic_titles: list[str] = []
    dangling_titles: list[str] = []
    for t in worst:
        title = str(t.get("title") or "")
        caption = str(t.get("caption") or "")
        if not (title or caption):
            continue
        _, ed_issues = evaluate_editorial_text(title=title, caption=caption)
        if "robotic_third_person_lead" in ed_issues:
            robotic_titles.append(title or caption)
        if "dangling_truncated_ending" in ed_issues:
            dangling_titles.append(title or caption)

    if robotic_titles:
        failure_modes.append("robotic_third_person_title")
        notes.append(f"{len(robotic_titles)} worst clips leaked clinical third-person title leads.")
        mutations["title_style"] = _most_common_valid(best, "title_style", VALID_TITLE_STYLES) or "punchy_hook"
        tickets.append(
            SoftwareDefectTicket(
                code="robotic_title_leak",
                severity="high",
                occurrences=len(robotic_titles),
                summary="Clinical third-person titles ('The speaker/streamer/group...') leaked into published clips.",
                evidence=robotic_titles[:5],
                suggested_fix="Enforce post-generation title rewrite/rejection gate before posting.",
            )
        )

    if dangling_titles:
        failure_modes.append("truncated_dangling_title")
        notes.append(f"{len(dangling_titles)} worst clips had mid-sentence truncated titles.")
        mutations.setdefault(
            "title_style", _most_common_valid(best, "title_style", VALID_TITLE_STYLES) or "punchy_hook"
        )
        tickets.append(
            SoftwareDefectTicket(
                code="dangling_title_truncation",
                severity="high",
                occurrences=len(dangling_titles),
                summary="Clip titles ended mid-sentence on dangling connectors or hard truncation.",
                evidence=dangling_titles[:5],
                suggested_fix="Trim titles on clause/sentence boundaries and reject dangling function words.",
            )
        )

    # 4. Disjointed storyline jumps (> 300s)
    big_jumps = [
        t for t in worst
        if t.get("storyline_max_gap_s") is not None and float(t["storyline_max_gap_s"]) > 300.0
    ]
    if big_jumps:
        failure_modes.append("disjointed_storyline_jump")
        worst_gap = round(max(float(t["storyline_max_gap_s"]) for t in big_jumps), 1)
        notes.append(f"{len(big_jumps)} worst clips spliced segments up to {worst_gap}s apart.")
        mutations["story_max_gap_s"] = 180.0
        tickets.append(
            SoftwareDefectTicket(
                code="storyline_gap_jump",
                severity="high",
                occurrences=len(big_jumps),
                summary=f"Storyline edits jumped up to {worst_gap}s across unrelated parts of the source.",
                evidence=[str(t.get("clip_id", f"idx_{i}")) for i, t in enumerate(big_jumps[:5])],
                suggested_fix="Keep STORY_MAX_GAP_S <= 300s (and <= 600s for callback) enforced in validate_storyline_edit.",
            )
        )

    # 5. Subtitle QC failures
    sub_fails = [t for t in worst if t.get("subtitle_qc_passed") is False]
    if sub_fails:
        failure_modes.append("subtitle_qc_failure")
        notes.append(f"{len(sub_fails)} worst clips failed burned subtitle QC.")
        mutations["caption_preset"] = (
            _most_common_valid(best, "caption_preset", VALID_CAPTION_PRESETS) or "viral_gold"
        )
        tickets.append(
            SoftwareDefectTicket(
                code="subtitle_qc_failure",
                severity="critical",
                occurrences=len(sub_fails),
                summary="Burned subtitle verification failed on rendered clips.",
                evidence=[str(t.get("clip_id", f"idx_{i}")) for i, t in enumerate(sub_fails[:5])],
                suggested_fix="Verify libass filter invocation and non-empty ASS dialogue events in qc.py.",
            )
        )

    # 6. Zero-view distribution failures & winning pattern extraction
    zero_views = [t for t in worst if int(float(t.get("views") or 0)) <= 0]
    if zero_views:
        failure_modes.append("zero_view_distribution")
        notes.append(f"{len(zero_views)}/{len(worst)} worst clips recorded 0 views.")

    winning_patterns: dict[str, Any] = {}
    win_preset = _most_common_valid(best, "caption_preset", VALID_CAPTION_PRESETS)
    if win_preset:
        winning_patterns["caption_preset"] = win_preset
        mutations.setdefault("caption_preset", win_preset)

    win_title_style = _most_common_valid(best, "title_style", VALID_TITLE_STYLES)
    if win_title_style:
        winning_patterns["title_style"] = win_title_style
        mutations.setdefault("title_style", win_title_style)

    win_hook = _most_common_valid(best, "hook_archetype", VALID_HOOK_ARCHETYPES)
    lose_hook = _most_common_valid(worst, "hook_archetype", VALID_HOOK_ARCHETYPES)
    if win_hook:
        winning_patterns["hook_archetype"] = win_hook
        hw = {win_hook: 4.5}
        if lose_hook and lose_hook != win_hook:
            hw[lose_hook] = 0.8
        mutations["hook_archetype_weights"] = hw

    win_bucket = _most_common_valid(best, "length_bucket", VALID_LENGTH_BUCKETS)
    lose_bucket = _most_common_valid(worst, "length_bucket", VALID_LENGTH_BUCKETS)
    if win_bucket:
        winning_patterns["length_bucket"] = win_bucket
        bw = {win_bucket: 4.5}
        if lose_bucket and lose_bucket != win_bucket:
            bw[lose_bucket] = 0.8
        mutations["length_bucket_weights"] = bw

    sfx_best = [bool(t["sfx_enabled"]) for t in best if "sfx_enabled" in t]
    if sfx_best:
        prefer_sfx = sum(sfx_best) >= len(sfx_best) / 2.0
        winning_patterns["sfx_enabled"] = prefer_sfx
        mutations["sfx_enabled"] = prefer_sfx

    if not notes:
        notes.append("No hard defects detected; reinforcing winning caption, hook, and pacing patterns.")

    return ReflectionDiagnosis(
        failure_modes=failure_modes,
        natural_language_diagnosis=" ".join(notes),
        proposed_mutations=mutations,
        winning_patterns=winning_patterns,
        defect_tickets=tickets,
        reflector_backend="deterministic",
    )


def try_gepa_reflect(
    parent: ClipRecipeGenome,
    diagnosis: ReflectionDiagnosis,
    best_traces: Sequence[Mapping[str, Any]],
    worst_traces: Sequence[Mapping[str, Any]],
    *,
    lm_fn: Callable[[str], Mapping[str, Any] | str] | None = None,
) -> dict[str, Any] | None:
    """Optional GEPA reflective-proposer hook; zero-crash and offline-safe when unused."""
    if not try_gepa_available() or lm_fn is None:
        return None
    try:
        import gepa  # noqa: F401
    except Exception:
        return None
    prompt = (
        "Reflect on winning vs failing vertical short-form clip traces and propose bounded "
        f"JSON mutations to ClipRecipeGenome.\nParent: {parent.to_json()}\n"
        f"Diagnosis: {diagnosis.natural_language_diagnosis}\n"
        f"Winning count: {len(best_traces)}, Failing count: {len(worst_traces)}"
    )
    try:
        raw = lm_fn(prompt)
    except Exception:
        return None
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        import json

        try:
            parsed = json.loads(raw)
            return dict(parsed) if isinstance(parsed, Mapping) else None
        except json.JSONDecodeError:
            return None
    return None


def reflect_and_propose(
    parent: ClipRecipeGenome,
    best_traces: Sequence[Mapping[str, Any]],
    worst_traces: Sequence[Mapping[str, Any]],
    *,
    reflector_fn: Callable[
        [ClipRecipeGenome, ReflectionDiagnosis, Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]]],
        Mapping[str, Any] | ClipRecipeGenome | None,
    ]
    | None = None,
) -> tuple[ClipRecipeGenome, ReflectionDiagnosis]:
    """Run GEPA-style reflection over concrete traces and synthesize a bounded candidate genome."""
    diagnosis = diagnose_traces(best_traces, worst_traces)
    mutations = dict(diagnosis.proposed_mutations)
    backend = "deterministic"

    if reflector_fn is not None:
        extra = reflector_fn(parent, diagnosis, best_traces, worst_traces)
        backend = "custom"
        if isinstance(extra, ClipRecipeGenome):
            return extra.clamp(), ReflectionDiagnosis(
                failure_modes=diagnosis.failure_modes,
                natural_language_diagnosis=diagnosis.natural_language_diagnosis,
                proposed_mutations=extra.clamp().to_dict(),
                winning_patterns=diagnosis.winning_patterns,
                defect_tickets=diagnosis.defect_tickets,
                reflector_backend=backend,
            )
        if isinstance(extra, Mapping):
            mutations.update(extra)

    candidate = parent.mutated(**mutations)
    final_diag = ReflectionDiagnosis(
        failure_modes=diagnosis.failure_modes,
        natural_language_diagnosis=diagnosis.natural_language_diagnosis,
        proposed_mutations=mutations,
        winning_patterns=diagnosis.winning_patterns,
        defect_tickets=diagnosis.defect_tickets,
        reflector_backend=backend,
    )
    return candidate, final_diag


def _evaluate_trace_batch(traces: Sequence[Mapping[str, Any]]) -> ParetoScore:
    items = [t for t in traces if isinstance(t, Mapping)]
    if not items:
        return ParetoScore(0.0, 0.0, 0.0, 0.0, 0.0)
    perf = evaluate_performance_history(items)
    tech_scores: list[float] = []
    ed_scores: list[float] = []
    for t in items:
        has_probe = any(k in t for k in ("fps", "video_bitrate_kbps", "width", "height", "has_audio"))
        probe_dict = (
            {
                "fps": t.get("fps"),
                "video_bitrate_kbps": t.get("video_bitrate_kbps"),
                "width": t.get("width", 1080),
                "height": t.get("height", 1920),
                "has_audio": t.get("has_audio", True),
            }
            if has_probe
            else None
        )
        ev = evaluate_clip_artifact(
            mp4_path=t.get("mp4_path") or ("synthetic.mp4" if probe_dict else None),
            title=str(t.get("title") or ""),
            caption=str(t.get("caption") or ""),
            subtitle_qc_passed=t.get("subtitle_qc_passed"),
            ffprobe_fn=(lambda _p, d=probe_dict: d) if probe_dict is not None else None,
        )
        tech_scores.append(ev.tech_score if (has_probe or t.get("mp4_path")) else 0.75)
        ed_scores.append(ev.editorial_score if (t.get("title") or t.get("caption")) else 0.75)
    return composite_pareto_vector(
        perf,
        sum(tech_scores) / len(tech_scores),
        sum(ed_scores) / len(ed_scores),
    )


def _split_best_worst(
    traces: Sequence[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    items = [t for t in traces if isinstance(t, Mapping)]
    if not items:
        return [], []
    ranked = sorted(
        items,
        key=lambda t: (
            int(float(t.get("views") or 0)),
            float(t.get("watch_ratio") or 0.0),
            1 if t.get("subtitle_qc_passed") is not False else 0,
        ),
        reverse=True,
    )
    if len(ranked) == 1:
        return ranked, ranked
    mid = max(1, len(ranked) // 2)
    return ranked[:mid], ranked[mid:]


def evolve_step(
    archive: RSIArchive,
    niche: str,
    platform: str,
    traces: Sequence[Mapping[str, Any]],
    *,
    reflector_fn: Callable[
        [ClipRecipeGenome, ReflectionDiagnosis, Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]]],
        Mapping[str, Any] | ClipRecipeGenome | None,
    ]
    | None = None,
    candidate_traces: Sequence[Mapping[str, Any]] | None = None,
    evaluate_candidate_fn: Callable[[ClipRecipeGenome, Sequence[Mapping[str, Any]]], ParetoScore | Sequence[Mapping[str, Any]]]
    | None = None,
) -> ExperimentResult:
    """Execute one GEPA Reflective Mutation -> Immutable Evaluator -> Keep/Discard Gate step."""
    all_traces = [t for t in traces if isinstance(t, Mapping)]
    parent_entry = archive.best_entry(niche, platform)
    if parent_entry is None:
        parent_genome = default_genome()
        baseline_score = _evaluate_trace_batch(all_traces)
        parent_entry = archive.upsert(niche, platform, parent_genome, baseline_score, generation=0)
    else:
        parent_genome = parent_entry.genome
        baseline_score = parent_entry.score

    best_traces, worst_traces = _split_best_worst(all_traces)
    candidate_genome, diagnosis = reflect_and_propose(
        parent_genome,
        best_traces,
        worst_traces,
        reflector_fn=reflector_fn,
    )

    if evaluate_candidate_fn is not None:
        raw_eval = evaluate_candidate_fn(candidate_genome, all_traces)
        after_score = (
            raw_eval if isinstance(raw_eval, ParetoScore) else _evaluate_trace_batch(raw_eval)
        )
    elif candidate_traces is not None:
        after_score = _evaluate_trace_batch(candidate_traces)
    else:
        tagged = [
            t for t in all_traces
            if t.get("recipe_genome_id") == candidate_genome.genome_id or t.get("stage") == "candidate"
        ]
        if tagged:
            after_score = _evaluate_trace_batch(tagged)
        else:
            matching = [
                t for t in all_traces
                if str(t.get("caption_preset") or "").strip().lower() == candidate_genome.caption_preset
                or (
                    t.get("fps") is not None
                    and float(t["fps"]) >= MIN_FPS_TOLERANCE
                    and candidate_genome.output_fps_cap >= 30.0
                )
            ]
            after_score = _evaluate_trace_batch(matching or all_traces)

    # Immutable autoresearch Keep/Discard Gate
    front = archive.pareto_front(niche, platform)
    parent_dominates = dominates(baseline_score, after_score)
    candidate_dominates = dominates(after_score, baseline_score)
    dominated_by_front = any(
        e.genome_id != candidate_genome.genome_id and dominates(e.score, after_score)
        for e in front
    )
    tech_regressed = after_score.tech_qc < baseline_score.tech_qc - 0.10
    ed_regressed = after_score.editorial_qc < baseline_score.editorial_qc - 0.10

    if candidate_dominates:
        promoted = True
        decision = "keep"
        reason = "strict_pareto_improvement"
    elif (
        not parent_dominates
        and not dominated_by_front
        and not tech_regressed
        and not ed_regressed
        and after_score.scalar > baseline_score.scalar + 1e-6
    ):
        promoted = True
        decision = "keep"
        reason = "pareto_frontier_scalar_gain"
    else:
        promoted = False
        decision = "discard"
        if parent_dominates:
            reason = "regressed_dominated_by_parent"
        elif dominated_by_front:
            reason = "dominated_by_archive_front"
        elif tech_regressed:
            reason = "tech_qc_regression"
        elif ed_regressed:
            reason = "editorial_qc_regression"
        else:
            reason = "no_pareto_gain"

    if promoted:
        archive.upsert(
            niche,
            platform,
            candidate_genome,
            after_score,
            generation=parent_entry.generation + 1,
            parent_genome_id=parent_genome.genome_id,
        )
        archive.prune_dominated(niche, platform)

    exp_id = archive.record_experiment(
        niche,
        platform,
        parent_genome_id=parent_genome.genome_id,
        candidate_genome=candidate_genome,
        reflection_trace=diagnosis.natural_language_diagnosis,
        before_score=baseline_score,
        after_score=after_score,
        decision=decision,
        promoted=promoted,
        reason=reason,
        defects=[t.to_dict() for t in diagnosis.defect_tickets],
    )

    return ExperimentResult(
        decision=decision,
        promoted=promoted,
        reason=reason,
        parent_genome=parent_genome,
        candidate_genome=candidate_genome,
        before_score=baseline_score,
        after_score=after_score,
        diagnosis=diagnosis,
        defect_tickets=list(diagnosis.defect_tickets),
        experiment_id=exp_id,
    )
