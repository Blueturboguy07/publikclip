"""The virality rubric: T1 prompt/schema, cross-validation multipliers,
platform-weighted composite, and full provenance assembly.

The design principle (decision #3, full transparency): a score is never a
bare number. Every clip carries its subscores, which local detectors fired,
which didn't, and every adjustment applied — because an auditable score is
the product's answer to OpusClip's opaque 0–100 that reviewers catch being
wrong.

Cross-validation (the differentiating step, grounded in StandUp4AI's use of
audience laughter as humor ground truth): LLM judgments are discounted when
no acoustic evidence corroborates them and boosted when independent
detectors agree. The constants are design values pending calibration
against real outcomes (the M6 feedback loop exists to tune them).
"""

from __future__ import annotations

from typing import Any

# --- T1 structured-output schema (Gemini responseSchema / Ollama format) ---

T1_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "hook": {"type": "integer", "description": "0-10: do the first ~3 seconds grab attention on their own?"},
        "hook_type": {
            "type": "string",
            "enum": ["question", "bold_claim", "story_open", "absurd", "conflict", "none"],
        },
        "funniness": {"type": "integer", "description": "0-10: genuinely funny to a general audience?"},
        "punchline_index": {
            "type": "integer",
            "description": "word index of the punchline within the transcript, or -1 if none",
        },
        "shock": {"type": "integer", "description": "0-10: surprising/taboo/shocking content, NOT the same as hook"},
        "curiosity_gap": {"type": "integer", "description": "0-10: does it open a question the viewer must stay to resolve?"},
        "value": {"type": "integer", "description": "0-10: practical/emotional value, resonance, personal connection"},
        "self_contained": {"type": "boolean", "description": "understandable with zero outside context?"},
        "bait_phrases": {
            "type": "array",
            "items": {"type": "string"},
            "description": "engagement-bait phrases present (like/subscribe/comment below); NEGATIVE signal",
        },
        "summary": {"type": "string", "description": "one sentence: what happens in this moment"},
    },
    "required": [
        "hook", "hook_type", "funniness", "punchline_index", "shock",
        "curiosity_gap", "value", "self_contained", "bait_phrases", "summary",
    ],
}

T2_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "visual_interest": {"type": "integer", "description": "0-10: motion, expressions, visual variety across frames"},
        "faces_visible": {"type": "boolean"},
        "expressive_peak": {"type": "boolean", "description": "any frame with a strong facial expression (laughing, shocked)?"},
        "on_screen_text": {"type": "boolean"},
        "notes": {"type": "string"},
    },
    "required": ["visual_interest", "faces_visible", "expressive_peak", "on_screen_text", "notes"],
}


# Several moments per call (Gemini-class brains only). ~35 single calls per
# video were the bulk of JUDGE's spend, and a free Gemini key gets 20 a day
# on the flash alias (Oct 11 2026 report). The same rubric, one array answer,
# each entry tagged with the moment's index so nothing is matched by order.
T1_BATCH_SIZE = 5

T1_BATCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "moments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {
                        "type": "integer",
                        "description": "the moment's index, copied from its heading",
                    },
                    **T1_SCHEMA["properties"],
                },
                "required": ["index", *T1_SCHEMA["required"]],
            },
        }
    },
    "required": ["moments"],
}

T1_RULES = (
    "Score each dimension honestly. Most clips are mediocre; 8+ on any "
    "dimension should be rare. hook rates ONLY the first ~3 seconds. "
    "shock is about content (surprising/taboo), independent of hook. "
    "punchline_index is the 0-based index (counting every word in order) "
    "of the word where the biggest laugh lands, or -1."
)


def t1_prompt(
    transcript_text: str,
    context: dict,
    research_guidance: str = "",
    business_guidance: str = "",
) -> str:
    """The candidate's transcript plus the local evidence the LLM is allowed
    to see (events summary), without exposing the heatmap or arousal numbers
    it will later be checked against."""
    events_desc = context.get("events_desc", "none detected")
    guidance = f"{research_guidance}\n\n" if research_guidance else ""
    biz = f"{business_guidance}\n\n" if business_guidance else ""
    return (
        "You are rating a candidate short-form clip cut from a longer video. "
        "Rate ONLY what is in this transcript; do not assume missing context makes it better.\n\n"
        f"Speakers and transcript ({context.get('duration', 0):.0f} seconds):\n"
        f"{transcript_text}\n\n"
        f"Audio events detected in this span: {events_desc}\n\n"
        + guidance
        + biz
        + T1_RULES
    )


