"""Replay the finished automatic clip with the editor's overrides."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from pathlib import Path

from ..autoclip_profile import accents, cards, flags, headline, inserts, photos, retention, screen_plan, speech_captions
from ..camera import layouts, tiles
from ..captions import ass
from ..jobs import queue
from ..render import ffmpeg_bin, renderer
from .timeline import AudioItem, ClipEdit, Headline, TimeRemap, detect_dead_space


def _json_path(value):
    if isinstance(value, Path):
        return str(value)
    raise TypeError(type(value).__name__)


def _write_json(path: Path, value: dict) -> None:
    with queue.whole_file(path) as tmp:
        tmp.write_text(json.dumps(value, default=_json_path, ensure_ascii=False), encoding="utf-8")


def save_source(out_path, entry, document, trajectories, options, *, captions, shots, hook, effects, generated) -> Path:
    """Keep the assets and actual inputs that survived the automatic render."""
    folder = out_path.with_suffix(".edit-source")
    folder.mkdir(exist_ok=True)
    files = {}
    for asset in generated:
        dest = folder / asset.name
        asset.replace(dest)
        files[asset] = dest
    graphics = options.pop("graphics")
    stickers = options.pop("stickers")
    path = folder / "source.json"
    _write_json(path, {
        "entry": entry,
        "ass": document,
        "trajectories": trajectories,
        "options": {**options, "sfx_cues": None},
        "graphics": [
            {**g.to_json(), "path": files.get(g.path, g.path)} for g in graphics or ()
        ],
        "stickers": [
            {**s, "path": files.get(s["path"], s["path"])} for s in stickers or ()
        ],
        "captions": captions,
        "shots": [asdict(s) for s in shots],
        "hook": hook,
        "effects": [asdict(c) for c in effects],
    })
    return path


def is_automatic(render_data: dict, entry: dict) -> bool:
    return bool(entry.get("edit_source") or
                (render_data.get("profile") == "autoclip" and entry.get("segments")))


def read_source(entry: dict) -> dict | None:
    path = entry.get("edit_source")
    return queue.read_json_compat(Path(path)) if path else None


def source_ranges(entry: dict) -> list[tuple[float, float]]:
    return [tuple(r) for r in entry.get("keep_ranges") or
            [(seg["start"], seg["end"]) for seg in entry["segments"]]]


def _effect_path(effect: dict) -> Path:
    return Path(effect.get("path") or (retention.BUNDLED_SFX_DIR / f"{effect['name'].removesuffix('.wav')}.wav"))


def _audio_items(effects: list[dict]) -> list[AudioItem]:
    return [
        AudioItem(
            id=f"auto-sfx-{i}", library_id=e["name"], path=str(path), kind="sfx",
            start=e["time_s"], duration=_probe_audio_duration(str(path), path.stat().st_mtime_ns),
            gain_db=e["gain_db"],
        )
        for i, e in enumerate(effects) if (path := _effect_path(e)).is_file()
    ]


@lru_cache(maxsize=32)
def _probe_audio_duration(path: str, _mtime: int) -> float:
    import wave

    with wave.open(path, "rb") as wav:
        return round(wav.getnframes() / wav.getframerate(), 3)


def defaults(entry: dict, source: dict | None) -> ClipEdit:
    original = source["entry"] if source else entry
    ranges = source_ranges(original)
    start, end = min(a for a, _ in ranges), max(b for _, b in ranges)
    duration = sum(b - a for a, b in ranges)
    hook = source["hook"] if source else original.get("hook_overlay")
    shown = hook and (source is not None or any(
        l.get("type") == "text_info" and l.get("role") in ("headline", "hook_overlay") and l.get("adds_info")
        for l in original.get("layers", [])
    ))
    return ClipEdit(
        start=start, end=end,
        audio=_audio_items(source["effects"] if source else original.get("sfx_cues", [])),
        headline=Headline(text=hook["text"], enabled=True, start=float(hook["start"]),
                          end=round(min(duration, float(hook["end"])), 3)) if shown else
                 Headline(end=round(min(3.5, duration), 3)),
    )


def run_camera_mode(render_data: dict) -> str:
    return (render_data.get("camera_settings") or {}).get("speaker_change", "cut")


def headline_look(source: dict | None, entry: dict, baseline: ClipEdit) -> dict | None:
    """What the preview needs to draw the headline label like the render does."""
    if not baseline.headline.text:
        return None
    hook = source["hook"] if source else entry.get("hook_overlay")
    return {"text": baseline.headline.text, "center_y": int(hook.get("center_y") or cards.HOOK_CENTER_Y),
            "size": hook.get("size"), "rows": hook.get("rows"),
            "emoji": [str(p) for p, *_ in screen_plan.emoji_files(hook)[0]]}


def _entry_trajectories(entry: dict, render_data: dict) -> list[dict]:
    index = str(entry["clip"])
    keys = [index if n == 0 else f"{index}.{n}" for n in range(len(entry["segments"]))]
    paths = render_data.get("trajectories") or {}
    return [queue.read_json_compat(Path(paths[k])) for k in keys if k in paths and Path(paths[k]).is_file()]


def preview_trajectories(source: dict | None, render_data: dict, entry: dict, full_screen) -> list[dict]:
    segments = (source["entry"] if source else entry)["segments"]
    trajectories = source["trajectories"] if source else _entry_trajectories(entry, render_data)
    return [{"start": seg["start"], "end": seg["end"], "fps": t.get("fps", 25), "frames": full_screen(t)["frames"]}
            for seg, t in zip(segments, trajectories)]


def extra_cuts(words: list[dict], events: list[dict], bounds: ClipEdit) -> list[dict]:
    return detect_dead_space(words, events, bounds.start, bounds.end)


def _subtract_cuts(ranges, cuts):
    for a, b in ranges:
        cursor = a
        for cut in cuts:
            if cut["end"] <= cursor or cut["start"] >= b:
                continue
            if cut["start"] > cursor:
                yield cursor, cut["start"]
            cursor = max(cursor, cut["end"])
        if cursor < b:
            yield cursor, b


def edited_ranges(original, edit, cuts):
    """Intersect the original cut with the new bounds, keeping its playback order."""
    first, last = min(a for a, _ in original), max(b for _, b in original)
    ranges = [(max(a, edit.start), min(b, edit.end)) for a, b in original]
    if edit.start < first:
        ranges.insert(0, (edit.start, min(first, edit.end)))
    if edit.end > last:
        ranges.append((max(last, edit.start), edit.end))
    ranges = [(a, b) for a, b in ranges if b > a]
    if not ranges:
        ranges = [(edit.start, edit.end)]
    if not edit.remove_dead_space:
        return ranges
    active = [c for i, c in enumerate(cuts) if not c["kept"] and i not in edit.disabled_cuts]
    return list(_subtract_cuts(ranges, active)) or ranges


def _legacy_graphic(record: dict, folder: Path, fps: float):
    x, y, w, h = record["box"]
    name = record["name"]
    fields = (record["start_s"], record["end_s"], x + w // 2, y + h // 2, w, h, record["word"])
    path = record.get("path")
    kind = record.get("kind")
    if kind == "flag":
        country = name.removeprefix("flag_")
        graphic = flags.Flag(name, Path(path or country), *fields, country)
    elif kind == "photograph":
        graphic = photos.Photo(name, Path(path or photos.FOLDER / record["file"]), *fields,
                               record["source"], record["author"], record["licence"], record["file"])
    else:
        asset = accents.cutout_file(name) if not path else (Path(path), 0)
        if not asset:
            raise RuntimeError(f"The saved image {name} is missing.")
        return accents.Graphic(name, asset[0], *fields)
    return graphic if path else inserts.make(graphic, folder, fps)


def _stage(job_dir: Path, name: str) -> dict:
    return queue.read_json_compat(job_dir / f"{name}.json")["data"]


def _legacy_source(job_dir, entry, render_data, settings, ingest, diarize, events, folder):
    """Recover replay inputs recorded before the editor stored a render recipe."""
    from ..autoclip_profile import render as auto
    from ..autoclip_profile.options import AutoclipOptions

    if entry.get("layout", layouts.FULL) not in (layouts.FULL, layouts.TALL, layouts.BANDS):
        raise RuntimeError("Another version made this clip. Make the clips again to edit it.")
    index = str(entry["clip"])
    segments = entry["segments"]
    trajectories = [
        {"clip_start": seg["start"], **queue.read_json_compat(Path(render_data["trajectories"][key]))}
        for n, seg in enumerate(segments) for key in [index if n == 0 else f"{index}.{n}"]
    ]
    plan_path = job_dir / "autoclip.json"
    unit = _stage(job_dir, "autoclip").get("units", {}).get(index, {}) if plan_path.is_file() else {}
    document = Path(entry["ass"]).read_text(encoding="utf-8") if render_data.get("captions_burned", True) else ""
    has_hook = any(_style(line) in {"Hook", "HookBox", "HookShadow"} or _style(line).startswith("Hook")
                   for line in document.splitlines())
    hook = entry.get("hook_overlay") if has_hook else None
    keep = entry.get("keep_ranges")
    curves = queue.read_json_compat(Path(events["curves_path"]))
    words = [w for seg in diarize["segments"] for w in seg.get("words", [])]
    segment_words = auto.cut_words(ass.clean_word_dicts(words), segments, keep, curves["rms"], curves["grid_sec"])
    flat = screen_plan.flat_words(segment_words, segments)
    opts = AutoclipOptions.from_json(settings.autoclip)
    probe = ingest["probe"]
    source_fps = probe.get("fps") or renderer.probe_source_fps(ingest["media_path"])
    fps = renderer.resolve_output_fps(source_fps, auto._fps_of(trajectories[0]), max_fps=opts.output_fps_cap)
    stickers = []
    if hook and not entry.get("accents_failed"):
        for i, (path, x, y, size) in enumerate(screen_plan.emoji_files(hook)[0]):
            dest = folder / f"emoji_{i}.png"
            stickers.append({"path": headline.ensure_emoji_contrast(path, size, dest), "x": x, "y": y, "size": size,
                             "start": hook["start"], "end": hook["end"]})
    vo = unit.get("vo") if entry.get("vo") else None
    drop = (unit.get("cut_plan") or {}).get("drop") if (entry.get("evidence", {}).get("cut_plan") or {}).get("applied") else None
    visual = retention.resolve_visual_overlays(
        unit, job_dir, enabled=bool(entry.get("visual_overlay_count")), max_overlays=opts.max_visual_overlays,
        clip_duration=sum(b - a for a, b in source_ranges(entry)),
    )
    return {
        "entry": entry, "ass": document, "trajectories": trajectories,
        "options": dict(lufs=settings.lufs_target, true_peak=settings.true_peak_db,
                        src_w=int(probe["width"]), src_h=int(probe["height"]),
                        source_fps=source_fps, max_fps=opts.output_fps_cap, x264_crf=opts.x264_crf,
                        loop_clip=bool(entry.get("loop")), loop_fade=entry.get("loop_end") == "fade",
                        keep_ranges=keep, drop=drop, visual_overlays=visual, spoken=[(w["start"], w["end"]) for w in flat],
                        shot_cuts=auto._shot_cut_frames(auto._load_scene_times(job_dir), segments[0]["start"],
                                                       segments[0]["end"], auto._fps_of(trajectories[0])),
                        voice_wav=(vo or {}).get("wav"), voice_start=(vo or {}).get("start_s", 0),
                        voice_s=(vo or {}).get("duration_s", 0)),
        "graphics": [dict(g.to_json(), path=str(g.path)) for g in
                     (_legacy_graphic(g, folder, fps) for g in entry.get("graphics", []))],
        "stickers": stickers, "hook": hook, "effects": entry.get("sfx_cues", []),
        "captions": flat if ass.count_cap_dialogues(document) else [],
        "shots": [],
    }


@dataclass(frozen=True)
class Slice:
    start: float
    end: float
    at: float
    original_at: float | None

    @property
    def duration(self) -> float:
        return self.end - self.start


def _slices(original, ranges) -> list[Slice]:
    offsets = TimeRemap(original).output_ranges
    result = []
    at = 0.0
    for start, end in ranges:
        old_at = next((o + start - a for (a, b), (o, _) in zip(original, offsets)
                       if a <= start < end <= b + 1e-6), None)
        result.append(Slice(start, end, at, old_at))
        at += end - start
    return result


def _style(line: str) -> str:
    return line.split(",", 4)[3] if line.startswith("Dialogue:") else ""


def _with_style(document, styles, styles_from, dialogues):
    result = []
    for line in document.splitlines(keepends=True):
        if _style(line) in styles or (line.startswith("Style: ") and line[7:].split(",", 1)[0] in styles):
            continue
        if line.startswith("[Events]"):
            result.extend(line for line in styles_from.splitlines(keepends=True)
                          if line.startswith("Style: ") and line[7:].split(",", 1)[0] in styles)
        result.append(line)
    return "".join(result) + "".join(dialogues)


def _caption_document(source: dict, preset: str | None, duration: float) -> str:
    document = source["ass"]
    if not document or not preset or preset not in ass.PRESETS or preset == source["entry"].get("caption_look"):
        return document
    look = ass.PRESETS[preset]
    chunks = speech_captions.chunk(source["captions"], look, duration, colored=False)
    shots = [speech_captions.Shot(**s) for s in source["shots"]]
    return _with_style(document, {"Cap"}, ass._header(look), speech_captions.dialogues(chunks, shots, look))


def _old_times(pieces: list[Slice], start: float, end: float):
    """Project a user placement on the output clock back onto the replay clock."""
    for piece in pieces:
        a, b = max(piece.at, start), min(piece.at + piece.duration, end)
        if piece.original_at is not None and b > a:
            offset = piece.original_at - piece.at
            yield a + offset, b + offset


def _new_times(pieces: list[Slice], start: float, end: float):
    for piece in pieces:
        if piece.original_at is None:
            continue
        a, b = max(start, piece.original_at), min(end, piece.original_at + piece.duration)
        if b > a:
            offset = piece.at - piece.original_at
            yield a + offset, b + offset


def _merge_spans(spans):
    merged = []
    for a, b in spans:
        if merged and abs(merged[-1][1] - a) < 0.001:
            merged[-1] = merged[-1][0], b
        else:
            merged.append((a, b))
    return merged


def _label_for(hook: dict, text: str) -> dict:
    """The automatic label with the user's words. Its size and rows were chosen for the old words."""
    return hook if text == hook["text"] else {**hook, "text": text, "size": None, "rows": None}


