"""Open-source-patterned Recursive Self-Improvement (RSI) engine for PublikClip.

Combines:
  - OpenEvolve: bounded `ClipRecipeGenome` (`# EVOLVE-BLOCK`) + MAP-Elites SQLite Pareto Archive
  - GEPA: reflective evolution over concrete clip execution & performance traces
  - Karpathy autoresearch: immutable holdout evaluator + strict Keep/Discard promotion gate
"""

from .archive import ArchiveEntry, RSIArchive, dominates
from .evaluator import (
    ArtifactEval,
    ParetoScore,
    PerformanceEval,
    composite_pareto_vector,
    evaluate_clip_artifact,
    evaluate_editorial_text,
    evaluate_performance_history,
)
from .genome import (
    DEFAULT_RECIPE_STRATEGY,
    VALID_CAPTION_PRESETS,
    VALID_HOOK_ARCHETYPES,
    VALID_LENGTH_BUCKETS,
    VALID_TITLE_STYLES,
    ClipRecipeGenome,
    default_genome,
)
from .reflect import (
    ExperimentResult,
    ReflectionDiagnosis,
    SoftwareDefectTicket,
    diagnose_traces,
    evolve_step,
    reflect_and_propose,
    try_gepa_available,
    try_gepa_reflect,
    try_openevolve_available,
)

__all__ = [
    "ArchiveEntry",
    "ArtifactEval",
    "ClipRecipeGenome",
    "DEFAULT_RECIPE_STRATEGY",
    "ExperimentResult",
    "ParetoScore",
    "PerformanceEval",
    "RSIArchive",
    "ReflectionDiagnosis",
    "SoftwareDefectTicket",
    "VALID_CAPTION_PRESETS",
    "VALID_HOOK_ARCHETYPES",
    "VALID_LENGTH_BUCKETS",
    "VALID_TITLE_STYLES",
    "composite_pareto_vector",
    "default_genome",
    "diagnose_traces",
    "dominates",
    "evaluate_clip_artifact",
    "evaluate_editorial_text",
    "evaluate_performance_history",
    "evolve_step",
    "reflect_and_propose",
    "try_gepa_available",
    "try_gepa_reflect",
    "try_openevolve_available",
]
