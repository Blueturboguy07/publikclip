"""Render stage: finalist clips + trajectories + captions → finished 9:16
MP4s, each verified (streams present, duration sane) before being reported."""

from __future__ import annotations

import json
from pathlib import Path

from ..jobs.queue import Stage, StageContext, StageError, read_checkpoint


class RenderStage(Stage):
    name = "render"
    schema_version = 1

    def artifacts_ok(self, ctx: StageContext, data: dict) -> bool:
        if data.get("caption_preset") != ctx.settings.caption_preset:
            return False  # restyle requested → re-render
        if ctx.settings.profile == "autoclip":
            from ..autoclip_profile.stage import options_fingerprint

            if data.get("options_fingerprint") != options_fingerprint(ctx.settings.autoclip):
                return False  # the autoclip plan changed -> re-render
            if data.get("camera_settings") is not None and data.get("camera_settings") != ctx.settings.camera.__dict__:
                return False  # camera mode changed -> re-render
        elif data.get("camera_settings") != ctx.settings.camera.__dict__:
            return False  # made with another camera (or before 0.2.15, which did not write it down)
        return all(Path(c["path"]).exists() for c in data.get("outputs", []))

    def run(self, ctx: StageContext) -> dict:
        import numpy as np

        from ..captions import ass as ass_mod
        from ..captions import burned_detect
        from . import ffmpeg_bin, renderer

        if not ffmpeg_bin.supports_captions():
            ctx.emit(-1, "No caption-capable ffmpeg found — fetching one…")
            if not ffmpeg_bin.ensure_capable(progress=lambda f, m: ctx.emit(f, m)):
                ctx.emit(-1, "Caption burning unavailable — rendering without captions.")

        prior = ctx.prior or {}
        ingest = prior.get("ingest")
        diarize = prior.get("diarize")
        events = prior.get("events")
        score = prior.get("score")
        camera = prior.get("camera")
        if not (ingest and diarize and events and score and camera):
            raise StageError("Render needs every prior stage output.")

        if ctx.settings.profile == "autoclip":
            if not prior.get("autoclip"):
                raise StageError("Render (autoclip profile) needs the autoclip stage output.")
            from ..autoclip_profile.render import run_render

            return run_render(ctx)

        media = ingest["media_path"]
        probe = ingest["probe"]
        src_w, src_h = int(probe["width"]), int(probe["height"])
        segments = diarize["segments"]
        timeline = events["timeline"]
        curves = json.loads(Path(events["curves_path"]).read_text())
        rms = curves["rms"]
        grid = float(curves["grid_sec"])

        captions_ok = ffmpeg_bin.supports_captions()
        emoji_ok = ass_mod.emoji_probe() if captions_ok else False
        ctx.emit(-1, f"Emoji support: {'yes' if emoji_ok else 'no (dropping emoji)'}")

        # A restyle fills the folder that the checkpoint does not name. The new checkpoint, one
        # atomic write after the last clip, moves the session over: a stop before it changes nothing.
        now = read_checkpoint(ctx.job, self.name, self.schema_version) or {}
        in_use = {Path(o["path"]).parent.name for o in now.get("outputs", [])}
        out_dir = ctx.job_dir / ("clips-2" if "clips" in in_use else "clips")
        out_dir.mkdir(exist_ok=True)
        preset = ctx.settings.caption_preset
        outputs = []
        clips = score["clips"]
        for i, clip in enumerate(clips):
            traj_path = camera["trajectories"].get(str(i))
            if not traj_path or not Path(traj_path).exists():
                continue
            trajectory = json.loads(Path(traj_path).read_text(encoding="utf-8"))
            start, end = clip["start"], clip["end"]
            ctx.emit(i / max(1, len(clips)), f"Rendering clip {i + 1}/{len(clips)}…")

            # Words within the clip, clip-relative times (with ASR bracketed noise stripped).
            words = []
            for seg in segments:
                for w in ass_mod.clean_word_dicts(seg.get("words", [])):
                    if start <= w["start"] < end:
                        words.append(
                            ass_mod.Word(
                                text=w["word"],
                                start=round(w["start"] - start, 3),
                                end=round(min(w["end"], end) - start, 3),
                            )
                        )
            ass_mod.mark_emphasis(words, rms, grid, clip_start=start)
            clip_events = [
                {
                    "type": e["type"],
                    "start": round(max(0.0, e["start"] - start), 3),
                    "end": round(min(e["end"], end) - start, 3),
                }
                for e in timeline
                if e["end"] > start and e["start"] < end and e["type"] != "pause"
            ]
            burned = (
                burned_detect.detect_burned_captions(
                    media,
                    [{"start": start, "end": end}],
                    [trajectory],
                    [[{"word": w.text, "start": w.start, "end": w.end} for w in words]],
                    src_w=src_w,
                    src_h=src_h,
                )
                if captions_ok and words
                else burned_detect.BurnedCaptionResult(has_burned_captions=False)
            )
            words_for_ass = [] if burned.has_burned_captions else words
            events_for_ass = [] if burned.has_burned_captions else clip_events
            ass_path = out_dir / f"clip_{i:02d}.ass"
            ass_path.write_text(
                ass_mod.build_ass(words_for_ass, events_for_ass, preset_name=preset, emoji_ok=emoji_ok, mask_swears=ctx.settings.mask_swears),
                encoding="utf-8",
            )

            out_path = out_dir / f"clip_{i:02d}.mp4"
            try:
                renderer.render_clip(
                    media, out_path, start, end, trajectory,
                    ass_path if (captions_ok and not burned.has_burned_captions) else None, ass_mod.FONTS_DIR,
                    lufs=ctx.settings.lufs_target,
                    true_peak=ctx.settings.true_peak_db,
                    src_w=src_w, src_h=src_h,
                    source_fps=probe.get("fps"),
                )
            except RuntimeError as err:
                raise StageError(str(err)) from err
            check = renderer.verify_output(out_path, end - start)
            if not check["ok"]:
                raise StageError(
                    f"Clip {i} failed verification (duration {check['duration']:.1f}s, "
                    f"{check['width']}x{check['height']})."
                )
            outputs.append(
                {
                    "clip": i,
                    "path": str(out_path),
                    "ass": str(ass_path),
                    "score": clip["score"],
                    "best_platform": clip["best_platform"],
                    "duration": round(check["duration"], 2),
                    "words": len(words),
                    "event_tags": len(events_for_ass),
                    "burned_in_source_captions": bool(burned.has_burned_captions),
                    **({"research_basis": clip["research_basis"]} if isinstance(clip.get("research_basis"), dict) else {}),
                }
            )

        if not outputs:
            raise StageError("No clips were rendered.")
        return {
            "outputs": outputs,
            "emoji_ok": emoji_ok,
            "captions_burned": captions_ok,
            "caption_preset": preset,
            "camera_settings": ctx.settings.camera.__dict__.copy(),
            "trajectories": camera["trajectories"],
        }