def t1_batch_prompt(
    moments: list[tuple[int, str, dict]],
    research_guidance: str = "",
    business_guidance: str = "",
) -> str:
    """Several candidates in one call: (index, transcript, context) each.
    Same rules as t1_prompt; the answer is one entry per moment with its
    index copied back."""
    blocks = []
    for index, transcript_text, context in moments:
        events_desc = context.get("events_desc", "none detected")
        blocks.append(
            f"=== Moment {index} ({context.get('duration', 0):.0f} seconds) ===\n"
            f"Speakers and transcript:\n{transcript_text}\n\n"
            f"Audio events detected in this span: {events_desc}"
        )
    guidance = f"{research_guidance}\n\n" if research_guidance else ""
    biz = f"{business_guidance}\n\n" if business_guidance else ""
    return (
        "You are rating candidate short-form clips cut from one longer video. "
        f"There are {len(moments)} moments below. Rate each moment ONLY on its own "
        "transcript; do not assume missing context makes it better, and do not let "
        "one moment's rating depend on another's.\n\n"
        + "\n\n".join(blocks)
        + "\n\n"
        + guidance
        + biz
        + T1_RULES
        + " Return one entry per moment, in the same order, with its index copied exactly."
    )


SUBSCORES = ("hook", "funniness", "shock", "curiosity_gap", "value")


def _score(v: Any) -> float:
    """0 to 10; a value that is no number is 0 and never stops the run (CARD14)."""
    try:
        return min(10.0, max(0.0, float(v)))
    except (TypeError, ValueError, OverflowError):
        return 0.0


def t1_entry_ok(entry: Any) -> bool:
    """A batch answer's entry is usable only when it is complete: a missing
    field here means that moment is scored again on its own."""
    if not isinstance(entry, dict):
        return False
    if not all(k in entry for k in T1_SCHEMA["required"]):
        return False
    try:
        int(entry.get("index"))
        for k in SUBSCORES:
            float(entry[k])
    except (TypeError, ValueError, OverflowError):
        return False
    return True


# --- Cross-validation multipliers (v1 design values) ------------------------
# The four cross-validation constants are versioned in scoring_config and
# auto-fitted from real Instagram outcomes (decision #13). These literals are
# version 1; live code passes `constants` from scoring.constants.active().

FUNNY_NO_LAUGH = 0.55       # LLM says funny, no laughter within ±3 s
FUNNY_CORROBORATED = 1.25   # laughter confirmed by 2+ independent detectors
SHOCK_NO_AROUSAL = 0.6      # LLM says shocking, flat arousal + no heatmap lift
HEATMAP_BOOST = 1.15        # real humans replayed this span (≥ p80)
BAIT_PENALTY = 0.85         # per detected bait phrase, floor 0.6 (not fitted)


def _c(constants: dict | None, key: str, default: float) -> float:
    return float(constants[key]) if constants and key in constants else default


