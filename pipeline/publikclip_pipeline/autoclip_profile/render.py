"""Render for the autoclip profile: one ffmpeg pass per clip, single or storyline.

Graph (N segments, each its own `-ss/-t` input and its own director trajectory):

    [k:v] sendcmd -> crop -> scale 1080x1920 -> fps          (per segment)
    [k:a] aresample -> short edge fades at joins             (per segment)
    concat (N > 1)  -> optional loop cross-fade (SPEC 3d)
                    -> subtitles burn (captions + context card + credit, one .ass)
    audio: optional TTS intro mixed over the first seconds (original ducked)
           -> optional loop edge fades -> loudnorm

Captions, the context card and the on-screen credit share one ASS file whose
timeline is the concatenated output timeline. `renderer.render_clip` (stock
path) is not touched.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from pathlib import Path

from ..edits.timeline import TimeRemap
from ..jobs.queue import StageContext, StageError
from ..render import ffmpeg_bin, qc as qc_mod, renderer
from . import cards, loop, originality as orig, phash, probe as probe_mod, retention as retention_mod, tighten as tighten_mod
from .options import AutoclipOptions

_DIALOGUE = re.compile(r"^(Dialogue: \d+,)(\d+:\d\d:\d\d\.\d\d),(\d+:\d\d:\d\d\.\d\d),", re.M)
JOIN_FADE_S = 0.03
JOIN_EASE_S = 0.5
JOIN_EASE_MIN_JUMP_FRAC = 0.04
JOIN_LOOKAHEAD_S = 0.25


def _copy_crop(frame):
    if isinstance(frame, dict):
        return dict(frame)
    if isinstance(frame, tuple):
        return tuple(frame)
    return list(frame)


def _crop_x_w(frame) -> tuple[float, float]:
    if isinstance(frame, dict):
        return float(frame["x"]), float(frame.get("w", frame.get("width", 0.0)))
    return float(frame[0]), float(frame[2])


def _blend_crop(before, tracked, weight: float):
    if isinstance(tracked, dict):
        return {
            k: (
                float(before[k]) + (float(v) - float(before[k])) * weight
                if isinstance(v, (int, float)) and not isinstance(v, bool)
                else v
            )
            for k, v in tracked.items()
        }
    vals = [
        float(b) + (float(v) - float(b)) * weight
        if isinstance(v, (int, float)) and not isinstance(v, bool)
        else v
        for b, v in zip(before, tracked)
    ]
    return tuple(vals) if isinstance(tracked, tuple) else vals


def ease_crop_at_joins(
    frames_out: list,
    ranges: list,
    fps: float,
    cuts=(),
    clip_start: float = 0.0,
) -> list:
    """Ease large unintentional crop steps across tightening joins."""
    out = [_copy_crop(f) for f in frames_out]
    if not out or len(ranges) <= 1 or fps <= 0:
        return out
    cut_frames = [float(c) for c in (cuts or ())]
    n_frames = len(out)
    offset = float(ranges[0][1]) - float(ranges[0][0])
    for r in range(1, len(ranges)):
        prev_end = float(ranges[r - 1][1])
        curr_start = float(ranges[r][0])
        curr_end = float(ranges[r][1])
        range_len = curr_end - curr_start
        join_idx = int(round(offset * fps))
        next_offset = offset + range_len
        end_idx = (
            min(n_frames, int(round(next_offset * fps)))
            if r < len(ranges) - 1
            else n_frames
        )
        offset = next_offset
        if join_idx <= 0 or join_idx >= n_frames or range_len <= 0:
            continue
        span_a = (prev_end - float(clip_start)) * fps
        span_b = (curr_start - float(clip_start)) * fps
        if span_b > span_a and any(span_a - 1e-9 <= c <= span_b + 1e-9 for c in cut_frames):
            continue
        before = out[join_idx - 1]
        after = frames_out[join_idx]
        x_before, w_before = _crop_x_w(before)
        _, w_after = _crop_x_w(after)
        crop_w = w_before if w_before > 0 else w_after
        max_move = 0.0
        k_look = join_idx
        while k_look < end_idx and (k_look - join_idx) / fps <= JOIN_LOOKAHEAD_S + 1e-9:
            xk, _ = _crop_x_w(frames_out[k_look])
            move = abs(xk - x_before)
            if move > max_move:
                max_move = move
            k_look += 1
        if max_move <= JOIN_EASE_MIN_JUMP_FRAC * crop_w + 1e-12:
            continue
        ease = min(JOIN_EASE_S, range_len)
        if ease <= 0:
            continue
        k = join_idx
        while k < end_idx:
            t = (k - join_idx) / fps
            if t >= ease - 1e-9:
                break
            u = t / ease
            s = u * u * (3.0 - 2.0 * u)
            out[k] = _blend_crop(before, frames_out[k], s)
            k += 1
    return out


def _parse_t(text: str) -> float:
    h, m, s = text.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def shift_dialogues(ass_text: str, offset: float) -> list[str]:
    """Dialogue lines of an ASS document, times moved by `offset` seconds."""
    from ..captions.ass import _fmt_time

    out = []
    for line in ass_text.splitlines(keepends=True):
        m = _DIALOGUE.match(line)
        if not m:
            continue
        a, b = _parse_t(m.group(2)) + offset, _parse_t(m.group(3)) + offset
        out.append(f"{m.group(1)}{_fmt_time(a)},{_fmt_time(b)},{line[m.end():]}")
    return out


def _valid_hook(unit: dict) -> bool:
    from .frame1 import contains_meta_leak

    hook = unit.get("hook_overlay")
    return bool(hook and hook.get("archetype") in cards.HOOK_LOOKS and str(hook.get("text", "")).strip()
                and not contains_meta_leak(hook.get("text")))


def drawn_card(unit: dict) -> cards.Span | None:
    """When the context card of this unit is on screen, or None when it is not drawn (docs/INVARIANTS.md, CARD1 to CARD4)."""
    from .frame1 import contains_meta_leak

    card = unit.get("card")
    if not (card and unit.get("card_style") in cards.LOOKS and str(card.get("text", "")).strip()
            and not contains_meta_leak(card.get("text"))):
        return None
    hook = unit["hook_overlay"] if _valid_hook(unit) else None
    return cards.place_card(
        (float(card.get("start", 0.0)), float(card.get("end", cards.CARD_MAX_END_S))),
        (float(hook.get("start", 0.0)), float(hook.get("end", 2.5))) if hook else None,
        float(unit["duration"]), stacked=bool(unit.get("allow_stacked_cards")),
    )


def build_unit_ass(
    unit: dict,
    segments_words: list[list],
    segments_events: list[list[dict]],
    preset: str,
    emoji_ok: bool,
    credit_text: str,
    *,
    burn_event_tags: bool = False,
    callouts: list[dict] | None = None,
    progress_bar: bool = False,
) -> str:
    """The .ass for a whole clip: per-segment captions shifted onto the output
    timeline, then the hook text, the card right after it (`drawn_card`; at the same time only
    when `allow_stacked_cards` is explicitly True) and optional credit."""
    from ..captions import ass as ass_mod

    total = float(unit["duration"])
    header_doc: str | None = None
    dialogue: list[str] = []
    offset = 0.0
    for seg, words, evs in zip(unit["segments"], segments_words, segments_events):
        doc = ass_mod.build_ass(
            words,
            evs,
            preset_name=preset,
            emoji_ok=emoji_ok,
            emit_event_tags=burn_event_tags,
        )
        if header_doc is None:
            header_doc = doc
        dialogue += shift_dialogues(doc, offset)
        offset += seg["end"] - seg["start"]
    assert header_doc is not None
    cut = header_doc.find("Dialogue:")
    head = header_doc if cut < 0 else header_doc[:cut]

    hook = unit.get("hook_overlay")
    has_valid_hook = _valid_hook(unit)

    card = unit.get("card")
    style = unit.get("card_style")
    allow_stacked = bool(unit.get("allow_stacked_cards"))
    card_span = drawn_card(unit)

    extra: list[str] = []
    if card_span:
        extra += cards.style_lines(style)
    track = unit.get("track_card")
    if track and track.get("text"):
        extra += cards.track_style_lines()
    if credit_text:
        extra.append(cards.credit_style_line())
    if has_valid_hook:
        extra += cards.hook_style_lines(hook["archetype"])
    active_callouts = list(callouts or [])
    if active_callouts:
        extra += retention_mod.callout_style_lines()
    bar_color = "&H0000E5FF"
    if progress_bar:
        extra += retention_mod.progress_bar_style_lines(color=bar_color)
    if extra:
        head = cards.splice_into_header(head, extra)
    lines = list(dialogue)
    if has_valid_hook:
        lines += cards.hook_dialogue(
            hook["text"], hook["archetype"], hook["start"], hook["end"],
            center_y=int(hook.get("center_y") or cards.HOOK_CENTER_Y),
        )
    if card_span:
        min_top = None
        if has_valid_hook and allow_stacked and card_span[0] < float(hook["end"]):
            min_top = cards.hook_layout(hook["text"])["bottom"] + 30
        card_lines, _ = cards.card_dialogue(
            card["text"], style, card_span[0], card_span[1], min_top=min_top, center_y=card.get("center_y"),
        )
        lines += card_lines
    if active_callouts:
        lines += retention_mod.callout_dialogues(active_callouts)
    if track and track.get("text"):
        track_lines, _ = cards.track_dialogue(track["text"], track["start"], track["end"])
        lines += track_lines
    if credit_text:
        lines.append(cards.credit_dialogue(credit_text, 0.0, total))
    if progress_bar:
        lines += retention_mod.progress_bar_dialogues(total, color=bar_color)
    return head + "".join(lines)


def music_mode_unit(unit: dict) -> bool:
    return unit.get("mode") == "music"


def action_mode_unit(unit: dict) -> bool:
    return unit.get("mode") == "action"


def _fps_of(trajectory: dict) -> float:
    return float(trajectory.get("fps", 25))


def _load_scene_times(job_dir: Path) -> list[float]:
    scene_path = job_dir / "scenes.json"
    if not scene_path.exists():
        return []
    try:
        raw = json.loads(scene_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, list):
        return []
    out: list[float] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            continue
        val = float(item)
        if math.isfinite(val):
            out.append(val)
    return out


def _shot_cut_frames(scene_times: list[float], seg_start: float, seg_end: float, fps: float) -> list[int]:
    if not scene_times or fps <= 0 or seg_end <= seg_start:
        return []
    return sorted(
        {
            int(round((t - seg_start) * fps))
            for t in scene_times
            if t > 0.0 and seg_start < t < seg_end
        }
    )


def render_unit(
    media_path: str,
    out_path: Path,
    segments: list[dict],
    trajectories: list[dict],
    ass_path: Path | None,
    fonts_dir: Path | None,
    *,
    lufs: float,
    true_peak: float,
    src_w: int,
    src_h: int,
    loop_clip: bool = False,
    voice_wav: Path | None = None,
    voice_start: float = 0.0,
    voice_s: float = 0.0,
    drop: list | None = None,
    keep_ranges: list | None = None,
    shot_cuts: list[int] | tuple[int, ...] = (),
    visual_overlays: list[dict] | None = None,
    sfx_cues: list[retention_mod.SfxCue] | None = None,
    source_fps: float | None = None,
    max_fps: float = 60.0,
    x264_crf: int | None = None,
    timeout: float = 1800.0,
) -> None:
    """Render one clip (all its segments) into `out_path`. `drop` holds (start_s, end_s) intervals
    of the first segment whose frames are removed (single-frame flashes, and shots held to keep
    the cut pace); the `fps` filter then repeats the frame before each gap. `keep_ranges` applies
    tightening jump cuts on a single-segment unit while keeping one continuous camera crop."""
    n = len(segments)
    traj_fps = _fps_of(trajectories[0])
    detected_fps = source_fps if source_fps is not None else renderer.probe_source_fps(media_path)
    out_fps = renderer.resolve_output_fps(detected_fps, traj_fps, max_fps=max_fps)
    has_cuts = bool(n == 1 and keep_ranges and len(keep_ranges) > 1)
    cmd_files: list[Path] = []
    args: list[str] = [ffmpeg_bin.ffmpeg(), "-y", "-v", "error"]
    chains: list[str] = []

    if has_cuts:
        seg, traj = segments[0], trajectories[0]
        ranges = [(float(a), float(b)) for a, b in keep_ranges]
        total = sum(b - a for a, b in ranges)
        dur = seg["end"] - seg["start"]
        args += ["-ss", f"{seg['start']:.3f}", "-t", f"{dur:.3f}", "-i", media_path]
        remap = TimeRemap(ranges)
        frames = remap.remap_trajectory(traj["frames"], traj_fps, float(seg["start"]))
        frames = ease_crop_at_joins(
            frames, ranges, traj_fps, shot_cuts, float(seg["start"])
        )
        boxes = renderer.crop_boxes(frames, src_w, src_h) or [(src_h * 9 // 16 // 2 * 2, src_h - src_h % 2, 0, 0)]
        cmd_path = out_path.with_suffix(".s0.cmd")
        cmd_path.write_text("\n".join(renderer.sendcmd_lines(boxes, traj_fps, target="crop@c0")) + "\n")
        cmd_files.append(cmd_path)
        w0, h0, x0, y0 = boxes[0]
        m = len(ranges)
        chains.append(f"[0:v]split={m}" + "".join(f"[vs{r}]" for r in range(m)))
        chains.append(f"[0:a]aresample=48000,asplit={m}" + "".join(f"[as{r}]" for r in range(m)))
        for r, (a, b) in enumerate(ranges):
            ra = max(0.0, a - float(seg["start"]))
            rb = max(ra, b - float(seg["start"]))
            rdur = rb - ra
            chains.append(f"[vs{r}]trim=start={ra:.3f}:end={rb:.3f},setpts=PTS-STARTPTS[vt{r}]")
            fades = []
            if r > 0:
                fades.append(f"afade=t=in:st=0:d={JOIN_FADE_S}")
            if r < m - 1:
                fades.append(f"afade=t=out:st={max(0.0, rdur - JOIN_FADE_S):.3f}:d={JOIN_FADE_S}")
            fade_tail = f",{','.join(fades)}" if fades else ""
            chains.append(f"[as{r}]atrim=start={ra:.3f}:end={rb:.3f},asetpts=PTS-STARTPTS{fade_tail}[at{r}]")
        chains.append("".join(f"[vt{r}][at{r}]" for r in range(m)) + f"concat=n={m}:v=1:a=1[vj][ac]")
        chains.append(
            f"[vj]sendcmd=f={renderer._q(str(cmd_path))},crop@c0=w={w0}:h={h0}:x={x0}:y={y0},"  # noqa: SLF001
            f"scale={renderer.OUT_W}:{renderer.OUT_H}:flags=lanczos,setsar=1,fps={out_fps:g}[vc]"
        )
        v_in, a_in = "vc", "ac"
    else:
        total = sum(s["end"] - s["start"] for s in segments)
        for k, (seg, traj) in enumerate(zip(segments, trajectories)):
            dur = seg["end"] - seg["start"]
            args += ["-ss", f"{seg['start']:.3f}", "-t", f"{dur:.3f}", "-i", media_path]
            boxes = renderer.crop_boxes(traj["frames"], src_w, src_h) or [(src_h * 9 // 16 // 2 * 2, src_h - src_h % 2, 0, 0)]
            cmd_path = out_path.with_suffix(f".s{k}.cmd")
            cmd_path.write_text("\n".join(renderer.sendcmd_lines(boxes, _fps_of(traj), target=f"crop@c{k}")) + "\n")
            cmd_files.append(cmd_path)
            w0, h0, x0, y0 = boxes[0]
            pre = ""
            fps_tail = f"fps={out_fps:g}"
            if drop and k == 0:
                from . import probe as probe_mod

                pre = f"select='{probe_mod.select_expression(drop)}',"
                fps_tail = f"fps={out_fps:g}:start_time=0"
                last_a, last_b = drop[-1]
                if last_b >= dur - 0.05 and last_b - last_a > 0.02:
                    # a hold that runs to the end of the clip: keep the last frame on screen until the audio ends
                    fps_tail += f",tpad=stop_mode=clone:stop_duration={last_b - last_a:.3f}"
            chains.append(
                f"[{k}:v]{pre}sendcmd=f={renderer._q(str(cmd_path))},crop@c{k}=w={w0}:h={h0}:x={x0}:y={y0},"  # noqa: SLF001
                f"scale={renderer.OUT_W}:{renderer.OUT_H}:flags=lanczos,setsar=1,{fps_tail}[v{k}]"
            )
            fades = []
            if n > 1 and k > 0:
                fades.append(f"afade=t=in:st=0:d={JOIN_FADE_S}")
            if n > 1 and k < n - 1:
                fades.append(f"afade=t=out:st={max(0.0, dur - JOIN_FADE_S):.3f}:d={JOIN_FADE_S}")
            chains.append(f"[{k}:a]aresample=48000,asetpts=PTS-STARTPTS{',' + ','.join(fades) if fades else ''}[a{k}]")

        if n > 1:
            chains.append("".join(f"[v{k}][a{k}]" for k in range(n)) + f"concat=n={n}:v=1:a=1[vc][ac]")
            v_in, a_in = "vc", "ac"
        else:
            chains.append("[v0]null[vc]")
            chains.append("[a0]anull[ac]")
            v_in, a_in = "vc", "ac"

    next_input_idx = 1 if has_cuts else n
    if loop_clip:
        chains += loop.loop_video_filters(v_in, "vl", total, out_fps)
        v_in = "vl"

    # Optional B-roll overlays composited BEFORE subtitles= so captions always render on top.
    for k_ov, ov in enumerate(visual_overlays or []):
        img_p = ov.get("image_path")
        if not img_p or not Path(str(img_p)).exists():
            continue
        ov_start = max(0.0, float(ov.get("start", 0.0)))
        ov_end = max(ov_start + 0.2, float(ov.get("end", ov_start + 2.0)))
        ov_idx = next_input_idx
        next_input_idx += 1
        args += ["-loop", "1", "-t", f"{ov_end + 1.0:.2f}", "-i", str(img_p)]
        w_px = max(64, int(renderer.OUT_W * float(ov.get("scale", 0.58))) // 2 * 2)
        pre_ov = f"[{ov_idx}:v]scale={w_px}:-2,pad=iw+16:ih+16:8:8:white@0.95,format=rgba"
        anim = str(ov.get("animation", "ping"))
        if anim == "ping":
            pre_ov += (
                f",fade=in:st={ov_start:.2f}:d=0.18:alpha=1"
                f",fade=out:st={max(ov_start, ov_end - 0.18):.2f}:d=0.18:alpha=1"
            )
        elif anim == "pop":
            pre_ov += f",fade=in:st={ov_start:.2f}:d=0.10:alpha=1"
        chains.append(f"{pre_ov}[ov{k_ov}]")
        ov_x = float(ov.get("x", 0.5))
        ov_y = float(ov.get("y", 0.24))
        nxt_v = f"vov{k_ov}"
        chains.append(
            f"[{v_in}][ov{k_ov}]overlay=x='(W-w)*{ov_x:.3f}':y='(H-h)*{ov_y:.3f}'"
            f":enable='between(t,{ov_start:.2f},{ov_end:.2f})'[{nxt_v}]"
        )
        v_in = nxt_v

    if ass_path is not None:
        sub = f"subtitles=filename={renderer._q(str(ass_path))}"  # noqa: SLF001
        if fonts_dir is not None:
            sub += f":fontsdir={renderer._q(str(fonts_dir))}"  # noqa: SLF001
        chains.append(f"[{v_in}]{sub}[vout]")
    else:
        chains.append(f"[{v_in}]null[vout]")

    a_chain = []
    if voice_wav is not None:
        vi = next_input_idx
        next_input_idx += 1
        args += ["-i", str(voice_wav)]
        # source audio ducked while the commentary speaks (faceless.md R20: source stays dominant elsewhere)
        chains.append(
            f"[{a_in}]volume=0.3:enable='between(t,{voice_start:.2f},{voice_start + voice_s + 0.15:.2f})'[ad]"
        )
        ms = int(voice_start * 1000)
        chains.append(f"[{vi}:a]adelay={ms}|{ms},volume=1.4[vo]")
        chains.append("[ad][vo]amix=inputs=2:duration=first:dropout_transition=0[am]")
        a_in = "am"

    active_sfx = [c for c in (sfx_cues or []) if c.path.exists()]
    if active_sfx:
        chains.append(f"[{a_in}]aformat=sample_rates=48000:channel_layouts=stereo[amain]")
        sfx_labels: list[str] = ["[amain]"]
        for k_s, cue in enumerate(active_sfx):
            si = next_input_idx
            next_input_idx += 1
            args += ["-i", str(cue.path)]
            delay_ms = max(0, int(round(cue.time_s * 1000)))
            lbl = f"sfx{k_s}"
            chains.append(
                f"[{si}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
                f"volume={cue.gain_db:.1f}dB,adelay={delay_ms}|{delay_ms}[{lbl}]"
            )
            sfx_labels.append(f"[{lbl}]")
        chains.append(
            f"{''.join(sfx_labels)}amix=inputs={len(sfx_labels)}:duration=first:dropout_transition=0:normalize=0[asfx]"
        )
        a_in = "asfx"

    if loop_clip:
        a_chain.append(loop.loop_audio_filter(total))
    a_chain.append(f"loudnorm=I={lufs}:TP={true_peak}:LRA=11")
    chains.append(f"[{a_in}]{','.join(a_chain)}[aout]")

    if renderer.videotoolbox_available():
        vcodec = ["-c:v", "h264_videotoolbox", "-b:v", renderer.VT_BITRATE, "-allow_sw", "1"]
    else:
        crf = renderer.X264_CRF if x264_crf is None else int(x264_crf)
        vcodec = [
            "-c:v", "libx264", "-preset", "medium", "-crf", str(crf),
            "-profile:v", "high", "-level", "4.2",
        ]
    args += [
        "-filter_complex", ";".join(chains),
        "-map", "[vout]", "-map", "[aout]",
        *vcodec, "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-movflags", "+faststart", "-map_metadata", "-1",
        # frame removal, padding and the loudness filter's tail after a join concat must not stretch the clip
        *(["-t", f"{total:.3f}"] if drop or has_cuts else []),
        str(out_path),
    ]
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    finally:
        for f in cmd_files:
            f.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Render failed: {(proc.stderr or '')[-800:]}")


def _visual_change_interval(unit: dict, trajs: list[dict], runtime: float) -> float | None:
    """Mean seconds between visual changes (camera cuts and punch-ins, segment joins,
    overlay and card changes). faceless.md R22: a PRIOR of at most 4 s, tracked per clip."""
    changes = sum(len(t.get("cuts") or []) + len(t.get("punches") or []) for t in trajs)
    changes += max(0, len(unit["segments"]) - 1)
    changes += max(0, len(unit.get("keep_ranges") or []) - 1)
    changes += 2 * sum(1 for k in ("card", "hook_overlay") if unit.get(k))
    return round(runtime / (changes + 1), 2) if runtime > 0 else None



def _remap_words_with_emphasis(
    raw_ws: list[dict],
    src_ws: list,
    seg_end: float,
    rplan,
) -> list:
    """Remap tightened words while matching each surviving word's emphasis by
    timestamp and token (never blind zip, which shifts emphasis after dropped words)."""
    from ..captions import ass as ass_mod

    tagged_inputs = []
    lookup: dict[tuple[str, float], list[bool]] = {}
    for w, sw in zip(raw_ws, src_ws):
        w_start = float(w["start"])
        w_end = min(float(w["end"]), float(seg_end))
        emp = bool(sw.emphasized)
        tagged_inputs.append({**w, "end": w_end, "_emphasized": emp})
        out_start = round(tighten_mod.to_output_time(w_start, rplan), 3)
        lookup.setdefault((str(w.get("word", "")), out_start), []).append(emp)

    remapped_ws = tighten_mod.remap_words(tagged_inputs, rplan)
    out: list[ass_mod.Word] = []
    for rw in remapped_ws:
        r_start = round(float(rw["start"]), 3)
        r_end = round(float(rw["end"]), 3)
        if "_emphasized" in rw:
            emp = bool(rw["_emphasized"])
        else:
            key = (str(rw.get("word", "")), r_start)
            flags = lookup.get(key)
            emp = bool(flags.pop(0)) if flags else False
        out.append(
            ass_mod.Word(
                text=rw["word"],
                start=r_start,
                end=r_end,
                emphasized=emp,
            )
        )
    return out


def run_render(ctx: StageContext) -> dict:
    """The render stage body for the autoclip profile (called from RenderStage.run)."""
    import numpy as np

    from ..captions import ass as ass_mod
    from ..captions import burned_detect
    from .stage import options_fingerprint
    from .text import flatten_words

    prior = ctx.prior or {}
    ingest, diarize, events = prior["ingest"], prior["diarize"], prior["events"]
    score, camera, plan = prior["score"], prior["camera"], prior["autoclip"]
    opts = AutoclipOptions.from_json(ctx.settings.autoclip)
    media = ingest["media_path"]
    src_w, src_h = int(ingest["probe"]["width"]), int(ingest["probe"]["height"])
    timeline = events["timeline"]
    scene_times = _load_scene_times(ctx.job_dir)
    curves = json.loads(Path(events["curves_path"]).read_text())
    rms, grid = curves["rms"], float(curves["grid_sec"])
    words_all = ass_mod.clean_word_dicts(flatten_words(diarize["segments"]))
    if opts.tighten:
        # The stage judged and cut on shortened words; the captions read the transcript from disk
        # again, so they take the same shortening here (no curve leaves the words as they are).
        words_all = tighten_mod.clamp_long_words(words_all, {"grid_sec": grid, "rms": rms})

    captions_ok = ffmpeg_bin.supports_captions()
    emoji_ok = ass_mod.emoji_probe() if captions_ok else False
    out_dir = ctx.job_dir / "clips"
    out_dir.mkdir(exist_ok=True)
    outputs: list[dict] = []
    excluded: list[dict] = []
    seen_hashes: list[str] = list(opts.known_phashes)
    order = plan.get("order", [])
    for n_done, i in enumerate(order):
        unit = plan["units"][str(i)]
        ctx.emit(n_done / max(1, len(order)), f"Rendering clip {n_done + 1}/{len(order)}…")
        segs = unit["segments"]
        trajs = []
        for s in range(len(segs)):
            key = str(i) if s == 0 else f"{i}.{s}"
            path = camera["trajectories"].get(key)
            if not path or not Path(path).exists():
                raise StageError(f"autoclip: no camera trajectory for clip {i} segment {s}.")
            trajs.append(json.loads(Path(path).read_text()))

        keep_ranges = unit.get("keep_ranges")
        has_cuts = bool(len(segs) == 1 and keep_ranges and len(keep_ranges) > 1)
        shot_cuts: list[int] = []
        seg_words, seg_events = [], []
        if has_cuts:
            seg = segs[0]
            shot_cuts = _shot_cut_frames(
                scene_times, float(seg["start"]), float(seg["end"]), _fps_of(trajs[0])
            )
            rplan = tighten_mod.plan_from_keep_ranges(keep_ranges, seg["start"], seg["end"])
            raw_ws = [w for w in words_all if seg["start"] <= w["start"] < seg["end"]]
            src_ws = [
                ass_mod.Word(
                    text=w["word"],
                    start=round(w["start"] - seg["start"], 3),
                    end=round(min(w["end"], seg["end"]) - seg["start"], 3),
                )
                for w in raw_ws
            ]
            ass_mod.mark_emphasis(src_ws, rms, grid, clip_start=seg["start"])
            ws = _remap_words_with_emphasis(raw_ws, src_ws, float(seg["end"]), rplan)
            seg_words.append(ws)
            evs = []
            for e in timeline:
                if e["end"] > seg["start"] and e["start"] < seg["end"] and e["type"] != "pause":
                    ea = round(tighten_mod.to_output_time(max(seg["start"], e["start"]), rplan), 3)
                    eb = round(tighten_mod.to_output_time(min(seg["end"], e["end"]), rplan), 3)
                    if eb > ea:
                        evs.append({"type": e["type"], "start": ea, "end": eb})
            seg_events.append(evs)
        else:
            for seg in segs:
                ws = [
                    ass_mod.Word(
                        text=w["word"], start=round(w["start"] - seg["start"], 3),
                        end=round(min(w["end"], seg["end"]) - seg["start"], 3),
                    )
                    for w in words_all if seg["start"] <= w["start"] < seg["end"]
                ]
                ass_mod.mark_emphasis(ws, rms, grid, clip_start=seg["start"])
                seg_words.append(ws)
                seg_events.append(
                    [
                        {
                            "type": e["type"], "start": round(max(0.0, e["start"] - seg["start"]), 3),
                            "end": round(min(e["end"], seg["end"]) - seg["start"], 3),
                        }
                        for e in timeline if e["end"] > seg["start"] and e["start"] < seg["end"] and e["type"] != "pause"
                    ]
                )

        music_unit = unit.get("mode") == "music"
        action_unit = unit.get("mode") == "action"
        non_speech_unit = music_unit or action_unit
        finished_unit = bool(unit.get("finished_edit"))  # the source has its own captions, look and sound
        source_words = sum(len(w) for w in seg_words)

        burned = (
            burned_detect.detect_burned_captions(
                media,
                segs,
                trajs,
                [[{"word": w.text, "start": w.start, "end": w.end} for w in ws] for ws in seg_words],
                src_w=src_w,
                src_h=src_h,
            )
            if captions_ok and not music_unit and not finished_unit and any(seg_words)
            else burned_detect.BurnedCaptionResult(has_burned_captions=False)
        )
        suppress_captions = finished_unit or bool(
            opts.suppress_on_burned_source
            and burned.has_burned_captions
            and burned.confidence >= 0.90
        )
        if not captions_ok and not non_speech_unit and source_words > 0 and not suppress_captions:
            raise StageError(
                f"Clip {i}: FFmpeg libass subtitles filter is unavailable; cannot burn spoken captions."
            )

        seg_words_for_ass = [[] for _ in seg_words] if suppress_captions else seg_words
        seg_events_for_ass = [[] for _ in seg_events] if (suppress_captions or not opts.burn_event_tags) else seg_events
        burned_cap_words = sum(len(w) for w in seg_words_for_ass)

        unit_for_ass = dict(unit)
        if suppress_captions and burned.band_y and burned.band_y[0] < 0.30:
            # Rare top-band burned text: avoid colliding top hook/card
            unit_for_ass["hook_overlay"] = None
            unit_for_ass["card"] = None
        # The record says what the picture shows (CARD2). Changes nothing for a card that was planned here and is drawn.
        no_card_reason = None
        if unit.get("card") or "card" in (unit.get("layer_types") or []):
            card_span = drawn_card(unit_for_ass) if captions_ok else None
            unit = cards.with_card(unit, card_span)
            unit_for_ass["card"] = unit["card"]
            if card_span is None and unit.get("needs_context") and not unit.get("storyline"):
                no_card_reason = "needs_context_no_card"  # refused as in planning (stage._layers)

        callouts = (
            retention_mod.extract_keyword_callouts(
                seg_words_for_ass,
                unit_for_ass,
                float(unit["duration"]),
                max_callouts=3,
            )
            if opts.keyword_callouts and not non_speech_unit and burned_cap_words > 0
            else []
        )
        visual_overlays = retention_mod.resolve_visual_overlays(
            unit,
            ctx.job_dir,
            enabled=bool(opts.visual_overlays and not non_speech_unit and not finished_unit),
            max_overlays=opts.max_visual_overlays,
            clip_duration=float(unit["duration"]),
        )

        join_times: list[float] = []
        if has_cuts and keep_ranges:
            acc = 0.0
            for ra, rb in keep_ranges[:-1]:
                acc += max(0.0, float(rb) - float(ra))
                join_times.append(acc)
        elif len(segs) > 1:
            acc = 0.0
            for seg_item in segs[:-1]:
                acc += max(0.0, float(seg_item["end"]) - float(seg_item["start"]))
                join_times.append(acc)
        sfx_cues = (
            retention_mod.plan_sfx_cues(
                float(unit["duration"]),
                join_times=join_times,
                callouts=callouts,
            )
            if opts.sfx and not music_unit and not finished_unit
            else []
        )

        ass_path = out_dir / f"clip_{i:02d}.ass"
        ass_text = build_unit_ass(
            unit_for_ass,
            seg_words_for_ass,
            seg_events_for_ass,
            unit["caption_preset"],
            emoji_ok,
            opts.credit_text,
            burn_event_tags=opts.burn_event_tags,
            callouts=callouts,
            progress_bar=bool(opts.progress_bar and not non_speech_unit and not finished_unit),
        )
        ass_path.write_text(ass_text, encoding="utf-8")
        cap_dialogue_count = ass_mod.count_cap_dialogues(ass_text)

        originality: list[str] = list(unit.get("layer_types", []))
        vo = unit.get("vo")
        voice_wav = Path(vo["wav"]) if vo and Path(vo["wav"]).exists() else None
        if vo and voice_wav is None:
            originality = [t for t in originality if t != "vo"]

        out_path = out_dir / f"clip_{i:02d}.mp4"
        want_loop = bool(unit.get("loop"))
        loop_built = want_loop
        kwargs = dict(
            lufs=ctx.settings.lufs_target, true_peak=ctx.settings.true_peak_db, src_w=src_w, src_h=src_h,
            voice_wav=voice_wav, voice_start=(vo or {}).get("start_s", 0.0), voice_s=(vo or {}).get("duration_s", 0.0),
            visual_overlays=visual_overlays or None,
            sfx_cues=sfx_cues or None,
            source_fps=(ingest.get("probe") or {}).get("fps"),
            max_fps=opts.output_fps_cap,
            x264_crf=opts.x264_crf,
            **({"keep_ranges": keep_ranges, "shot_cuts": shot_cuts} if has_cuts else {}),
        )
        cut_plan = unit.get("cut_plan") if len(segs) == 1 and not has_cuts else None
        drop = [tuple(x) for x in (cut_plan or {}).get("drop") or []]
        try:
            try:
                render_unit(media, out_path, segs, trajs, ass_path if captions_ok else None, ass_mod.FONTS_DIR,
                            loop_clip=want_loop, drop=drop or None, **kwargs)
            except RuntimeError:
                if not drop:
                    raise
                # The frame-removal filter failed on this build of ffmpeg: ship the clip with its source cuts, flagged.
                drop = []
                cut_plan = {**(cut_plan or {}), "applied": False}
                render_unit(media, out_path, segs, trajs, ass_path if captions_ok else None, ass_mod.FONTS_DIR,
                            loop_clip=want_loop, **kwargs)
        except RuntimeError as err:
            if not want_loop:
                raise StageError(str(err)) from err
            # The loop cross-fade failed on this build of ffmpeg: ship the clip without it, honestly flagged.
            loop_built = False
            try:
                render_unit(media, out_path, segs, trajs, ass_path if captions_ok else None, ass_mod.FONTS_DIR,
                            loop_clip=False, **kwargs)
            except RuntimeError as err2:
                raise StageError(str(err2)) from err2
        check = renderer.verify_output(out_path, unit["duration"])
        if not check["ok"]:
            raise StageError(
                f"Clip {i} failed verification (duration {check['duration']:.1f}s, {check['width']}x{check['height']})."
            )

        pixel = probe_mod.pixel_change_stats(str(out_path)) if music_mode_unit(unit) else None
        h = phash.clip_phash(str(out_path), check["duration"])
        exclude_reason = None
        dup_of = None
        nearest = None
        if h is not None:
            dup_of = phash.is_duplicate(h["phash"], opts.known_phashes, opts.phash_max_distance)
            nearest = min((phash.hamming(h["phash"], k) for k in seen_hashes), default=None)
            if dup_of:
                exclude_reason = "duplicate_phash"
            else:
                seen_hashes.append(h["phash"])
        require_spoken_qc = bool(not non_speech_unit and not suppress_captions and source_words > 0)
        qc_res = qc_mod.verify_burned_subtitles(
            out_path,
            ass_path if captions_ok else None,
            require_spoken_captions=require_spoken_qc,
            caption_preset=unit["caption_preset"],
        )
        if not qc_res.ok:
            exclude_reason = exclude_reason or f"qc_failed:{qc_res.reason}"
        # texts written from the frames are held to the gate like speech (CARD2)
        if no_card_reason or (not originality and (not non_speech_unit or unit.get("text_from_frames"))):
            exclude_reason = exclude_reason or no_card_reason or "originality_gate"
        captions_burned = bool(captions_ok)
        muted_pass = unit.get("muted_pass")
        if muted_pass and not (captions_burned or burned.has_burned_captions):
            muted_pass = False  # captions (ours or source-burned) carry the hook with sound off
        layers = [l for l in unit.get("layers", []) if not (l["type"] == "vo" and voice_wav is None)]
        if not captions_ok:
            # the track label is burned through the subtitle filter: no filter, no pixels, no layer
            layers = [l for l in layers if l.get("role") != "track_card"]
            if unit.get("track_card"):
                originality = [t for t in originality if t != "card"]
        evidence = {
            "source_start_end": [[s_["start"], s_["end"]] for s_ in segs],
            **({"keep_ranges": keep_ranges} if keep_ranges is not None else {}),
            "layers": layers,
            **({"two_layer_floor": True} if unit.get("two_layer_floor") else {}),
            "vo": (
                {k: vo[k] for k in ("engine", "voice", "script_text", "transcript_overlap_ratio", "position", "start_s", "duration_s")}
                if vo and voice_wav is not None else None
            ),
            "hook": (
                {"text": unit["hook_overlay"]["text"], "archetype": unit["hook_overlay"]["archetype"], "muted_pass": muted_pass,
                 "muted_note": unit.get("muted_note"), "start_s": unit["hook_overlay"]["start"], "end_s": unit["hook_overlay"]["end"],
                 "first_word_offset_s": (unit.get("hook") or {}).get("first_word_offset"),
                 "held": bool(unit["hook_overlay"].get("held"))}
                if unit.get("hook_overlay") else None
            ),
            "added_value_seconds": unit.get("added_value_seconds"),
            "runtime_s": round(check["duration"], 2),
            "added_value_ratio": unit.get("added_value_ratio"),
            "added_value_ratio_prior_met": (unit.get("added_value_ratio") or 0.0) >= 0.15,
            "visual_change_interval_s": (
                pixel["visual_change_interval_s"] if pixel else _visual_change_interval(unit, trajs, check["duration"])
            ),
            "pixel_cuts_per_10s": pixel["cuts_per_10s"] if pixel else None,
            "cut_plan": ({k: v for k, v in cut_plan.items() if k != "drop"} if cut_plan else None),
            "start_guard": unit.get("start_guard") or {"trimmed_s": 0.0, "reason": None},
            "energy_step_db": unit.get("energy_step_db"),
            "variety": unit.get("variety"),
            "burned_in_source_captions": bool(burned.has_burned_captions),
            "burned_caption_detection": burned.to_json(),
            "source_words": source_words,
            "burned_cap_words": burned_cap_words,
            "cap_dialogue_count": cap_dialogue_count,
            "callout_count": len(callouts),
            "visual_overlay_count": len(visual_overlays),
            "sfx_cue_count": len(sfx_cues),
            "qc": qc_res.to_json(),
            "phash": h["phash"] if h else None,
            "nearest_posted_hash_distance": nearest,
            "judge": {
                "originality_pass": (bool(originality) or non_speech_unit) and exclude_reason is None,
                "reasons": ([exclude_reason] if exclude_reason else [])
                + (
                    ["music_mode"]
                    if music_unit
                    else ["action_mode"]
                    if action_unit
                    else []
                    if len(set(originality)) >= 2
                    else ["single_layer"]
                ),
            },
        }
        entry = {
            "clip": i,
            "path": str(out_path),
            "ass": str(ass_path),
            "score": unit["prepublish_score"],
            "base_score": unit.get("base_score"),
            "best_platform": unit.get("best_platform") or score["clips"][i].get("best_platform"),
            "duration": round(check["duration"], 2),
            "words": source_words,
            "source_words": source_words,
            "burned_cap_words": burned_cap_words,
            "cap_dialogue_count": cap_dialogue_count,
            "callout_count": len(callouts),
            "visual_overlay_count": len(visual_overlays),
            "sfx_cue_count": len(sfx_cues),
            "qc": qc_res.to_json(),
            "event_tags": sum(len(e) for e in seg_events_for_ass),
            "burned_in_source_captions": bool(burned.has_burned_captions),
            **({"mode": unit["mode"]} if unit.get("mode") in ("music", "action") else {}),
            **({"finished_edit": True} if finished_unit else {}),
            **({"text_from_frames": True} if unit.get("text_from_frames") else {}),
            "rank": unit.get("rank", n_done),
            "kind": unit["kind"],
            "segments": segs,
            **({"keep_ranges": keep_ranges} if keep_ranges is not None else {}),
            **({"tightening": unit["tightening"]} if "tightening" in unit else {}),
            "originality": originality,
            "layers": layers,
            **({"two_layer_floor": True} if unit.get("two_layer_floor") else {}),
            "caption_preset": unit["caption_preset"],
            "card_style": unit["card_style"] if unit.get("card") else None,
            "context_card": unit.get("card"),
            "hook_overlay": unit.get("hook_overlay"),
            "hook_archetype": (unit.get("hook_overlay") or {}).get("archetype"),
            "muted_pass": muted_pass,
            "vo": evidence["vo"],
            "added_value_seconds": unit.get("added_value_seconds"),
            "added_value_ratio": unit.get("added_value_ratio"),
            **({"research_basis": unit["research_basis"]} if isinstance(unit.get("research_basis"), dict) else {}),
            "variety": unit.get("variety"),
            "evidence": evidence,
            "start_guard": evidence["start_guard"],
            "energy_step_db": unit.get("energy_step_db"),
            "visual_change_interval_s": evidence["visual_change_interval_s"],
            "storyline": unit.get("storyline"),
            "length_bucket": (unit.get("length") or {}).get("bucket"),
            "requested_bucket": (unit.get("length") or {}).get("requested_bucket"),
            "loop": loop_built,
            "ends_within_2s_of_payoff": unit.get("ends_within_2s_of_payoff"),
            "hook": unit.get("hook"),
            "frame1": unit.get("frame1"),
            "score_parts": unit.get("score_parts"),
            "phash": h["phash"] if h else None,
            "phash_frames": h["frames"] if h else None,
            "excluded": exclude_reason is not None,
            "exclude_reason": exclude_reason,
            "duplicate_of": dup_of,
        }
        (excluded if exclude_reason else outputs).append(entry)

    if not outputs:
        raise StageError("No clips were rendered that passed the autoclip profile.")
    return {
        "profile": "autoclip",
        "options_fingerprint": options_fingerprint(ctx.settings.autoclip),
        "outputs": outputs + excluded,
        "excluded": [e["clip"] for e in excluded],
        "rejected": plan.get("rejected", {}),
        "originality_share": plan.get("originality_share"),
        "two_layer_share": plan.get("two_layer_share"),
        "emoji_ok": emoji_ok,
        "captions_burned": captions_ok,
        "caption_preset": ctx.settings.caption_preset,
        **({"mode": plan["mode"]} if plan.get("mode") in ("music", "action") else {}),
    }