def _label_stickers(source: dict, drawn: dict, folder: Path) -> list[dict]:
    if drawn["text"] == source["hook"]["text"] or not source["stickers"]:
        return source["stickers"]
    return [
        {"path": headline.ensure_emoji_contrast(p, size, folder / f"changed_emoji_{i}.png"), "x": x, "y": y, "size": size}
        for i, (p, x, y, size) in enumerate(screen_plan.emoji_files(drawn)[0])
    ]


def _headline_document(document, source, baseline, edit, shown, pieces, duration, folder):
    base = baseline.headline
    hook = source["hook"]
    if edit.headline == base and hook:
        return document, source["stickers"]
    styles = {_style(line) for line in document.splitlines() if _style(line).startswith("Hook")}
    if not shown:
        return _with_style(document, styles, "", []), []
    text, start, end = shown
    user_typed = text.strip() != (base.text.strip() if base else "")
    spans = _merge_spans(_old_times(pieces, start, end))
    if not document:
        document = ass._header(ass.PRESETS["classic"])
    if hook:
        drawn = _label_for(hook, text)
        lines = [line for a, b in spans for line in cards.hook_dialogue(
            text, drawn["archetype"], a, b + (0.2 if b >= duration - 0.05 else 0.0),
            center_y=int(drawn.get("center_y") or cards.HOOK_CENTER_Y), size=drawn.get("size"),
            rows=drawn.get("rows"), emoji=len(drawn.get("emoji") or []),
            mask=not user_typed,
        )]
        stickers = [{**s, "start": a, "end": b} for a, b in spans for s in _label_stickers(source, drawn, folder)]
        return _with_style(document, styles, document, lines), stickers
    headlines = [ass.build_ass([], [], headline=Headline(text, True, a, b + (0.2 if b >= duration - 0.05 else 0)),
                               mask_headline=not user_typed)
                 for a, b in spans]
    lines = [line for doc in headlines for line in doc.splitlines(keepends=True) if _style(line) == "Headline"]
    return _with_style(document, styles | {"Headline"}, headlines[0] if headlines else "", lines), []