def cross_validate(
    t1: dict,
    *,
    laughs_near: list[dict],
    arousal_pct: float,
    heatmap_pct: float | None,
    constants: dict | None = None,
) -> tuple[dict, list[dict]]:
    """Returns (adjusted_subscores, adjustments). Every change is recorded."""
    # Clamp to the rubric range — schema enforcement doesn't bound integers,
    # and a small local model once returned value: -1.
    sub = {
        k: _score(t1.get(k))
        for k in SUBSCORES
    }
    adjustments: list[dict] = []
    funny_no_laugh = _c(constants, "funny_no_laugh", FUNNY_NO_LAUGH)
    funny_corroborated = _c(constants, "funny_corroborated", FUNNY_CORROBORATED)
    shock_no_arousal = _c(constants, "shock_no_arousal", SHOCK_NO_AROUSAL)

    if sub["funniness"] >= 4:
        if not laughs_near:
            sub["funniness"] *= funny_no_laugh
            adjustments.append(
                {
                    "rule": "funny_no_laugh",
                    "factor": funny_no_laugh,
                    "reason": "LLM rated this funny but no laughter was detected within ±3s",
                }
            )
        elif any(len(l.get("sources", [])) >= 2 for l in laughs_near):
            sub["funniness"] = min(10.0, sub["funniness"] * funny_corroborated)
            adjustments.append(
                {
                    "rule": "funny_corroborated",
                    "factor": funny_corroborated,
                    "reason": "laughter confirmed by two independent detectors",
                }
            )

    if sub["shock"] >= 4 and arousal_pct < 0.6 and not (heatmap_pct and heatmap_pct >= 0.8):
        sub["shock"] *= shock_no_arousal
        adjustments.append(
            {
                "rule": "shock_no_arousal",
                "factor": shock_no_arousal,
                "reason": "LLM rated this shocking but vocal arousal is flat and no replay elevation",
            }
        )

    bait = t1.get("bait_phrases") or []
    if bait:
        factor = max(0.6, BAIT_PENALTY ** len(bait))
        for k in sub:
            sub[k] *= factor
        adjustments.append(
            {
                "rule": "bait_penalty",
                "factor": round(factor, 3),
                "reason": f"engagement bait detected: {', '.join(bait[:3])}",
            }
        )
    return sub, adjustments


# --- Composite ------------------------------------------------------------

# Platform subscore weights (research-derived defaults; user-tunable later).
PLATFORM_WEIGHTS = {
    "tiktok": {"hook": 0.32, "funniness": 0.26, "shock": 0.16, "curiosity_gap": 0.16, "value": 0.10},
    "reels": {"hook": 0.28, "funniness": 0.22, "shock": 0.14, "curiosity_gap": 0.16, "value": 0.20},
    "shorts": {"hook": 0.26, "funniness": 0.20, "shock": 0.12, "curiosity_gap": 0.22, "value": 0.20},
}

T0_WEIGHT = 0.30   # local interest curve share of the text composite
TEXT_VISUAL_SPLIT = (0.6, 0.4)  # Kayal et al. — applied only when T2 ran


def composite(
    sub: dict,
    curve_score: float,
    heatmap_pct: float | None,
    visual: dict | None,
    constants: dict | None = None,
) -> tuple[dict[str, float], list[dict]]:
    """Per-platform 0–100 scores + any composite-level adjustments."""
    adjustments: list[dict] = []
    platform_scores: dict[str, float] = {}
    heatmap_boost = _c(constants, "heatmap_boost", HEATMAP_BOOST)
    for platform, weights in PLATFORM_WEIGHTS.items():
        t1_part = sum(sub[k] / 10.0 * w for k, w in weights.items())
        text_score = (1 - T0_WEIGHT) * t1_part + T0_WEIGHT * min(1.0, curve_score)
        if visual is not None:
            tw, vw = TEXT_VISUAL_SPLIT
            score = tw * text_score + vw * (visual["visual_interest"] / 10.0)
        else:
            score = text_score
        platform_scores[platform] = score

    if heatmap_pct is not None and heatmap_pct >= 0.8:
        for platform in platform_scores:
            platform_scores[platform] = min(1.0, platform_scores[platform] * heatmap_boost)
        adjustments.append(
            {
                "rule": "heatmap_boost",
                "factor": heatmap_boost,
                "reason": "real viewers replayed this span (top 20% of the replay heatmap)",
            }
        )
    return {k: round(v * 100, 1) for k, v in platform_scores.items()}, adjustments


