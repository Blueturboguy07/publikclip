"""Camera stage: run the director over the selected finalist clips only —
the single biggest GPU/CPU saving vs reference implementations that reframe
the whole hour (ARCHITECTURE-DRAFT stage 7)."""

from __future__ import annotations

import json
from pathlib import Path

from ..jobs.queue import Stage, StageContext, StageError
from ..models import registry, specs


class CameraStage(Stage):
    name = "camera"
    schema_version = 2

    def artifacts_ok(self, ctx: StageContext, data: dict) -> bool:
        if data.get("camera_settings") != ctx.settings.camera.__dict__:
            return False  # camera style changed → re-direct
        if ctx.settings.profile == "autoclip":
            from ..autoclip_profile.stage import options_fingerprint

            if data.get("autoclip_fingerprint") != options_fingerprint(ctx.settings.autoclip):
                return False  # the autoclip plan changed → re-direct
        return all(Path(p).exists() for p in data.get("trajectories", {}).values())

    def run(self, ctx: StageContext) -> dict:
        import numpy as np

        from . import asd as asd_mod
        from . import director
        from .detect import FaceDetector

        prior = ctx.prior or {}
        ingest = prior.get("ingest")
        diarize = prior.get("diarize")
        events = prior.get("events")
        score = prior.get("score")
        if not (ingest and diarize and events and score):
            raise StageError("Camera needs ingest + diarize + events + score outputs.")

        media = ingest["media_path"]
        probe = ingest["probe"]
        src_w, src_h = int(probe["width"]), int(probe["height"])

        plan = prior.get("autoclip") if ctx.settings.profile == "autoclip" else None
        if plan is not None and plan.get("finished_edit"):
            return self._full_frame(ctx, plan, src_w, src_h)

        ctx.emit(-1, "Loading vision models…")
        uf = registry.ensure(specs.ULTRAFACE, lambda f, m: ctx.emit(-1, m))
        fe = registry.ensure(specs.LR_ASD_FRONTEND, lambda f, m: ctx.emit(-1, m))
        be = registry.ensure(specs.LR_ASD_BACKEND, lambda f, m: ctx.emit(-1, m))
        detector = FaceDetector(str(uf))
        model = asd_mod.AsdModel(str(fe), str(be))

        curves = json.loads(Path(events["curves_path"]).read_text())
        dynamics = np.asarray(curves["dynamics"], dtype=float)
        grid = float(curves["grid_sec"])
        turns = diarize["turns"]
        timeline = events["timeline"]

        clips = score["clips"]
        # autoclip profile: only the planned clips, a storyline clip has one
        # trajectory per segment (key "i" for segment 0, "i.s" for the rest).
        trajectories: dict[str, str] = {}
        stats = []
        for i, clip in enumerate(clips):
            if plan is None:
                spans = [(clip["start"], clip["end"])]
            else:
                unit = plan["units"].get(str(i))
                if unit is None:
                    continue
                spans = [(seg["start"], seg["end"]) for seg in unit["segments"]]
            for s_idx, (start, end) in enumerate(spans):
                ctx.emit(i / max(1, len(clips)), f"Directing clip {i + 1}/{len(clips)}…")
                analysis = asd_mod.analyze_clip(media, start, end, detector, model, src_w, src_h)
                clip_turns = [t for t in turns if t["end"] > start and t["start"] < end]
                traj = director.build_trajectory(
                    analysis, clip_turns, timeline, dynamics, grid,
                    start, end, src_w, src_h, ctx.settings,
                )
                suffix = "" if s_idx == 0 else f"_{s_idx}"
                out_path = ctx.job_dir / f"trajectory_{i:02d}{suffix}.json"
                out_path.write_text(
                    json.dumps(
                        {
                            "clip_start": start,
                            "clip_end": end,
                            "fps": traj.fps,
                            "frames": traj.frames,
                            "cuts": traj.cuts,
                            "punches": traj.punches,
                            "union_locked": traj.union_locked,
                            "meta": traj.meta,
                        }
                    )
                )
                trajectories[str(i) if s_idx == 0 else f"{i}.{s_idx}"] = str(out_path)
                stat = {
                    "clip": i,
                    "tracks": traj.meta["tracks"],
                    "switch_cuts": traj.meta["switch_cuts"],
                    "shot_cuts": traj.meta["shot_cuts"],
                    "punches": len(traj.punches),
                }
                if s_idx:
                    stat["segment"] = s_idx
                stats.append(stat)

        out = {
            "trajectories": trajectories,
            "stats": stats,
            "camera_settings": ctx.settings.camera.__dict__.copy(),
        }
        if plan is not None:
            out["autoclip_fingerprint"] = plan["options_fingerprint"]
        return out

    @staticmethod
    def _full_frame(ctx: StageContext, plan: dict, src_w: int, src_h: int) -> dict:
        """A finished vertical edit keeps its own framing: no face tracking, no crop, no zoom."""
        from ..autoclip_profile import finished
        from . import director

        fps = director.ASD_FPS
        scene_path = ctx.job_dir / "scenes.json"
        scenes = json.loads(scene_path.read_text()) if scene_path.exists() else []
        trajectories: dict[str, str] = {}
        stats = []
        for key, unit in plan["units"].items():
            start, end = unit["start"], unit["end"]
            cuts = sorted({int(round((t - start) * fps)) for t in scenes if start < t < end})
            traj = finished.full_frame_trajectory(end - start, src_w, src_h, fps, cuts)
            out_path = ctx.job_dir / f"trajectory_{int(key):02d}.json"
            out_path.write_text(json.dumps({"clip_start": start, "clip_end": end, **traj}))
            trajectories[key] = str(out_path)
            stats.append({"clip": int(key), "tracks": 0, "switch_cuts": 0, "shot_cuts": len(cuts), "punches": 0})
        return {
            "trajectories": trajectories,
            "stats": stats,
            "camera_settings": ctx.settings.camera.__dict__.copy(),
            "autoclip_fingerprint": plan["options_fingerprint"],
        }