def _run(args: list[str], duration: float) -> None:
    proc = ffmpeg_bin.run([ffmpeg_bin.ffmpeg(), "-y", "-v", "error", *args],
                          renderer.encode_limit_s(duration), "Rendering the clip", capture_output=True, text=True)
    if proc.returncode:
        raise RuntimeError(f"Clip render failed: {proc.stderr[-800:]}")


def _save_original_audio(entry, folder, out_path):
    audio = folder / "original.m4a"
    if not audio.is_file() and not entry.get("edited") and out_path.is_file():
        with queue.whole_file(audio) as tmp:
            _run(["-i", str(out_path), "-map", "0:a:0", "-c:a", "copy", str(tmp)], entry["duration"])
    return audio if audio.is_file() else None


def _locked_trajectory(traj, options, mode):
    src_w, src_h = options["src_w"], options["src_h"]
    meta = traj.get("meta") or {}
    frames = traj["frames"]
    if mode == "locked":
        from statistics import median

        boxes = [f for f in frames if not tiles.is_whole(f, src_h)]
        middle = median(f[0] + f[2] / 2 for f in boxes) if boxes else src_w / 2
        w, h, _, y = renderer.default_crop_box(src_w, src_h, layouts.aspect(layouts.of(traj)))
        frame = [min(src_w - w, max(0, middle - w / 2)), y, w, h]
        frames = [frame] * len(frames)
    elif mode == "cut":
        # Retain the original shot crops between its recorded cuts.
        changes = {0, *(meta.get("picture_cuts") or []), *(traj.get("cuts") or [])}
        held = frames[0]
        for i, frame in enumerate(frames):
            if i in changes:
                held = frame
            if i == 0:
                result = []
            result.append(held)
        frames = result
    return {**traj, "frames": frames,
            "meta": {**meta, "camera": "still" if mode in ("cut", "locked") else "follow",
                     "picture_cuts": meta.get("picture_cuts") if mode == "cut" else []}}


