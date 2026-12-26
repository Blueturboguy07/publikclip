"""Candidates stage: build every free channel, weigh them into the interest
curve, extract ~35 sentence-snapped candidate windows. No LLM spend here —
this count is the cost gate for T1/T2."""

from __future__ import annotations

import json
from pathlib import Path

from ..jobs.queue import Stage, StageContext, StageError
from ..music import mode as music_mode


def detect_scenes(media_path: str, progress=None) -> list[float]:
    """Scene-change timestamps via PySceneDetect ContentDetector (BSD-3) on
    a downscaled decode. On a static podcast this returns camera cuts; on
    gaming/vlog footage it captures visual pacing.

    `progress` (0..1) is called about once per percent: a long video in a format
    the graphics card cannot decode takes many minutes here."""
    from scenedetect import ContentDetector, open_video
    from scenedetect.scene_manager import SceneManager

    video = open_video(media_path)
    manager = SceneManager()
    detector = ContentDetector(threshold=27.0)
    total = video.duration.get_frames() if progress and video.duration else 0
    if total > 0:
        look = detector.process_frame
        step = max(1, total // 100)
        seen = 0

        def counted(*args, **kwargs):
            nonlocal seen
            seen += 1
            if seen % step == 0:
                progress(min(1.0, seen / total))
            return look(*args, **kwargs)

        detector.process_frame = counted
    manager.add_detector(detector)
    manager.auto_downscale = True
    manager.detect_scenes(video, show_progress=False)
    return [start.get_seconds() for start, _ in manager.get_scene_list()]


class CandidatesStage(Stage):
    name = "candidates"
    schema_version = 1

    def run(self, ctx: StageContext) -> dict:
        import numpy as np

        from . import curve as curve_mod
        from . import windows as windows_mod

        prior = ctx.prior or {}
        ingest = prior.get("ingest")
        diarize = prior.get("diarize")
        events = prior.get("events")
        if not (ingest and diarize and events):
            raise StageError("Candidates need ingest + diarize + events outputs.")

        if music_mode.is_no_dialogue_mode(prior):
            return self._run_music(ctx, prior)

        segments = diarize["segments"]
        duration = float(ingest["probe"]["duration_sec"])
        n = int(np.ceil(duration))

        curves_path = Path(events["curves_path"])
        if not curves_path.exists():
            raise StageError("curves.json missing — re-run events.")
        curves = json.loads(curves_path.read_text())

        ctx.emit(0.0, "Detecting scene changes…")
        try:
            scene_times = detect_scenes(
                ingest["media_path"],
                lambda f: ctx.emit(0.6 * f, "Detecting scene changes…"),
            )
        except Exception:  # noqa: BLE001 — scenes are a minor channel; degrade
            scene_times = []
        (ctx.job_dir / "scenes.json").write_text(json.dumps(scene_times))

        ctx.emit(0.6, "Building interest curve…")
        channels = {
            "heatmap": curve_mod.heatmap_channel(ingest.get("heatmap"), n),
            "dynamics": curve_mod.dynamics_channel(curves["dynamics"], curves["grid_sec"], n),
            "events": curve_mod.events_channel(events["timeline"], n),
            "turns": curve_mod.turns_channel(diarize["turns"], n),
            "arousal": curve_mod.arousal_channel(
                curves.get("arousal", []), curves.get("arousal_grid_sec", 0.5), n
            ),
            "scenes": curve_mod.scenes_channel(scene_times, n),
            "lexical": curve_mod.lexical_channel(segments, n),
        }
        # Research moment hints (RESEARCH.md 7.3): a channel only when at least one
        # usable hint exists, so a job without hints computes the identical curve.
        raw_hints = list(getattr(ctx.settings, "moment_hints", None) or []) + list(
            (getattr(ctx.settings, "autoclip", None) or {}).get("moment_hints") or []
        )
        hints = curve_mod.valid_hints(raw_hints, duration)
        if hints:
            channels["research"] = curve_mod.hints_channel(raw_hints, n)
        curve, effective_weights = curve_mod.interest_curve(channels)

        ctx.emit(0.8, "Extracting candidate windows…")
        from ..research.brief import brief_length_bounds

        brief = (prior.get("research") or {}).get("brief") if isinstance(prior.get("research"), dict) else None
        bounds = brief_length_bounds(brief)
        if bounds is not None:
            lmin, lmax, ltarget = bounds
            candidates = windows_mod.extract(
                curve,
                channels,
                segments,
                duration,
                min_len=lmin,
                max_len=lmax,
                target_len=ltarget,
            )
        else:
            candidates = windows_mod.extract(curve, channels, segments, duration)
        if not candidates:
            raise StageError(
                "No candidate moments found — the video may be too short or too quiet."
            )

        cand_json = [c.to_json() for c in candidates]
        if hints:
            # Hints only raise the interest of windows the curve already produced;
            # this flag records which windows overlap one (for reviews).
            for c, j in zip(candidates, cand_json):
                j["research_boost"] = any(c.start < b and a < c.end for a, b, _ in hints)

        # Persist the curve for the review UI's timeline visualization.
        (ctx.job_dir / "interest_curve.json").write_text(
            json.dumps({"per_sec": np.round(curve, 4).tolist()})
        )

        return {
            "candidates": cand_json,
            "count": len(candidates),
            "effective_weights": effective_weights,
            "scene_count": len(scene_times),
            "heatmap_present": bool(ingest.get("heatmap")),
        }

    def _run_music(self, ctx: StageContext, prior: dict) -> dict:
        """Music footage: the candidates are the windows music_moments chose in the ASR
        stage, not transcript moments. No speech channels, no scene scan."""
        import numpy as np

        asr, ingest, events = prior["asr"], prior["ingest"], prior["events"]
        duration = float(ingest["probe"]["duration_sec"])
        moments = sorted(asr.get("music_moments") or [], key=lambda m: -float(m["score"]))
        if not moments:
            raise StageError("No candidate moments found: no usable music moments in the audio.")
        (ctx.job_dir / "scenes.json").write_text("[]")

        curves = json.loads(Path(events["curves_path"]).read_text())
        rms = np.asarray(curves["rms"], dtype=float)
        grid = float(curves["grid_sec"])
        n = int(np.ceil(duration))
        per_sec = np.zeros(n)
        if len(rms):
            peak = float(rms.max()) or 1.0
            for sec in range(n):
                a, b = int(sec / grid), max(int(sec / grid) + 1, int((sec + 1) / grid))
                per_sec[sec] = float(np.mean(rms[a : min(b, len(rms))])) / peak if a < len(rms) else 0.0
        (ctx.job_dir / "interest_curve.json").write_text(
            json.dumps({"per_sec": np.round(per_sec, 4).tolist()})
        )

        mode = asr.get("mode") if asr.get("mode") in music_mode.FALLBACK_MODES else music_mode.MODE
        chan = "action" if mode == music_mode.ACTION_MODE else "music"
        ctx.emit(0.8, f"Using the {chan} peak-energy moments as candidates…", mode=mode)
        cands = []
        for m in moments:
            a, b = float(m["start"]), float(m["end"])
            cands.append(
                {
                    "start": round(a, 3),
                    "end": round(b, 3),
                    "peak_time": round((a + b) / 2.0, 3),
                    "curve_score": round(float(m["score"]), 4),
                    "channel_scores": {chan: round(float(m["score"]), 4)},
                }
            )
        return {
            "candidates": cands,
            "count": len(cands),
            "effective_weights": {chan: 1.0},
            "scene_count": 0,
            "heatmap_present": False,
            "mode": mode,
        }
