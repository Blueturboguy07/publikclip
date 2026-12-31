"""Camera stage: run the director over the selected finalist clips only —
the single biggest GPU/CPU saving vs reference implementations that reframe
the whole hour (ARCHITECTURE-DRAFT stage 7)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from ..jobs.queue import Stage, StageContext, StageError, note_camera_of_clips, whole_file
from ..models import registry, specs
from . import layouts, marks as marks_mod, tiles


def _scene_times(job_dir: Path) -> list[float]:
    """The exact times of the source's own picture cuts, as the candidates stage found them."""
    try:
        raw = json.loads((job_dir / "scenes.json").read_text())
    except (OSError, ValueError):
        return []
    return [float(t) for t in raw if isinstance(t, (int, float)) and not isinstance(t, bool)] if isinstance(raw, list) else []


def _sample_gray_frames(
    media: str, start: float, end: float, shots: list[tuple[int, int]], fps: int, n: int,
    keep_ranges: list | None = None,
) -> dict[int, "object"]:
    """Small grayscale thumbnails (160x90) sampled on kept frames inside shots lasting >= 0.5 s on the finished clip
    (HS20), for black-crop avoidance."""
    import cv2

    from . import still

    if keep_ranges and len(keep_ranges) > 1:
        ranges = [(float(a), float(b)) for a, b in keep_ranges]
        kept = [any(a - 1e-6 <= start + f / fps < b for a, b in ranges) for f in range(n)]
    else:
        kept = [True] * n

    min_frames = max(1, int(round(still.DARK_MIN_S * fps)))
    want: list[int] = []
    for s0, s1 in shots:
        ks = [f for f in range(max(0, s0), min(s1, n)) if kept[f]]
        if len(ks) < min_frames:
            continue
        if len(ks) >= 2 * fps:
            picks = (ks[len(ks) // 4], ks[len(ks) // 2], ks[(3 * len(ks)) // 4])
        else:
            picks = (ks[len(ks) // 2],)
        want.extend(picks)
    want = sorted(set(want))
    if not want:
        return {}
    cap = cv2.VideoCapture(media)
    if not cap.isOpened():
        return {}
    out: dict[int, "object"] = {}
    try:
        src_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        if src_fps <= 0.0:
            src_fps = float(fps)
        first_src = max(0, int(round((start + want[0] / fps) * src_fps)))
        cap.set(cv2.CAP_PROP_POS_FRAMES, first_src)
        cur = first_src
        for f in want:
            target = max(0, int(round((start + f / fps) * src_fps)))
            if target < cur or target - cur > 180:
                cap.set(cv2.CAP_PROP_POS_FRAMES, target)
                cur = target
            while cur < target:
                if not cap.grab():
                    break
                cur += 1
            ok, frame = cap.read()
            cur += 1
            if ok and frame is not None:
                small = cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA)
                out[f] = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    finally:
        cap.release()
    return out


def _faces_under_hook(ctx: StageContext, media: str | None, unit: dict, src_w: int, src_h: int) -> dict | None:
    """The faces of a finished edit while our hook shows: nothing else of it is analysed (HS9). None when nobody can tell."""
    hook = unit.get("hook_overlay")
    if not hook or not media:
        return None
    try:
        from . import asd as asd_mod
        from .detect import FaceDetector

        detector = FaceDetector(str(registry.ensure(specs.ULTRAFACE, lambda f, m: ctx.emit(-1, m))))
        found, _, _ = asd_mod.detection_pass(media, float(unit["start"]), float(hook["end"]) + 0.2, detector)
    except Exception as err:  # noqa: BLE001 - the hook then stays at its usual place
        ctx.emit(-1, f"camera: the faces under the hook could not be looked for ({err}).")
        return None
    return {f: [[round(b.x1 * src_w), round(b.y1 * src_h), round(b.x2 * src_w), round(b.y2 * src_h)] for b in boxes]
            for f, boxes in enumerate(found) if boxes}


def _whole_picture(full: list, src_w: int, src_h: int, source_cuts: list) -> list:
    """The trajectories of a clip that shows the whole width of the source from start to end (HS9, a layout wish): no
    crop, no punch, and only the cuts of the source itself. `whole_picture`: the rows of the screen the picture covers."""
    box = tiles.whole(src_w, src_h, layouts.aspect(layouts.FULL))
    high = int(round(layouts.WIDTH * src_h / src_w / 2)) * 2
    top = (layouts.HEIGHT - high) // 2
    out = []
    for n, traj in enumerate(full):
        theirs = set(source_cuts[n]) if n < len(source_cuts) else set()
        out.append(replace(
            traj, frames=[list(box) for _ in traj.frames], cuts=[c for c in traj.cuts if c in theirs], punches=[],
            meta={**traj.meta, "face_cut_s": 0.0, "whole_picture": [top, top + high]}))
    return out


class CameraStage(Stage):
    name = "camera"
    schema_version = 12  # 12: marks inside a tile, no step on a crop made smaller for a mark (HS19), room for even pixels (HS10), 11: a slow walk, exact places and turns across a cut (HS4, HS10), marks without the wall (HS19), 10: marks that are burned into the source (HS19), 9: the layout tall (HS9), 8: the tiles of a video call (HS9), 7: the layout of the clip (HS9), 3: the still camera, 4: the faces of every frame, exact times of all cuts, 5: lost heads (HS9, HS10), 6: short turns (HS10)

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
        from . import director, moments
        from ..autoclip_profile.options import AutoclipOptions
        from ..music import mode as music_mode
        from .detect import FaceDetector

        prior = ctx.prior or {}
        ingest = prior.get("ingest")
        diarize = prior.get("diarize")
        events = prior.get("events")
        score = prior.get("score")
        if not (ingest and diarize and events and score):
            raise StageError("Camera needs ingest + diarize + events + score outputs.")
        note_camera_of_clips(ctx.job_dir)

        media = ingest["media_path"]
        probe = ingest["probe"]
        src_w, src_h = int(probe["width"]), int(probe["height"])

        plan = prior.get("autoclip") if ctx.settings.profile == "autoclip" else None
        if plan is not None and plan.get("finished_edit"):
            return self._full_frame(ctx, plan, src_w, src_h, media)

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
        scene_times = _scene_times(ctx.job_dir)
        # Music and gameplay clips keep the follow camera; everything else is speech and stands still (HS3).
        no_speech = music_mode.is_music(prior) or music_mode.is_action(prior)
        opts = AutoclipOptions.from_json(ctx.settings.autoclip) if plan is not None else None
        words = moments.spoken_words(diarize["segments"], curves, tighten=bool(opts and opts.tighten))
        # autoclip profile: only the planned clips, a storyline clip has one
        # trajectory per segment (key "i" for segment 0, "i.s" for the rest).
        marks: list[list[float]] = []
        if plan is not None and not no_speech:
            try:
                marks = marks_mod.look(media, float(probe["duration_sec"]), src_w, src_h)
            except Exception as err:  # noqa: BLE001 - then the crops are chosen as if there were none
                ctx.emit(-1, f"camera: the source could not be looked at for burned-in marks ({err}).")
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
            unit = plan["units"][str(i)] if plan is not None else {}
            keep_ranges = unit.get("keep_ranges") if len(spans) == 1 else None
            ctx.emit(i / max(1, len(clips)), f"Directing clip {i + 1}/{len(clips)}…")
            analyses = [asd_mod.analyze_clip(media, start, end, detector, model, src_w, src_h) for start, end in spans]
            if plan is not None and not no_speech:
                for analysis, (start, end) in zip(analyses, spans):
                    try:
                        analysis.tilings = tiles.look(media, start, end, analysis, director.shots_of(analysis), src_w, src_h)
                    except Exception as err:  # noqa: BLE001 - then it counts as one ordinary picture
                        ctx.emit(-1, f"camera: a clip could not be looked at for the tiles of a video call ({err}).")
            gray_samples: list[dict] = []
            for analysis, (start, end) in zip(analyses, spans):
                try:
                    gray_samples.append(_sample_gray_frames(
                        media, start, end, director.shots_of(analysis), analysis.fps, analysis.frame_count,
                        keep_ranges=keep_ranges))
                except Exception:  # noqa: BLE001 - fall back to no dark-crop check
                    gray_samples.append({})
            exact_cuts: dict[tuple[int, int], float | None] = {}

            def direct(s_idx: int, start: float, end: float, since_change: float, since_zoom: float, layout: str):
                analysis = analyses[s_idx]
                clip_turns = [t for t in turns if t["end"] > start and t["start"] < end]
                traj = director.build_trajectory(
                    analysis, clip_turns, timeline, dynamics, grid,
                    start, end, src_w, src_h, ctx.settings,
                    follow=no_speech,
                    stressed=moments.stressed(words, start, end, curves),
                    punch_line=moments.punch_line(words, start, end, unit.get("payoff_end"), curves),
                    keep_ranges=keep_ranges,
                    prior_change_s=since_change,
                    prior_zoom_s=since_zoom,
                    layout=layout,
                    voices_known=len({t.get("speaker") for t in turns}) > 1,
                    marks=marks,
                    dark_samples=gray_samples[s_idx],
                )
                if traj.meta.get("camera") == "still":
                    known = [t - start for t in scene_times if start < t < end]
                    # cuts the candidates stage did not list, where the crop changes too: with the very frame of the cut
                    for c in analysis.scene_cuts:
                        at = c / analysis.fps
                        moved = 0 < c < len(traj.frames) and traj.frames[c] != traj.frames[c - 1]
                        if moved and all(abs(t - at) > 1.5 / analysis.fps for t in known):
                            if (s_idx, c) not in exact_cuts:
                                exact_cuts[s_idx, c] = asd_mod.exact_cut(media, start + at)
                            exact = exact_cuts[s_idx, c]
                            if exact is not None and abs(exact - start - at) <= 1.5 / analysis.fps:
                                known.append(exact - start)
                    traj.meta["picture_cuts"] = [round(t, 4) for t in sorted(known)]
                traj.meta["faces"] = analysis.faces   # where no picture and no hook may be put (HS7, HS9)
                traj.meta["hidden_faces"] = analysis.hidden_faces
                traj.meta["layout"] = layout
                return traj

            def direct_all(layout: str) -> list:
                since_change = since_zoom = float("inf")
                out = []
                for s_idx, (start, end) in enumerate(spans):
                    traj = direct(s_idx, start, end, since_change, since_zoom, layout)
                    length = traj.meta.get("length_s", end - start)
                    last_change, last_zoom = traj.meta.get("since_change_s"), traj.meta.get("since_zoom_s")
                    since_change = since_change + length if last_change is None else last_change
                    since_zoom = since_zoom + length if last_zoom is None else last_zoom
                    out.append(traj)
                return out

            made = direct_all(layouts.FULL)
            if opts is not None and opts.picture_layout != layouts.FULL and not opts.music_video:
                made = self._in_layout(ctx, made, direct_all, unit, spans, words, curves, opts,
                                       src=(src_w, src_h), source_cuts=[a.scene_cuts for a in analyses],
                                       music=music_mode.is_music(prior))
            for s_idx, ((start, end), analysis, traj) in enumerate(zip(spans, analyses, made)):
                suffix = "" if s_idx == 0 else f"_{s_idx}"
                # One name for each camera style: the clips on disk still belong to the old one
                # until the render step has made all the new ones.
                out_path = ctx.job_dir / f"trajectory_{i:02d}{suffix}_{ctx.settings.camera.speaker_change}.json"
                with whole_file(out_path) as tmp:
                    tmp.write_text(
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
                        ),
                        encoding="utf-8",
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
    def _in_layout(ctx: StageContext, full: list, direct_all, unit: dict, spans: list, words: list[dict], curves: dict, opts,
                   *, src: tuple[int, int] = (0, 0), source_cuts: list | None = None, music: bool = False) -> list:
        """The trajectories in the first layout of full, tall and bands in which the headline and the captions have a place
        clear of the faces (HS9). `full`: those of the full picture. With `opts.layout_wish` on a source (`src`) wider than
        it is tall, the whole width of the source goes before them, if both texts have a clear place around it."""
        from ..autoclip_profile import accents, render as render_mod, screen_plan
        from ..render import ffmpeg_bin

        segments = [{"start": a, "end": b} for a, b in spans]
        keep_ranges = unit.get("keep_ranges") if len(spans) == 1 else None
        pieces = accents.pieces_of(segments, keep_ranges if keep_ranges and len(keep_ranges) > 1 else None)
        try:
            if not ffmpeg_bin.supports_captions():
                return full
            said = screen_plan.flat_words(
                render_mod.cut_words(words, segments, keep_ranges, curves["rms"], float(curves["grid_sec"])), segments)
            punch_at = accents.punch_time(words, pieces, segments, unit.get("payoff_end"), curves)
            hook = unit["hook_overlay"] if render_mod._valid_hook(unit) else None  # noqa: SLF001

            def screen(made: list, layout: str):
                as_dicts = [{"clip_start": a, "clip_end": b, "fps": t.fps, "frames": t.frames, "cuts": t.cuts, "meta": t.meta}
                            for (a, b), t in zip(spans, made)]
                return screen_plan.arrange(unit, said, as_dicts, pieces, opts, hook=hook, captions=True, layout=layout,
                                           punch_at=punch_at)

            if opts.layout_wish == "blurred_background" and src[0] > src[1] and not music and not unit.get("finished_edit"):
                shown = _whole_picture(full, *src, source_cuts or [])
                if screen(shown, layouts.FULL) is not None:
                    return shown
            if screen(full, layouts.FULL) is not None:
                return full
            tall = direct_all(layouts.TALL)
            return tall if screen(tall, layouts.TALL) is not None else direct_all(layouts.BANDS)
        except Exception as err:  # noqa: BLE001 - never lose a clip to its layout
            ctx.emit(-1, f"camera: the layout of a clip could not be planned ({err}).")
            return full

    @staticmethod
    def _full_frame(ctx: StageContext, plan: dict, src_w: int, src_h: int, media: str | None = None) -> dict:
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
            faces = _faces_under_hook(ctx, media, unit, src_w, src_h)
            if faces is not None:
                traj["meta"] = {**(traj.get("meta") or {}), "faces": faces}
            out_path = ctx.job_dir / f"trajectory_{int(key):02d}.json"
            with whole_file(out_path) as tmp:
                tmp.write_text(json.dumps({"clip_start": start, "clip_end": end, **traj}), encoding="utf-8")
            trajectories[key] = str(out_path)
            stats.append({"clip": int(key), "tracks": 0, "switch_cuts": 0, "shot_cuts": len(cuts), "punches": 0})
        return {
            "trajectories": trajectories,
            "stats": stats,
            "camera_settings": ctx.settings.camera.__dict__.copy(),
            "autoclip_fingerprint": plan["options_fingerprint"],
        }