def _extension(auto, directory, media, piece, segment, trajectory, options, words, shown, hook, preset, index):
    """Source newly included by moving a trim handle outside the original clip."""
    out_path = directory / f"edge-{index}.mp4"
    frame = trajectory["frames"][0 if piece.start < segment["start"] else -1]
    traj = {"fps": trajectory["fps"], "frames": [frame], "meta": {"layout": layouts.of(trajectory)}}
    cap_words = [ass.Word(w["word"], max(0, w["start"] - piece.start), min(piece.duration, w["end"] - piece.start))
                 for w in words if w["end"] > piece.start and w["start"] < piece.end]
    hl = None
    if shown:
        text, start, end = shown
        a, b = max(start, piece.at), min(end, piece.at + piece.duration)
        if b > a:
            hl = Headline(text, True, a - piece.at, b - piece.at + 0.2)
    doc = ass.build_ass(
        cap_words, [], preset_name=preset or "classic", headline=hl if not hook else None, mask_headline=False,
    )
    if hl and hook:
        doc = cards.splice_into_header(doc, cards.hook_style_lines(hook["archetype"]))
        doc += "".join(cards.hook_dialogue(
            hl.text, hook["archetype"], hl.start, hl.end, center_y=int(hook.get("center_y") or cards.HOOK_CENTER_Y),
            size=hook.get("size"), rows=hook.get("rows"), emoji=len(hook.get("emoji") or []), mask=False,
        ))
    ass_path = out_path.with_suffix(".ass")
    ass_path.write_text(doc, encoding="utf-8")
    edge_opts = {k: options[k] for k in ("lufs", "true_peak", "src_w", "src_h", "source_fps", "max_fps", "x264_crf")}
    auto.render_unit(media, out_path, [{"start": piece.start, "end": piece.end}], [traj], ass_path, ass.FONTS_DIR, **edge_opts)
    return out_path


