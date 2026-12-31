"""Scoring stage: T1 rubric per candidate → cross-validation → rank → T2
frames on the finalists → per-platform composites + music briefs, all with
full provenance (decision #3).

Cost shape: ~35 T1 text calls + ~12 T2 vision calls + ~12 music calls per
video on a Gemini-class model (publik API's publik-vision alias, or the
user's own Gemini key). In Ollama mode T2 is skipped (recorded as a missing
signal) and scores are labeled local-estimate."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from ..jobs.queue import Stage, StageContext, StageError
from ..music import brief as music_brief
from ..music import mode as music_mode
from . import constants as constants_mod
from . import frames as frames_mod
from . import llm as llm_mod
from . import rubric

SELECT_COUNT = 12
SELECT_COUNT_MAX = 24


def select_count(duration_s: float | None) -> int:
    """How many moments get the visual pass and go on: 12, and 4 more for every further half hour of a long video (the
    profile's own rules still refuse the weak ones, so a long podcast is not worth only what 12 tries leave)."""
    extra = max(0, int(float(duration_s or 0) // 1800)) * 4
    return min(SELECT_COUNT_MAX, SELECT_COUNT + extra)


def _chunks(items: list, size: int) -> list[list]:
    size = max(1, size)
    return [items[i : i + size] for i in range(0, len(items), size)]


def _score_t1(
    client,
    items: list[dict],
    batch_size: int,
    ctx: StageContext,
    research_guidance: str = "",
    business_guidance: str = "",
) -> dict[int, dict]:
    """T1 rubric answers keyed by candidate index. Gemini-class brains rate
    T1_BATCH_SIZE moments per call; a moment the batch answer skipped or
    returned incomplete is rated again on its own, so a sloppy answer costs
    one more call, never a lost moment. Ollama rates one at a time."""
    out: dict[int, dict] = {}
    total = len(items)
    done = 0
    for chunk in _chunks(items, batch_size):
        if len(chunk) > 1:
            ctx.emit(done / max(1, total) * 0.6, f"Scoring moments {done + 1}–{done + len(chunk)} of {total}…")
        else:
            ctx.emit(done / max(1, total) * 0.6, f"Scoring moment {done + 1}/{total}…")
        leftovers = list(chunk)
        if len(chunk) > 1:
            prompt = rubric.t1_batch_prompt([(it["i"], it["labeled"], it["context"]) for it in chunk], research_guidance=research_guidance, business_guidance=business_guidance)
            try:
                answer = client.generate_json(prompt, rubric.T1_BATCH_SCHEMA)
            except llm_mod.LlmError as err:
                raise StageError(str(err)) from err
            except Exception as err:  # noqa: BLE001 — fall back to one call per moment
                ctx.emit(-1, f"batch scoring failed, scoring one by one: {err}")
                answer = None
            if isinstance(answer, dict):
                by_index = llm_mod.entries_by_index(answer, rubric.t1_entry_ok, key="moments")
                leftovers = []
                for it in chunk:
                    entry = by_index.get(it["i"])
                    if entry is None:
                        leftovers.append(it)
                    else:
                        out[it["i"]] = entry
        for it in leftovers:
            try:
                out[it["i"]] = client.generate_json(
                    rubric.t1_prompt(it["labeled"], it["context"], research_guidance=research_guidance, business_guidance=business_guidance), rubric.T1_SCHEMA
                )
            except llm_mod.LlmError as err:
                # StageError, not a bare re-raise: the CLI turns it into the
                # {"ok": false, "error": …} result the app shows (a 402's
                # top-up link included) instead of a crashed sidecar.
                raise StageError(str(err)) from err
            except Exception as err:  # noqa: BLE001
                ctx.emit(-1, f"moment {it['i'] + 1} scoring failed, skipping: {err}")
        done += len(chunk)
    return out


def _transcript_slice(segments: list[dict], start: float, end: float) -> tuple[str, str]:
    """(speaker-labeled transcript, flat text) for a window."""
    lines: list[str] = []
    flat: list[str] = []
    for seg in segments:
        if seg["end"] < start or seg["start"] > end:
            continue
        words = [w for w in seg.get("words", []) if start <= w["start"] < end]
        if not words:
            continue
        text = " ".join(w["word"] for w in words)
        speaker = seg.get("speaker", 0)
        lines.append(f"S{speaker}: {text}")
        flat.append(text)
    return "\n".join(lines), " ".join(flat)


def _events_in(timeline: list[dict], start: float, end: float, pad: float = 0.0) -> list[dict]:
    return [e for e in timeline if e["end"] >= start - pad and e["start"] <= end + pad]


def _events_desc(events: list[dict]) -> str:
    if not events:
        return "none detected"
    parts = []
    for e in events[:12]:
        parts.append(f"{e['type']} at {e['start'] - 0:.0f}s (conf {e.get('confidence', 0):.2f})")
    return "; ".join(parts)


def _window_pct(values: np.ndarray, grid_sec: float, start: float, end: float) -> float:
    """Percentile rank of this window's mean vs the whole video."""
    if len(values) == 0:
        return 0.0
    a, b = int(start / grid_sec), max(int(start / grid_sec) + 1, int(end / grid_sec))
    window_mean = float(np.mean(values[a : min(b, len(values))])) if a < len(values) else 0.0
    return float(np.mean(values <= window_mean))


class ScoreStage(Stage):
    name = "score"
    schema_version = 1

    def run(self, ctx: StageContext) -> dict:
        prior = ctx.prior or {}
        ingest = prior.get("ingest")
        diarize = prior.get("diarize")
        events = prior.get("events")
        cands = prior.get("candidates")
        if not (ingest and diarize and events and cands):
            raise StageError("Scoring needs ingest + diarize + events + candidates.")

        if music_mode.is_no_dialogue_mode(prior):
            return self._run_music(ctx, ingest, events, cands, mode=music_mode.mode_of(prior) or music_mode.MODE)

        llm_mode = ctx.settings.llm_mode
        try:
            # notify: a model switch shows up under JUDGE instead of the
            # moment counter silently taking longer.
            client = llm_mod.make_client(llm_mode, notify=lambda msg: ctx.emit(-1, msg))
        except llm_mod.LlmError as err:
            raise StageError(str(err)) from err

        segments = diarize["segments"]
        timeline = events["timeline"]
        curves = json.loads(Path(events["curves_path"]).read_text())
        arousal = np.asarray(curves.get("arousal", []), dtype=float)
        arousal_grid = float(curves.get("arousal_grid_sec", 0.5))
        arousal_source = curves.get("arousal_source", "dsp-proxy")
        heatmap = ingest.get("heatmap")
        scene_times = json.loads((ctx.job_dir / "scenes.json").read_text()) if (ctx.job_dir / "scenes.json").exists() else []

        heat_values = None
        if heatmap:
            duration = float(ingest["probe"]["duration_sec"])
            heat_values = np.zeros(int(np.ceil(duration)))
            for seg in heatmap:
                a, b = int(seg["start_time"]), int(np.ceil(seg["end_time"]))
                heat_values[max(0, a) : min(len(heat_values), b)] = seg["value"]

        # Calibrated constants (decision #13): loaded once per run, version
        # stamped into every clip's provenance.
        scoring_config = constants_mod.active()
        cv_constants = scoring_config["constants"]

        candidates = cands["candidates"]
        # Moments with too few words never cost a call.
        items: list[dict] = []
        for i, cand in enumerate(candidates):
            start, end = cand["start"], cand["end"]
            labeled, flat = _transcript_slice(segments, start, end)
            if len(flat.split()) < 20:
                continue
            window_events = _events_in(timeline, start, end)
            items.append(
                {
                    "i": i,
                    "cand": cand,
                    "labeled": labeled,
                    "context": {"duration": end - start, "events_desc": _events_desc(window_events)},
                }
            )
        from ..research.brief import brief_prompt_guidance, score_clip_against_brief, validate_brief

        research_brief = validate_brief((prior.get("research") or {}).get("brief") if isinstance(prior.get("research"), dict) else None)
        research_guidance = brief_prompt_guidance(research_brief)
        from ..context import format_business_prompt_data, is_bot_or_campaign_run, load_context

        business_guidance = ""
        if not is_bot_or_campaign_run(ctx.settings):
            business_guidance = format_business_prompt_data(load_context().get("sources") or [])
        batch_size = rubric.T1_BATCH_SIZE if client.backend in ("gemini", "claude") else 1
        t1_by_index = _score_t1(
            client,
            items,
            batch_size,
            ctx,
            research_guidance=research_guidance,
            business_guidance=business_guidance,
        )

        scored: list[dict] = []
        for item in items:
            i, cand, labeled = item["i"], item["cand"], item["labeled"]
            t1 = t1_by_index.get(i)
            if t1 is None:
                continue
            start, end = cand["start"], cand["end"]
            near_laughs = [e for e in _events_in(timeline, start, end, pad=3.0) if e["type"] == "laugh"]

            arousal_pct = _window_pct(arousal, arousal_grid, start, end)
            heatmap_pct = (
                _window_pct(heat_values, 1.0, start, end) if heat_values is not None else None
            )
            sub, adjustments = rubric.cross_validate(
                t1,
                laughs_near=near_laughs,
                arousal_pct=arousal_pct,
                heatmap_pct=heatmap_pct,
                constants=cv_constants,
            )
            scored.append(
                {
                    "start": start,
                    "end": end,
                    "curve_score": cand["curve_score"],
                    "channel_scores": cand["channel_scores"],
                    "t1_raw": t1,
                    "subscores": {k: round(v, 2) for k, v in sub.items()},
                    "adjustments": adjustments,
                    "arousal_pct": round(arousal_pct, 3),
                    "heatmap_pct": round(heatmap_pct, 3) if heatmap_pct is not None else None,
                    "summary": t1.get("summary", ""),
                    "transcript": labeled,
                }
            )

        if not scored:
            raise StageError("No candidate produced a scoreable transcript.")

        # Rank by best pre-visual platform score, take the finalists.
        def _text_rank(entry: dict) -> float:
            scores, _ = rubric.composite(
                entry["subscores"], entry["curve_score"], entry["heatmap_pct"], None,
                constants=cv_constants,
            )
            return max(scores.values())

        scored.sort(key=_text_rank, reverse=True)
        finalists = scored[: select_count((ingest.get("probe") or {}).get("duration_sec"))]

        # T2 visual pass + music brief on finalists only.
        supports_vision = client.backend in ("gemini", "claude")
        for j, entry in enumerate(finalists):
            ctx.emit(0.6 + j / max(1, len(finalists)) * 0.35, f"Visual pass {j + 1}/{len(finalists)}…")
            visual = None
            if supports_vision:
                times = frames_mod.sample_times(entry["start"], entry["end"], scene_times)
                imgs = frames_mod.extract_frames(
                    ingest["media_path"], times, ctx.job_dir / "t2frames"
                )
                if imgs:
                    try:
                        visual = client.generate_json(
                            "Rate these frames sampled from one candidate vertical clip. "
                            "Judge visual interest for short-form: expressions, motion, variety.",
                            rubric.T2_SCHEMA,
                            images=imgs,
                        )
                    except llm_mod.PublikStopError as err:
                        # out of balance / disconnected: stop now, resumable
                        # from checkpoints, rather than ship half-scored clips
                        raise StageError(str(err)) from err
                    except Exception:  # noqa: BLE001 — visual is optional evidence
                        visual = None
            entry["t2"] = visual

            platform_scores, comp_adjustments = rubric.composite(
                entry["subscores"], entry["curve_score"], entry["heatmap_pct"], visual,
                constants=cv_constants,
            )
            entry["adjustments"].extend(comp_adjustments)
            if research_brief is not None:
                opening_text = " ".join(entry.get("transcript", "").split()[:35])
                r_delta, r_basis = score_clip_against_brief(
                    research_brief,
                    duration_s=float(entry["end"]) - float(entry["start"]),
                    opening_text=opening_text,
                    transcript_text=entry.get("transcript", ""),
                    summary=entry.get("summary", ""),
                    hook_type=str((entry.get("t1_raw") or {}).get("hook_type") or ""),
                )
                if r_basis is not None:
                    if r_delta != 0.0:
                        platform_scores = {
                            k: round(max(0.0, min(100.0, float(v) + r_delta)), 2)
                            for k, v in platform_scores.items()
                        }
                        entry["adjustments"].append(
                            {
                                "rule": "research_brief",
                                "delta": r_delta,
                                "reason": "; ".join(r_basis.get("reasons") or []) or "Aligned with research brief",
                            }
                        )
                    entry["research_basis"] = r_basis
            entry["platform_scores"] = platform_scores
            entry["score"] = max(platform_scores.values())
            entry["best_platform"] = max(platform_scores, key=platform_scores.get)

            window_events = _events_in(timeline, entry["start"], entry["end"])
            fired, missing = rubric.signals_summary(
                laughs_near=[e for e in window_events if e["type"] == "laugh"],
                events_in_window=window_events,
                arousal_pct=entry["arousal_pct"],
                heatmap_pct=entry["heatmap_pct"],
                t2_ran=visual is not None,
                arousal_source=arousal_source,
            )
            entry["signals_fired"] = fired
            entry["signals_missing"] = missing
            entry["confidence"] = "standard" if client.backend in ("gemini", "claude") else "local-estimate"

            prior_mood = music_brief.mood_prior(window_events, entry["arousal_pct"])
            try:
                entry["music"] = client.generate_json(
                    music_brief.music_prompt(
                        entry["summary"], entry["transcript"], prior_mood, _events_desc(window_events)
                    ),
                    music_brief.MUSIC_SCHEMA,
                )
                entry["music"]["mood_prior"] = prior_mood
            except llm_mod.PublikStopError as err:
                raise StageError(str(err)) from err
            except Exception:  # noqa: BLE001 — a clip without a music brief still ships
                entry["music"] = None

        finalists.sort(key=lambda e: e["score"], reverse=True)
        for entry in finalists:
            entry.pop("transcript", None)  # bulky; review UI re-slices from diarize

        return {
            "llm_mode": llm_mode,
            "model": client.model,
            "clips": finalists,
            "scored_count": len(scored),
            "t2_ran": supports_vision,
            # publik API only: the gateway's charges for this run's calls
            # (x-publik-charge-micros). Answers from the local cache cost 0.
            "cost_micros": getattr(client, "spent_micros", None) if getattr(client, "provider", None) == "publik" else None,
            "calls": getattr(client, "calls", None),
            "scoring_config_version": scoring_config["version"],
            "scoring_constants": cv_constants,
        }

    def _run_music(
        self, ctx: StageContext, ingest: dict, events: dict, cands: dict, *, mode: str = music_mode.MODE
    ) -> dict:
        """Non-dialogue footage ("music" or "action"): ranked by DSP peak energy with zero LLM calls."""
        is_act = mode == music_mode.ACTION_MODE
        curves = json.loads(Path(events["curves_path"]).read_text())
        arousal = np.asarray(curves.get("arousal", []), dtype=float)
        arousal_grid = float(curves.get("arousal_grid_sec", 0.5))
        scoring_config = constants_mod.active()
        ctx.emit(0.5, f"Ranking the {'action' if is_act else 'music'} moments…", mode=mode)
        clips: list[dict] = []
        for cand in cands["candidates"]:
            start, end = cand["start"], cand["end"]
            pct = _window_pct(arousal, arousal_grid, start, end)
            score = round(float(cand["curve_score"]), 4)
            platforms = {name: score for name in rubric.PLATFORM_WEIGHTS}
            clips.append(
                {
                    "start": start,
                    "end": end,
                    "curve_score": cand["curve_score"],
                    "channel_scores": cand["channel_scores"],
                    "t1_raw": None,
                    "subscores": {},
                    "adjustments": [],
                    "arousal_pct": round(pct, 3),
                    "heatmap_pct": None,
                    "summary": (
                        "High-intensity gameplay action moment."
                        if is_act
                        else "Music moment: the most intense stretch of the song."
                    ),
                    "t2": None,
                    "platform_scores": platforms,
                    "score": score,
                    "best_platform": next(iter(platforms)),
                    "signals_fired": ["action_energy" if is_act else "music_energy"],
                    "signals_missing": ["transcript", "llm_judge", "visual_judge"],
                    "confidence": "action-estimate" if is_act else "music-estimate",
                    "music": None,
                    "mode": mode,
                }
            )
        from ..research.brief import build_clip_research_basis, validate_brief

        m_brief = validate_brief(((ctx.prior or {}).get("research") or {}).get("brief") if isinstance((ctx.prior or {}).get("research"), dict) else None)
        if m_brief is not None:
            for clip_item in clips:
                m_basis = build_clip_research_basis(
                    m_brief,
                    duration_s=float(clip_item["end"]) - float(clip_item["start"]),
                    summary=clip_item.get("summary", ""),
                )
                if m_basis is not None:
                    clip_item["research_basis"] = m_basis
        clips.sort(key=lambda c: c["score"], reverse=True)
        return {
            "llm_mode": None,
            "model": "action-dsp" if is_act else "music-dsp",
            "clips": clips[:SELECT_COUNT],
            "scored_count": len(clips),
            "t2_ran": False,
            "scoring_config_version": scoring_config["version"],
            "scoring_constants": scoring_config["constants"],
            "mode": mode,
        }