def recompute_platform_scores(entry: dict, constants: dict) -> dict[str, float] | None:
    """Replay a stored clip's full scoring math under different constants.

    Works from the provenance every scored clip carries (t1_raw, arousal_pct,
    heatmap_pct, curve_score, t2, adjustments). The only fact not directly
    stored is the laughter state behind the funniness branch — it's recovered
    from which adjustment rule fired. Returns None when the entry predates
    t1_raw storage (can't recompute — such clips are shown but never fitted).

    With version-1 constants this reproduces the stored platform_scores
    exactly; the calibration tests assert that on real job data.
    """
    t1 = entry.get("t1_raw")
    if not t1:
        return None
    rules = {a.get("rule") for a in entry.get("adjustments") or []}
    if "funny_no_laugh" in rules:
        laughs_near: list[dict] = []
    elif "funny_corroborated" in rules:
        laughs_near = [{"sources": ["a", "b"]}]
    else:
        # Laughter present but single-source (no multiplier fires), or the
        # funniness branch never ran (score < 4) — either way one plain laugh
        # reproduces the stored behavior.
        laughs_near = [{"sources": ["a"]}]
    sub, _ = cross_validate(
        t1,
        laughs_near=laughs_near,
        arousal_pct=float(entry.get("arousal_pct", 0.0)),
        heatmap_pct=entry.get("heatmap_pct"),
        constants=constants,
    )
    scores, _ = composite(
        sub,
        float(entry.get("curve_score", 0.0)),
        entry.get("heatmap_pct"),
        entry.get("t2"),
        constants=constants,
    )
    return scores


def signals_summary(
    *,
    laughs_near: list[dict],
    events_in_window: list[dict],
    arousal_pct: float,
    heatmap_pct: float | None,
    t2_ran: bool,
    arousal_source: str,
) -> tuple[list[str], list[str]]:
    fired: list[str] = []
    missing: list[str] = []
    (fired if laughs_near else missing).append("laughter")
    (fired if any(e["type"] != "laugh" for e in events_in_window) else missing).append("audio_events")
    (fired if arousal_pct >= 0.6 else missing).append("arousal")
    if heatmap_pct is None:
        missing.append("replay_heatmap")
    elif heatmap_pct >= 0.6:
        fired.append("replay_heatmap")
    (fired if t2_ran else missing).append("visual")
    if arousal_source != "ser":
        missing.append("ser_model (dsp proxy used)")
    return fired, missing


# --- Pre-publish score (autoclip profile, SPEC 3e) ---------------------------
# Used only by `--profile autoclip`; the stock composite above is untouched.
# Priors from research/virality.md section 8.6 (no public data gives measured
# weights); the track stage re-fits them from our own outcomes.

PREPUBLISH_WEIGHTS = {
    "hook": 30.0,         # first 2 s: hook sentence features and the T1 hook rating
    "payoff": 20.0,       # self-contained setup plus payoff inside the clip
    "sendability": 20.0,  # would someone DM this
    "loop": 10.0,         # clean loop or ending on the payoff, short length
    "pacing": 10.0,       # speech rate and visual change in the first seconds
    "niche_fit": 10.0,    # fit with the account niche and campaign audience
}


def pacing_score(words_per_sec: float, early_change: bool) -> float:
    """0 to 1. Speech between about 2.2 and 3.6 words/s is full marks, falling
    off linearly to 0 at 1.0 and 5.5 words/s; a scene cut or audio event in the
    first 3 s adds the visual-change half of the signal (0.5 baseline without)."""
    if words_per_sec <= 0:
        rate = 0.0
    elif words_per_sec < 2.2:
        rate = max(0.0, (words_per_sec - 1.0) / 1.2)
    elif words_per_sec <= 3.6:
        rate = 1.0
    else:
        rate = max(0.0, (5.5 - words_per_sec) / 1.9)
    return 0.7 * rate + 0.3 * (1.0 if early_change else 0.5)


def prepublish_score(
    *,
    hook: float,
    payoff: float,
    sendability: float,
    loop: float,
    pacing: float,
    niche_fit: float,
    weights: dict | None = None,
) -> tuple[float, dict]:
    """0 to 100 pre-publish score from six 0..1 features and the SPEC 3e weights.

    Returns (score, parts) where parts maps each feature to its value, weight and
    points, so the number stays auditable like every other score here."""
    w = {**PREPUBLISH_WEIGHTS, **(weights or {})}
    values = {
        "hook": hook, "payoff": payoff, "sendability": sendability,
        "loop": loop, "pacing": pacing, "niche_fit": niche_fit,
    }
    total_w = sum(float(w[k]) for k in values) or 1.0
    parts: dict[str, dict] = {}
    total = 0.0
    for key, val in values.items():
        v = min(1.0, max(0.0, float(val)))
        pts = v * float(w[key]) / total_w * 100.0
        parts[key] = {"value": round(v, 3), "weight": float(w[key]), "points": round(pts, 2)}
        total += pts
    return round(total, 1), parts