def _assemble(output, core, original_audio, slices, edges, duration, uncut, items, duck_intensity, fresh_audio=False):
    from ..audio_library import library as audio_lib
    from .render_clip import _audio_mix_filters

    args = ["-i", str(core)]
    audio_input = 0
    if original_audio:
        audio_input = 1
        args += ["-i", str(original_audio)]
    chains = []
    video_label, audio_label = "0:v", f"{audio_input}:a"
    next_input = audio_input + 1
    if not uncut:
        concat = []
        for i, piece in enumerate(slices):
            v, a = video_label, audio_label
            start = piece.original_at
            if start is None:
                args += ["-i", str(edges[i])]
                v, a = f"{next_input}:v", f"{next_input}:a"
                next_input += 1
                start = 0.0
            end = start + piece.duration
            chains.extend([
                f"[{v}]trim=start={start:.6f}:end={end:.6f},setpts=PTS-STARTPTS[sv{i}]",
                f"[{a}]atrim=start={start:.6f}:end={end:.6f},asetpts=PTS-STARTPTS[sa{i}]",
            ])
            concat.append(f"[sv{i}][sa{i}]")
        chains.append("".join(concat) + f"concat=n={len(slices)}:v=1:a=1[sv][sa]")
        video_label, audio_label = "sv", "sa"
    if items:
        chains.append(f"[{audio_label}]anull[ac]")
        inputs, filters, audio_label = _audio_mix_filters(items, duck_intensity, next_input, audio_lib.load_index())
        args += inputs
        chains.extend(filters)
        chains.append(f"[{audio_label}]alimiter=limit=0.89:level=false:latency=true[aout]")
        audio_label = "aout"

    def target(label):
        return f"[{label}]" if ":" not in label else label

    if chains:
        args += ["-filter_complex", ";".join(chains)]
    if uncut:
        video_codec = ["-c:v", "copy"]
    elif renderer.videotoolbox_available():
        video_codec = ["-c:v", "h264_videotoolbox", "-b:v", renderer.VT_BITRATE, "-allow_sw", "1"]
    else:
        video_codec = ["-c:v", "libx264", "-preset", "medium", "-crf", str(renderer.X264_CRF)]
    audio_codec = ["-c:a", "copy"] if uncut and not items else ["-c:a", "aac", "-b:a", "192k"]
    _run([*args, "-map", target(video_label), "-map", target(audio_label),
          *video_codec, *audio_codec, "-movflags", "+faststart", str(output)], duration)


def _shown_headline(source, baseline, edit, pieces, duration):
    hl = edit.headline
    if not hl:
        return None
    base = baseline.headline
    if source["hook"] and hl.start == base.start and hl.end == base.end:
        original_duration = TimeRemap(source_ranges(source["entry"])).output_duration
        if base.start < 0.05 and base.end >= original_duration - 0.05:
            return ass.active_headline(replace(hl, start=0, end=duration), duration)
        if hl == base:
            spans = list(_new_times(pieces, base.start, base.end))
            return (hl.text, spans[0][0], spans[-1][1]) if spans else None
    return ass.active_headline(hl, duration)


def _mixed_items(audio, original, pieces):
    by_id = {a.id: a for a in original}
    for item in audio:
        if item == by_id.get(item.id):
            # The automatic placement is on the original output clock.
            for a, b in _new_times(pieces, item.start, item.start + item.duration):
                yield replace(item, start=a, duration=b - a)
        else:
            yield item


def _update_record(source, edit, baseline, shown, pieces, items, document, check, loud, video, out_path):
    from ..autoclip_profile import phash
    from ..render import qc

    original = source["entry"]
    evidence = original.get("evidence", {}).copy()
    layers = []
    for layer in original.get("layers", evidence.get("layers", [])):
        if layer.get("role") in ("headline", "hook_overlay") or layer.get("type") == "sfx":
            continue
        if "start_s" in layer and "end_s" in layer:
            for a, b in _merge_spans(_new_times(pieces, layer["start_s"], layer["end_s"])):
                layers.append({**layer, "start_s": round(a, 3), "end_s": round(b, 3)})
        else:
            layers.append(layer)
    hook = None
    if shown:
        text, a, b = shown
        previous = next((l for l in original.get("layers", []) if l.get("role") in ("headline", "hook_overlay")), {})
        # Keep the original information verdict when the displayed text is the same.
        adds_info = previous.get("adds_info", True) if text == baseline.headline.text else True
        layers.insert(0, {**previous, "type": "text_info", "role": "headline", "text": text,
                          "start_s": round(a, 3), "end_s": round(b, 3), "adds_info": adds_info})
        hook = {**(source["hook"] or {}), "text": text, "start": a, "end": b}
    placed_audio = []
    for item in items:
        a, b = item.start, min(item.start + item.duration, check["duration"])
        if b > a:
            layers.append({"type": item.kind, "name": item.library_id, "start_s": round(a, 3),
                           "end_s": round(b, 3), "adds_info": False})
            if item.kind == "sfx":
                placed_audio.append({"name": item.library_id, "time_s": round(a, 3), "gain_db": item.gain_db})
    for overlay in edit.overlays:
        if not Path(overlay.image_path).is_file() or overlay.start >= check["duration"]:
            continue
        layers.append({"type": "graphic", "start_s": overlay.start,
                       "end_s": min(overlay.end, check["duration"]), "adds_info": False})

    duration = round(check["duration"], 2)
    kept = [[p.start, p.end] for p in pieces]
    hash_record = phash.clip_phash(str(video), duration)
    count = ass.count_cap_dialogues(document)
    look = edit.caption_preset or original.get("caption_look")
    # The final video can be cut after ASS is applied. Probe the final opening and
    # keep the caption count on the final output clock.
    qc_result = qc.verify_burned_subtitles(
        video, None, require_spoken_captions=False, caption_preset=look or "classic",
    ).to_json()
    qc_result["cap_dialogue_count"] = count
    previous_reason = original.get("exclude_reason") if original.get("excluded") else None
    reason = previous_reason if previous_reason not in ("loudness_off_target",) else None
    if loud.get("ok") is False:
        reason = reason or "loudness_off_target"
    if not qc_result["ok"]:
        reason = reason or f"qc_failed:{qc_result['reason']}"
    info_s, info_ratio = cards.added_value(layers, duration)
    updated = {
        "layers": layers, "headline": shown[0] if shown else None, "headline_missing": shown is None,
        "loudness": loud, "excluded": bool(reason), "qc": qc_result, "phash": hash_record["phash"] if hash_record else None,
        "cap_dialogue_count": count, "sfx_cue_count": len(placed_audio), "sfx_cues": placed_audio,
        "added_value_seconds": info_s, "added_value_ratio": info_ratio, "caption_look": look,
    }
    evidence.update(updated, source_start_end=kept, keep_ranges=kept, runtime_s=duration, hook=hook)
    if evidence.get("judge"):
        evidence["judge"] = {**evidence["judge"], "originality_pass": bool(info_s and not reason),
                             "reasons": [reason] if reason else []}
    entry = {
        **original, **updated, "path": str(out_path), "hook_overlay": hook, "duration": duration,
        "keep_ranges": kept, "caption_preset": edit.caption_preset or original.get("caption_preset"),
        "phash_frames": hash_record["frames"] if hash_record else None, "exclude_reason": reason,
    }
    return entry, evidence


def render_edit(job_dir, job_render, rendered, edit, settings, ingest, diarize, events, score_clip, emit):
    import tempfile

    from ..autoclip_profile import render as auto
    from ..render.evidence import file_sha256, write_render_evidence
    from .timeline import edit_hash

    out_path = Path(rendered["path"])
    if not out_path.is_absolute():
        out_path = job_dir / out_path
    folder = out_path.with_suffix(".edit-source")
    folder.mkdir(exist_ok=True)
    source_path = folder / "source.json"
    source = read_source(rendered)
    if source is None:
        if source_path.is_file():
            source = queue.read_json_compat(source_path)
        else:
            source = _legacy_source(job_dir, rendered, job_render, settings, ingest, diarize, events, folder)
            _write_json(source_path, source)
    else:
        source_path = Path(rendered["edit_source"])
        folder = source_path.parent

    original = source["entry"]
    baseline = defaults(original, source)
    ranges = source_ranges(original)
    words = [w for seg in diarize["segments"] for w in seg.get("words", [])]
    bound = ClipEdit(max(0, baseline.start - 45), min(ingest["probe"]["duration_sec"], baseline.end + 45))
    cuts = extra_cuts(words, events["timeline"], bound)
    selected = edited_ranges(ranges, edit, cuts)
    pieces = _slices(ranges, selected)
    uncut = ranges == selected
    original_duration = TimeRemap(ranges).output_duration
    duration = original["duration"] if uncut else TimeRemap(selected).output_duration

    shown = _shown_headline(source, baseline, edit, pieces, duration)
    document = _caption_document(source, edit.caption_preset, original_duration)
    document, stickers = _headline_document(document, source, baseline, edit, shown, pieces, original_duration, folder)
    if document and not ffmpeg_bin.supports_captions():
        raise RuntimeError("The clip needs FFmpeg subtitle support. Install it and render again.")

    original_audio = _save_original_audio(rendered, folder, out_path)
    base_audio = {a.id: a for a in baseline.audio}
    unchanged_audio = all(a in edit.audio for a in baseline.audio)
    extensions = any(p.original_at is None for p in pieces)
    reusable_audio = original_audio if unchanged_audio else None
    items = list(_mixed_items(edit.audio, baseline.audio, pieces))
    mixed = [a for a in items if (not reusable_audio or a.id not in base_audio) and Path(a.path).is_file()]
    options = source["options"].copy()
    if options.get("voice_wav"):
        options["voice_wav"] = Path(options["voice_wav"])
    trajectories = source["trajectories"]
    if edit.camera_mode and edit.camera_mode != run_camera_mode(job_render):
        trajectories = [_locked_trajectory(t, options, edit.camera_mode) for t in trajectories]
    overlays = [dict(o.to_json(), start=a, end=b) for o in edit.overlays
                for a, b in _merge_spans(_old_times(pieces, o.start, o.end))]
    fps = renderer.resolve_output_fps(options.get("source_fps"), auto._fps_of(trajectories[0]),
                                      max_fps=options["max_fps"])
    graphics = [_legacy_graphic(record, folder, fps) for record in source["graphics"]]
    media = ingest["media_path"]
    emit(-1, "Rendering clip...")
    with tempfile.TemporaryDirectory(prefix=".edit-", dir=out_path.parent) as scratch:
        working = Path(scratch)
        ass_path = working / "clip.ass"
        ass_path.write_text(document, encoding="utf-8")
        core = working / "core.mp4"
        loud = auto.render_unit(media, core, original["segments"], trajectories, ass_path if document else None,
                               ass.FONTS_DIR, **options, graphics=graphics, stickers=stickers, edit_overlays=overlays)
        edges = {}
        if extensions:
            hook = _label_for(source["hook"], shown[0]) if shown and source["hook"] else None
            for i, piece in enumerate(pieces):
                if piece.original_at is None:
                    n = 0 if piece.start < baseline.start else -1
                    edges[i] = _extension(auto, working, media, piece, original["segments"][n], trajectories[n],
                                          options, words if source["captions"] else [], shown, hook, edit.caption_preset, i)

        with tempfile.NamedTemporaryFile(prefix=f".{out_path.stem}-", suffix=".mp4", dir=out_path.parent, delete=False) as sibling:
            candidate = Path(sibling.name)
        try:
            if uncut and not reusable_audio and not mixed:
                queue.replace_with_retry(core, candidate)
            else:
                _assemble(candidate, core, reusable_audio, pieces, edges, duration, uncut, mixed,
                          (score_clip.get("music") or {}).get("duck_intensity") or "medium")
            check = renderer.verify_output(candidate, duration)
            if not check["ok"] or abs(check["duration"] - duration) > 0.1:
                raise RuntimeError("Clip render failed: the picture, sound or length did not match the edit.")
            if reusable_audio and uncut and not mixed:
                loud = original["loudness"]
            elif mixed or not uncut:
                lufs, peak = renderer.loudness_of(candidate)
                loud = {**loud, "lufs": lufs, "true_peak_db": peak,
                        "ok": lufs is not None and abs(lufs - options["lufs"]) <= 1.0 and
                              peak is not None and peak <= options["true_peak"]}
            actual_items = [a for a in items if a.id in base_audio and reusable_audio or a in mixed]
            entry, evidence = _update_record(source, edit, baseline, shown, pieces, actual_items, document,
                                             check, loud, candidate, out_path)
            sha256 = file_sha256(candidate)
            try:
                queue.replace_with_retry(candidate, out_path)
            except OSError as exc:
                raise RuntimeError(f"Could not replace {out_path.name}. Close it in other players and try again.") from exc
        finally:
            candidate.unlink(missing_ok=True)

    published_ass = out_path.with_suffix(".ass")
    with queue.whole_file(published_ass) as tmp:
        tmp.write_text(document, encoding="utf-8")
    entry.update(ass=str(published_ass), edited=True, edit_hash=edit_hash(edit), edit_source=str(source_path))
    entry["evidence"] = write_render_evidence(out_path, evidence, sha256=sha256)
    ckpt_path = job_dir / "render.json"
    ckpt = queue.read_json_compat(ckpt_path)
    data = ckpt["data"]
    data["outputs"] = [entry if o["clip"] == entry["clip"] else o for o in data["outputs"]]
    data["excluded"] = [o["clip"] for o in data["outputs"] if o.get("excluded")]
    _write_json(ckpt_path, ckpt)
    return entry
